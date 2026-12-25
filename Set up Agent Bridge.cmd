@echo off
setlocal
title Agent Bridge setup
if not exist "%~dp0setup_bridge.py" (
  echo First right-click the downloaded zip file and choose Extract All. Then open this file in the new folder.
  goto end
)
set "PY="
call :find
if defined PY goto run
echo Agent Bridge needs Python, a free program.
where winget >nul 2>nul || goto nopython
set /p "OK=Install it now with Windows' own installer? [Y/n] "
if /i "%OK%"=="n" goto end
if /i "%OK%"=="no" goto end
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
call :try py -3
if not defined PY call :try python
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY call :try "%%~D\python.exe"
exit /b

:try
rem The Microsoft Store copy cannot be used to start the bridge later.
%* -c "import sys; sys.exit(sys.version_info[0] != 3 or sys.version_info[1] not in range(11, 100) or 'windowsapps' in sys.executable.lower())" >nul 2>nul && set PY=%*
exit /b
