@echo off
rem Run the server from this folder with its own Python environment (.venv),
rem so a new or repaired system Python cannot break it. Ghostscript comes from
rem the system install, which is already on PATH.
"%~dp0.venv\Scripts\python.exe" "%~dp0ocrmypdf_server.py"
