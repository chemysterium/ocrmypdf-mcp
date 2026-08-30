"""
ocrmypdf_mcp — a local MCP server that wraps OCRmyPDF.

Adds a searchable text layer to scanned PDFs, with helpers tailored to a
Zotero storage layout. Designed to run locally over stdio from Claude Desktop.

This server contains NO personal paths. All machine-specific settings live in a
separate config file (see config.example.json) and/or environment variables.

Requirements (install once):
    pip install "mcp[cli]" ocrmypdf pikepdf
    Tesseract OCR must be installed and on PATH (or set tesseract_path in config).

Configuration resolution (highest priority first):
    1. Environment variables: ZOTERO_STORAGE, OCR_DEFAULT_LANG, TESSERACT_PATH
    2. A JSON config file, located via:
         a. the OCRMYPDF_MCP_CONFIG env var (full path to the file), or
         b. a file named "config.json" sitting next to this script
    3. Built-in generic defaults (language "eng"; no Zotero path)

Sanity check without an MCP client:
    python -c "import ocrmypdf_server"   (imports, loads config, registers tools)
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import List, Optional

import ocrmypdf
import pikepdf
from mcp.server.fastmcp import FastMCP
from ocrmypdf.exceptions import ExitCodeException, MissingDependencyError, PriorOcrFoundError
from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- #
# Configuration loading
# --------------------------------------------------------------------------- #

_SCRIPT_DIR = Path(__file__).resolve().parent
_BUILTIN_DEFAULTS = {
    "zotero_storage": "",       # empty => Zotero tool disabled until configured
    "ocr_default_lang": "eng",
    "tesseract_path": "",       # empty => rely on system PATH
}

# Minimum number of PDF text-show operators (Tj/TJ) across the document for it
# to count as "has a text layer". Guards against stray stamps/watermarks.
_MIN_TEXT_OPERATORS = 16

# Tesseract config file that disables the built-in wordlists (system dawg,
# frequent-words dawg). load_system_dawg/load_freq_dawg are init-only
# variables, so they must go through a config file, not -c on a running API.
_NODICT_CONFIG = _SCRIPT_DIR / "nodict.cfg"


def _log(msg: str) -> None:
    """Log to stderr. NEVER print to stdout: stdio MCP uses it for JSON-RPC."""
    print(f"[ocrmypdf_mcp] {msg}", file=sys.stderr)


def _load_config() -> dict:
    """Merge built-in defaults, an optional JSON config file, and env vars.

    Env vars win over the file, which wins over built-in defaults.
    """
    config = dict(_BUILTIN_DEFAULTS)

    cfg_path_env = os.environ.get("OCRMYPDF_MCP_CONFIG")
    cfg_path = Path(cfg_path_env).expanduser() if cfg_path_env else _SCRIPT_DIR / "config.json"

    if cfg_path.is_file():
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                file_cfg = json.load(f)
            for key in _BUILTIN_DEFAULTS:
                if file_cfg.get(key):
                    config[key] = file_cfg[key]
        except (json.JSONDecodeError, OSError) as e:
            _log(f"Warning: could not read config {cfg_path}: {e}")

    env_map = {
        "ZOTERO_STORAGE": "zotero_storage",
        "OCR_DEFAULT_LANG": "ocr_default_lang",
        "TESSERACT_PATH": "tesseract_path",
    }
    for env_key, cfg_key in env_map.items():
        val = os.environ.get(env_key)
        if val:
            config[cfg_key] = val

    return config


_CFG = _load_config()

ZOTERO_STORAGE: Optional[Path] = (
    Path(_CFG["zotero_storage"]).expanduser() if _CFG["zotero_storage"] else None
)
DEFAULT_LANG: str = _CFG["ocr_default_lang"] or "eng"

if _CFG["tesseract_path"]:
    os.environ["PATH"] = _CFG["tesseract_path"] + os.pathsep + os.environ.get("PATH", "")

mcp = FastMCP("ocrmypdf_mcp")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

class ResponseFormat(str, Enum):
    """Output format for tool responses."""
    MARKDOWN = "markdown"
    JSON = "json"


def _resolve(path_str: str) -> Path:
    """Resolve a user-supplied path to an absolute Path."""
    return Path(path_str).expanduser().resolve()


def _inspect_pdf(pdf_path: Path) -> dict:
    """Open a PDF ONCE and return {'pages': int, 'has_text_layer': bool}.

    The text-layer check counts PDF text-show operators (Tj/TJ) in decoded
    content streams, including Form XObjects referenced by each page (some
    PDFs draw all their text via XObjects). It is a heuristic: a handful of
    operators (e.g. a stamp) does not count as a real text layer.

    Raises pikepdf.PdfError / OSError if the file cannot be opened.
    """
    op_count = 0
    with pikepdf.open(str(pdf_path)) as pdf:
        pages = len(pdf.pages)
        for page in pdf.pages:
            streams = []
            raw = page.obj.get("/Contents")
            if raw is not None:
                streams.append(raw)
            resources = page.obj.get("/Resources")
            xobjects = resources.get("/XObject") if resources is not None else None
            if xobjects is not None:
                for xobj in xobjects.values():
                    try:
                        if xobj.get("/Subtype") == pikepdf.Name("/Form"):
                            streams.append(xobj)
                    except Exception:
                        continue
            for stream in streams:
                try:
                    # /Contents may be a single stream or an Array of streams.
                    # NOTE: do not use hasattr(stream, "read_bytes") here —
                    # pikepdf exposes it on every Object, including Arrays,
                    # where calling it raises.
                    if isinstance(stream, pikepdf.Array):
                        data = b"".join(s.read_bytes() for s in stream)
                    else:
                        data = stream.read_bytes()
                except pikepdf.PdfError:
                    continue  # malformed stream; keep scanning others
                op_count += data.count(b"Tj") + data.count(b"TJ")
                if op_count >= _MIN_TEXT_OPERATORS:
                    return {"pages": pages, "has_text_layer": True}
    return {"pages": pages, "has_text_layer": op_count >= _MIN_TEXT_OPERATORS}


def _has_text_layer(pdf_path: Path) -> bool:
    """True if the PDF already contains a meaningful text layer.

    Unreadable/corrupt files return False so they get routed to OCR, where
    OCRmyPDF will produce a proper, actionable error.
    """
    try:
        return _inspect_pdf(pdf_path)["has_text_layer"]
    except Exception:
        return False


def _iter_pdfs(folder: Path, recursive: bool = True) -> List[Path]:
    """List all PDF files under a folder (case-insensitive extension)."""
    pattern = "**/*" if recursive else "*"
    return sorted(
        p for p in folder.glob(pattern)
        if p.is_file() and p.suffix.lower() == ".pdf"
    )


def _run_ocr_sync(
    input_path: Path,
    output_path: Path,
    language: str,
    force: bool,
    deskew: bool,
    rotate: bool,
    optimize: int,
    no_dict: bool,
) -> dict:
    """Run OCRmyPDF synchronously on one file. Call via asyncio.to_thread."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        language=language,
        deskew=deskew,
        rotate_pages=rotate,
        optimize=optimize,
        # Plain PDF output: the default PDF/A conversion rewrites the whole
        # document via Ghostscript and can double the file size.
        output_type="pdf",
        progress_bar=False,
    )
    if no_dict:
        kwargs["tesseract_config"] = [str(_NODICT_CONFIG)]
    if force:
        kwargs["force_ocr"] = True
    elif deskew or rotate:
        # redo_ocr is incompatible with image-modifying options; skip_text
        # still OCRs fully image-only pages but skips pages with any text.
        kwargs["skip_text"] = True
    else:
        # redo_ocr handles pages that mix a scanned body with stray real text
        # (e.g. a publisher header): real text is kept, image regions are
        # OCR'd, and nothing is rasterized.
        kwargs["redo_ocr"] = True

    ocrmypdf.ocr(str(input_path), str(output_path), **kwargs)
    return {
        "input": str(input_path),
        "output": str(output_path),
        "language": language,
        "size_bytes": output_path.stat().st_size,
    }


