@echo off
rem Sets up the Tally Connector and starts it every time this Windows user signs in.
rem Keep this file and tally_connector.py together in one folder, for example C:\TallyConnector
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
  pause
  exit /b 1
)
python tally_connector.py --setup
if errorlevel 1 (
  echo.
  echo Fix the point marked above, then run this file again.
  pause
  exit /b 1
)
for /f "delims=" %%P in ('python -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))"') do set PYW=%%P
schtasks /create /f /tn "Tally Connector" /sc onlogon /tr "\"%PYW%\" \"%~dp0tally_connector.py\""
schtasks /run /tn "Tally Connector"
echo.
echo The connector is running and will start by itself at every sign-in. Log: %~dp0tally_connector.log
pause
