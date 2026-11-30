@echo off
rem celium cam: plug in the XIAO ESP32S3 Sense, run this, open http://127.0.0.1:8771
cd /d "%~dp0"
if "%CELIUM_PYTHON%"=="" set CELIUM_PYTHON=%USERPROFILE%\Desktop\00_env\new\tools\transcribe\env\Scripts\python.exe
if not exist "%CELIUM_PYTHON%" set CELIUM_PYTHON=python
start "" http://127.0.0.1:8771
"%CELIUM_PYTHON%" -u cam.py %*
pause