async def _ocr_file(pdf: Path, out: Path, *, language: str, force: bool,
                    deskew: bool = False, rotate: bool = False, optimize: int = 0,
                    no_dict: bool = False) -> dict:
    """OCR one file off the event loop; return a uniform status dict.

    Shared by ocr_pdf, batch_ocr_folder, and ocr_zotero_attachment so the
    outcome vocabulary ('ocr'd' / 'skipped' / 'failed') is consistent.
    """
    try:
        info = await asyncio.to_thread(
            _run_ocr_sync,
            input_path=pdf, output_path=out, language=language,
            force=force, deskew=deskew, rotate=rotate, optimize=optimize,
            no_dict=no_dict,
        )
        return {"input": str(pdf), "status": "ocr'd", "detail": info["output"],
                "size_bytes": info["size_bytes"]}
    except PriorOcrFoundError:
        return {"input": str(pdf), "status": "skipped", "detail": "prior OCR found"}
    except MissingDependencyError as e:
        return {"input": str(pdf), "status": "failed",
                "detail": f"missing dependency: {e} — ensure Tesseract/Ghostscript are installed"}
    except ExitCodeException as e:
        return {"input": str(pdf), "status": "failed",
                "detail": f"{type(e).__name__}: {e}"}
    except Exception as e:
        return {"input": str(pdf), "status": "failed",
                "detail": f"{type(e).__name__}: {e}"}


