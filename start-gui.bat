@echo off
rem agent-term GUI launcher. ASCII only + PYTHONIOENCODING=utf-8 (see windows-bat gotchas).
set PYTHONIOENCODING=utf-8
python "%~dp0frontend.py" %*
