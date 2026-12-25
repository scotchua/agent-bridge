@echo off
setlocal
title Agent Bridge setup
if not exist "%~dp0setup_bridge.py" (
  echo First right-click the downloaded zip file and choose Extract All. Then open this file in the new folder.
  goto end
)
rem Looking for Python must not install one.
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
rem The Microsoft Store copy cannot be used to start the bridge later.
set "CHECK=import sys; sys.exit(sys.version_info[0] != 3 or sys.version_info[1] not in range(11, 100) or 'windowsapps' in sys.executable.lower())"
call :find
if defined PY goto run
echo Agent Bridge needs Python, a free program.
where winget >nul 2>nul || goto nopython
set "OK="
set /p "OK=Type y and press Enter to install it now with Windows' own installer: "
if /i "%OK%"=="y" goto install
if /i "%OK%"=="yes" goto install
echo Nothing was installed. Open this file again when you are ready.
goto end
:install
echo If it seems stuck, look for a permission box in the taskbar.
rem Without the shared launcher, Windows asks for no permission and an older Python is no obstacle.
winget install --id Python.Python.3.13 --exact --source winget --scope user --custom "Include_launcher=0"
call :find
if defined PY goto run
:nopython
echo Install Python from https://www.python.org/downloads/ and then open this file again.
goto end
:run
%PY% -P "%~dp0setup_bridge.py" start
:end
echo.
pause
exit /b

:find
set "PY="
py -3 -c "%CHECK%" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "%CHECK%" >nul 2>nul && set "PY=python"
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY "%%~D\python.exe" -c "%CHECK%" >nul 2>nul && set PY="%%~D\python.exe"
exit /b