def _format(result: dict, fmt: ResponseFormat) -> str:
    """Render a result dict as JSON or simple markdown (nested values as JSON)."""
    if fmt == ResponseFormat.JSON:
        return json.dumps(result, indent=2)
    lines = []
    for k, v in result.items():
        if isinstance(v, (dict, list)):
            v = json.dumps(v, indent=2)
        lines.append(f"- **{k}**: {v}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Input models
# --------------------------------------------------------------------------- #

class OcrPdfInput(BaseModel):
    """Input for OCR-ing a single PDF."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    input_path: str = Field(..., description="Absolute path to the source PDF.", min_length=1)
    output_path: Optional[str] = Field(
        default=None,
        description="Where to write the OCR'd PDF. If omitted, overwrites the input in place.",
    )
    language: str = Field(
        default=DEFAULT_LANG,
        description="Tesseract language code(s), '+'-joined. E.g. 'eng', 'eng+ces', 'eng+deu'.",
    )
    force: bool = Field(
        default=False,
        description="If True, re-OCR every page even if text already exists (force_ocr; "
                    "rasterizes pages, replacing original content). "
                    "If False, files/pages with text are left untouched.",
    )
    deskew: bool = Field(
        default=False,
        description="Straighten skewed scans before OCR. Alters the page images.",
    )
    rotate: bool = Field(
        default=False,
        description="Auto-rotate pages to correct orientation. Alters the page images.",
    )
    optimize: int = Field(
        default=0,
        description="OCRmyPDF optimization level 0-3. 0 keeps image streams untouched; "
                    "1+ transcodes/recompresses images.",
        ge=0, le=3,
    )
    no_dict: bool = Field(
        default=False,
        description="Disable Tesseract's built-in wordlists (load_system_dawg=0, "
                    "load_freq_dawg=0). Use for archaic orthography so OCR is not "
                    "'corrected' toward a modern-language dictionary.",
    )
    dry_run: bool = Field(
        default=False,
        description="If True, only report whether the file WOULD be OCR'd or skipped; modify nothing.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


class CheckNeedsOcrInput(BaseModel):
    """Input for checking whether a PDF needs OCR."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    input_path: str = Field(..., description="Absolute path to the PDF to inspect.", min_length=1)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


class BatchOcrInput(BaseModel):
    """Input for batch OCR over a folder."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    folder_path: str = Field(..., description="Folder containing PDFs to process.", min_length=1)
    recursive: bool = Field(default=True, description="Recurse into subfolders.")
    language: str = Field(default=DEFAULT_LANG, description="Tesseract language code(s), '+'-joined.")
    skip_if_text: bool = Field(
        default=True,
        description="Skip PDFs that already have a text layer (recommended for Zotero storage).",
    )
    in_place: bool = Field(
        default=True,
        description="Overwrite each source PDF. If False, writes alongside as '<name>.ocr.pdf'.",
    )
    dry_run: bool = Field(
        default=False,
        description="If True, only report which files WOULD be OCR'd; modify nothing.",
    )
    deskew: bool = Field(default=False, description="Straighten skewed scans. Alters the page images.")
    rotate: bool = Field(default=False, description="Auto-rotate pages. Alters the page images.")
    optimize: int = Field(
        default=0,
        description="Optimization level 0-3. 0 keeps image streams untouched.",
        ge=0, le=3,
    )
    no_dict: bool = Field(
        default=False,
        description="Disable Tesseract's built-in wordlists (for archaic orthography).",
    )
    limit: Optional[int] = Field(
        default=None,
        description="OCR at most this many files that actually need it (trial runs). "
                    "Files skipped for already having text do not count against the limit.",
        ge=1,
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON)


class ZoteroAttachmentInput(BaseModel):
    """Input for OCR-ing PDFs under a Zotero attachment key."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    item_key: str = Field(
        ...,
        description="The 8-character Zotero attachment key (the storage subfolder name).",
        min_length=8,
        max_length=8,
    )
    language: str = Field(default=DEFAULT_LANG, description="Tesseract language code(s), '+'-joined.")
    force: bool = Field(default=False, description="Re-OCR even if text exists.")
    no_dict: bool = Field(
        default=False,
        description="Disable Tesseract's built-in wordlists (for archaic orthography).",
    )
    dry_run: bool = Field(
        default=False,
        description="If True, only report which PDFs WOULD be OCR'd or skipped; modify nothing.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


class BatchStatusInput(BaseModel):
    """Input for querying background batch jobs."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    job_id: Optional[str] = Field(
        default=None,
        description="The job id returned by batch_ocr_folder. Omit to list all jobs.",
    )
    tail: int = Field(
        default=10,
        description="How many of the most recent per-file results to include.",
        ge=0, le=200,
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON)


class CancelBatchInput(BaseModel):
    """Input for cancelling a background batch job."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    job_id: str = Field(..., description="The job id to cancel.", min_length=1)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


# --------------------------------------------------------------------------- #
# Background batch jobs
#
# MCP clients enforce a per-call timeout (Claude Desktop: ~60 s, not
# configurable), so anything that may run longer is done as a background
# job: batch_ocr_folder returns a job id immediately and the work continues
# inside the server process; poll batch_status for progress.
# --------------------------------------------------------------------------- #

_JOBS: dict = {}          # job_id -> mutable job state dict
_JOB_TASKS: set = set()   # strong refs so running tasks are not GC'd
_FINISHED_JOBS_KEPT = 20


def _job_snapshot(job: dict, tail: int) -> dict:
    """A JSON-safe snapshot of a job's current state."""
    snap = {
        "job_id": job["job_id"],
        "status": job["status"],
        "folder": job["folder"],
        "dry_run": job["dry_run"],
        "elapsed_seconds": round((job["finished"] or time.time()) - job["started"], 1),
        "total_found": job["total_found"],
        "scanned": job["scanned"],
        "processed": job["processed"],
        "skipped": job["skipped"],
        "failed": job["failed"],
        "remaining": job["remaining"],
    }
    if job["current"]:
        snap["current_file"] = job["current"]
    if job["error"]:
        snap["error"] = job["error"]
    if tail:
        snap["last_files"] = job["files"][-tail:]
    return snap


def _prune_finished_jobs() -> None:
    """Keep only the most recent finished jobs; running jobs are never pruned."""
    finished = [j for j in _JOBS.values() if j["status"] != "running"]
    finished.sort(key=lambda j: j["finished"] or 0)
    for job in finished[:-_FINISHED_JOBS_KEPT] if len(finished) > _FINISHED_JOBS_KEPT else []:
        _JOBS.pop(job["job_id"], None)


async def _run_batch_job(job: dict, params: BatchOcrInput, folder: Path) -> None:
    """The background worker behind batch_ocr_folder."""
    try:
        pdfs = await asyncio.to_thread(_iter_pdfs, folder, params.recursive)
        job["total_found"] = len(pdfs)

        for pdf in pdfs:
            if job["cancel"]:
                job["status"] = "cancelled"
                break
            job["scanned"] += 1
            job["current"] = str(pdf)

            if params.skip_if_text and await asyncio.to_thread(_has_text_layer, pdf):
                job["skipped"] += 1
                job["files"].append({"input": str(pdf), "status": "skipped",
                                     "detail": "already has text"})
                continue

            # This file needs OCR. Honor the limit on files actually processed.
            if params.limit is not None and job["processed"] >= params.limit:
                job["remaining"] += 1
                continue

            if params.dry_run:
                job["processed"] += 1
                job["files"].append({"input": str(pdf), "status": "would ocr",
                                     "detail": "dry run"})
                continue

            out = pdf if params.in_place else pdf.with_suffix(".ocr.pdf")
            outcome = await _ocr_file(
                pdf, out,
                language=params.language, force=False,
                deskew=params.deskew, rotate=params.rotate, optimize=params.optimize,
                no_dict=params.no_dict,
            )
            job["files"].append(outcome)
            if outcome["status"] == "ocr'd":
                job["processed"] += 1
            elif outcome["status"] == "skipped":
                job["skipped"] += 1
            else:
                job["failed"] += 1
        else:
            job["status"] = "completed"
    except Exception as e:
        job["status"] = "failed"
        job["error"] = f"{type(e).__name__}: {e}"
    finally:
        job["current"] = None
        job["finished"] = time.time()


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #

@mcp.tool(
    name="check_needs_ocr",
    annotations={
        "title": "Check if a PDF needs OCR",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def check_needs_ocr(params: CheckNeedsOcrInput) -> str:
    """Inspect a PDF and report whether it already contains a searchable text layer.

    Use this before OCR to avoid reprocessing files that are already searchable.

    Returns a result with:
        - input (str): the resolved path
        - has_text_layer (bool): True if extractable text was found
        - needs_ocr (bool): the inverse, for convenience
        - pages (int): page count
    """
    path = _resolve(params.input_path)
    if not path.is_file():
        return f"Error: file not found: {path}"

    try:
        info = await asyncio.to_thread(_inspect_pdf, path)
    except Exception as e:
        return f"Error: could not open PDF ({type(e).__name__}: {e}): {path}"

    result = {
        "input": str(path),
        "has_text_layer": info["has_text_layer"],
        "needs_ocr": not info["has_text_layer"],
        "pages": info["pages"],
    }
    return _format(result, params.response_format)


@mcp.tool(
    name="ocr_pdf",
    annotations={
        "title": "OCR a single PDF",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def ocr_pdf(params: OcrPdfInput) -> str:
    """Add a searchable text layer to a single PDF using OCRmyPDF.

    If output_path is omitted the input file is overwritten in place. A PDF that
    already has a text layer is left completely untouched (status 'skipped');
    set force=True to re-OCR it anyway. Set dry_run=True to preview the outcome
    without modifying anything.

    Returns a result with input, status ('ocr'd' | 'skipped' | 'would ocr' | 'failed'),
    detail (output path or reason), and size_bytes when successful.
    """
    input_path = _resolve(params.input_path)
    if not input_path.is_file():
        return f"Error: file not found: {input_path}"

    if not params.force and await asyncio.to_thread(_has_text_layer, input_path):
        return _format(
            {"input": str(input_path), "status": "skipped",
             "detail": "already has text — pass force=true to re-OCR anyway",
             "dry_run": params.dry_run},
            params.response_format,
        )

    output_path = _resolve(params.output_path) if params.output_path else input_path

    if params.dry_run:
        return _format(
            {"input": str(input_path), "status": "would ocr",
             "detail": f"dry run — would write to {output_path}", "dry_run": True},
            params.response_format,
        )

    outcome = await _ocr_file(
        input_path, output_path,
        language=params.language, force=params.force,
        deskew=params.deskew, rotate=params.rotate, optimize=params.optimize,
        no_dict=params.no_dict,
    )
    if outcome["status"] == "skipped":
        outcome["detail"] += " — pass force=true to re-OCR anyway"
    return _format(outcome, params.response_format)


@mcp.tool(
    name="batch_ocr_folder",
    annotations={
        "title": "Batch OCR a folder of PDFs",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def batch_ocr_folder(params: BatchOcrInput) -> str:
    """Start a background batch job that OCRs every PDF under a folder.

    Returns IMMEDIATELY with a job_id — the work continues inside the server
    (a folder scan alone can take minutes on a large library, far beyond MCP
    client timeouts). Poll `batch_status` with the job_id for progress and
    per-file results; use `cancel_batch` to stop early.

    By default the job skips files that are already searchable and overwrites
    each scanned PDF in place. Safe trial runs: set dry_run=true to only
    report what would be processed, and/or `limit` to cap how many files get
    OCR'd (skipped files do not count against the limit).

    Only one job per folder runs at a time; calling again while one is
    running returns the existing job.
    """
    folder = _resolve(params.folder_path)
    if not folder.is_dir():
        return f"Error: folder not found: {folder}"

    for existing in _JOBS.values():
        if existing["status"] == "running" and existing["folder"] == str(folder):
            return _format(
                {"message": "A batch job for this folder is already running; "
                            "poll batch_status or cancel_batch it first.",
                 **_job_snapshot(existing, tail=0)},
                params.response_format,
            )

    _prune_finished_jobs()
    job = {
        "job_id": uuid.uuid4().hex[:8],
        "status": "running",
        "folder": str(folder),
        "dry_run": params.dry_run,
        "started": time.time(),
        "finished": None,
        "cancel": False,
        "current": None,
        "total_found": None,
        "scanned": 0,
        "processed": 0,
        "skipped": 0,
        "failed": 0,
        "remaining": 0,
        "files": [],
        "error": None,
    }
    _JOBS[job["job_id"]] = job

    task = asyncio.create_task(_run_batch_job(job, params, folder))
    _JOB_TASKS.add(task)
    task.add_done_callback(_JOB_TASKS.discard)

    return _format(
        {"job_id": job["job_id"], "status": "running", "folder": str(folder),
         "dry_run": params.dry_run,
         "message": "Batch job started in the background. Poll batch_status "
                    "with this job_id to follow progress."},
        params.response_format,
    )


@mcp.tool(
    name="batch_status",
    annotations={
        "title": "Check background batch job progress",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def batch_status(params: BatchStatusInput) -> str:
    """Report progress of background batch OCR jobs started by batch_ocr_folder.

    With a job_id: returns that job's status ('running' | 'completed' |
    'cancelled' | 'failed'), counters (total_found, scanned, processed,
    skipped, failed, remaining), the file currently being OCR'd, and the
    last `tail` per-file results.

    Without a job_id: lists a summary of all known jobs.

    Jobs live in server memory: they are lost if the MCP client restarts
    (the job stops; already-OCR'd files keep their text layer).
    """
    if params.job_id:
        job = _JOBS.get(params.job_id)
        if job is None:
            known = ", ".join(_JOBS) or "none"
            return f"Error: no job with id '{params.job_id}'. Known jobs: {known}."
        return _format(_job_snapshot(job, params.tail), params.response_format)

    jobs = [_job_snapshot(j, tail=0) for j in _JOBS.values()]
    return _format({"jobs": jobs or "no batch jobs have run yet"}, params.response_format)


@mcp.tool(
    name="cancel_batch",
    annotations={
        "title": "Cancel a background batch job",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def cancel_batch(params: CancelBatchInput) -> str:
    """Request cancellation of a running batch job.

    The job stops before the next file; the file currently being OCR'd is
    finished first so it is never left half-written. Files already processed
    keep their new text layer.
    """
    job = _JOBS.get(params.job_id)
    if job is None:
        known = ", ".join(_JOBS) or "none"
        return f"Error: no job with id '{params.job_id}'. Known jobs: {known}."
    if job["status"] != "running":
        return _format(_job_snapshot(job, tail=0), params.response_format)

    job["cancel"] = True
    return _format(
        {"message": "Cancellation requested; the current file will finish first.",
         **_job_snapshot(job, tail=0)},
        params.response_format,
    )


@mcp.tool(
    name="ocr_zotero_attachment",
    annotations={
        "title": "OCR a Zotero attachment in place",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def ocr_zotero_attachment(params: ZoteroAttachmentInput) -> str:
    """Find the PDF(s) under a Zotero attachment key and OCR them in place.

    Resolves <zotero_storage>/<item_key>/ and OCRs any PDF found there,
    overwriting in place so Zotero re-indexes the searchable version.
    The item_key is the 8-character storage subfolder, NOT the parent item key.

    Requires 'zotero_storage' to be set in the config file or the
    ZOTERO_STORAGE environment variable. Set dry_run=True to preview which
    PDFs would be OCR'd without modifying anything.

    Returns item_key, folder, dry_run, and per-file results of {input, status, detail}.
    """
    if ZOTERO_STORAGE is None:
        return ("Error: Zotero storage path is not configured. Set 'zotero_storage' "
                "in config.json or the ZOTERO_STORAGE environment variable.")

    item_dir = ZOTERO_STORAGE / params.item_key
    if not item_dir.is_dir():
        return (f"Error: no storage folder for key '{params.item_key}' under {ZOTERO_STORAGE}. "
                f"Check the key, or update your configured zotero_storage path.")

    pdfs = await asyncio.to_thread(_iter_pdfs, item_dir, False)
    if not pdfs:
        return f"No PDF found in {item_dir}."

    results = []
    for pdf in pdfs:
        if not params.force and await asyncio.to_thread(_has_text_layer, pdf):
            results.append({"input": str(pdf), "status": "skipped", "detail": "already has text"})
            continue
        if params.dry_run:
            results.append({"input": str(pdf), "status": "would ocr", "detail": "dry run"})
            continue
        results.append(await _ocr_file(pdf, pdf, language=params.language,
                                       force=params.force, no_dict=params.no_dict))

    result = {"item_key": params.item_key, "folder": str(item_dir),
              "dry_run": params.dry_run, "results": results}
    return _format(result, params.response_format)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    mcp.run()  # stdio transport (default) — what Claude Desktop expects
