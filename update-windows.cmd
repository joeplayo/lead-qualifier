@echo off
setlocal EnableExtensions DisableDelayedExpansion

if "%~1"=="" (
  echo Usage: update-windows.cmd "C:\path\to\existing\leadlift-v7.1"
  exit /b 1
)

set "target=%~f1"
if not exist "%target%\app\main.py" (
  echo Could not find an existing LeadLift app at "%target%".
  exit /b 1
)

if not exist "%target%\.venv\Scripts\python.exe" (
  echo Existing Python environment not found.
  exit /b 1
)
"%target%\.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
  echo Dependency installation failed. No app files were updated.
  exit /b 1
)

set "backup=%target%\leadlift-code-backup-%RANDOM%"
if exist "%backup%" (
  echo Backup folder already exists. Please run this command again.
  exit /b 1
)
mkdir "%backup%"
if errorlevel 1 goto failed
xcopy "%target%\app" "%backup%\app" /E /I /H /Y >nul
if errorlevel 1 goto failed
if exist "%target%\scripts" (
  xcopy "%target%\scripts" "%backup%\scripts" /E /I /H /Y >nul
  if errorlevel 1 goto failed
)

xcopy "%~dp0app" "%target%\app" /E /I /H /Y >nul
if errorlevel 1 goto failed
xcopy "%~dp0scripts" "%target%\scripts" /E /I /H /Y >nul
if errorlevel 1 goto failed
copy /Y "%~dp0requirements.txt" "%target%\requirements.txt" >nul
if errorlevel 1 goto failed
copy /Y "%~dp0.env.example" "%target%\.env.example" >nul
if errorlevel 1 goto failed

echo Update installed. Existing code backup: "%backup%"
echo Your .env and database were not replaced.
echo Start the app and worker again from your existing LeadLift folder.
exit /b 0

:failed
echo Update did not finish. Check the messages above.
echo If the backup folder exists, it is at "%backup%".
exit /b 1
