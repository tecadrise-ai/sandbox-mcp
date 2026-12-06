@echo off
setlocal
set "HERE=%~dp0"
if "%HERE:~-1%"=="\" set "HERE=%HERE:~0,-1%"
for /f "usebackq delims=" %%i in (`wsl wslpath "%HERE%"`) do set "WSLDIR=%%i"
wsl -d Ubuntu -u root -- bash "%WSLDIR%/run-tests.sh"
exit /b %ERRORLEVEL%
