@echo off
rem Double-click to start Local AI Dashboard at http://127.0.0.1:8888
cd /d "%~dp0"
set "VENV=%~dp0.venv"
set "VPY=%VENV%\Scripts\python.exe"
if not exist "%VPY%" (
  echo Creating dashboard virtual environment...
  py -3 -m venv "%VENV%" || goto :fail
)
"%VPY%" -c "import flask, yaml, psutil" >nul 2>&1
if errorlevel 1 (
  echo Installing dashboard dependencies...
  "%VPY%" -m pip install -q -r requirements.txt || goto :fail
)
start "" http://127.0.0.1:8888
"%VPY%" app.py
goto :eof
:fail
echo Dashboard failed to start. See messages above.
pause
exit /b 1
