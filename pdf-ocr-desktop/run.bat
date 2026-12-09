@echo off
setlocal
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
  echo Python was not found.
  echo Install Python 3.10 or newer from https://www.python.org/downloads/
  echo During setup, turn on "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist "%~dp0.venv\Scripts\python.exe" (
  echo Creating a local Python environment...
  python -m venv "%~dp0.venv"
  if errorlevel 1 (
    echo Could not create the local environment.
    pause
    exit /b 1
  )
)

echo Installing Python packages...
"%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
  echo.
  echo Could not install the Python packages. Check the internet connection and run this again.
  pause
  exit /b 1
)

"%SystemRoot%\System32\wscript.exe" //nologo "%~dp0run.vbs"
exit /b 0
