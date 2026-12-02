@echo off
rem Double-click to start Local AI Dashboard at http://127.0.0.1:8888
cd /d "%~dp0"
py -3 -m pip install -q -r requirements.txt
start "" http://127.0.0.1:8888
py -3 app.py
pause
