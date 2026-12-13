@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0.."

set "PY_EXEC="
for %%B in ("%USERPROFILE%\pinokio" "%LOCALAPPDATA%\pinokio" "C:\pinokio" "D:\pinokio" "E:\pinokio" "F:\pinokio") do (
    for %%P in (
        "%%~B\api\wan.git\app\venv\Scripts\python.exe"
        "%%~B\api\wan.git\app\env\Scripts\python.exe"
        "%%~B\api\wan.git\env\Scripts\python.exe"
        "%%~B\api\Wan2GP.git\app\venv\Scripts\python.exe"
    ) do (
        if "!PY_EXEC!"=="" if exist %%~P set "PY_EXEC=%%~P"
    )
)
if "%PY_EXEC%"=="" set "PY_EXEC=python"

set "DAEMON_SCRIPT=work\remote_wgp_daemon.py"
if not exist "%DAEMON_SCRIPT%" if exist "remote_wgp_daemon.py" set "DAEMON_SCRIPT=remote_wgp_daemon.py"

"%PY_EXEC%" -u "%DAEMON_SCRIPT%" --setup
if errorlevel 1 (
    pause
    exit /b %ERRORLEVEL%
)

set /p "START_NOW=Start Remote GPU worker daemon now? [Y/n]: "
if /i not "%START_NOW%"=="n" (
    call "%~dp0start_remote_wgp_daemon.bat"
)
endlocal
