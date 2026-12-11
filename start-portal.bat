@echo off
rem Double-click to open the ASES portal. Needs Python 3.12 only.
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
set PYTHONUTF8=1
start "" /min cmd /c "ping -n 4 127.0.0.1 >nul && start http://127.0.0.1:8765/#launch"
py -3.12 -m ases portal serve
pause
