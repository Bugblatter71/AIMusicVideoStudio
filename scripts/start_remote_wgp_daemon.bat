@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0.."

REM ============================================================================
REM AIMusicVideoStudio - Start Remote Wan2GP Worker Daemon (Run on PC 2 / 3070)
REM Reads persistent settings from remote_wgp_worker.env when present and
REM automatically restarts cleanly when pushed an update (exit code 42).
REM ============================================================================

if exist "remote_wgp_worker.env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in ("remote_wgp_worker.env") do (
        set "K=%%A"
        set "V=%%B"
        if not "!K!"=="" if not defined !K! set "!K!=!V!"
    )
)

if "%REMOTE_WGP_PORT%"=="" set "REMOTE_WGP_PORT=7865"

set "PY_EXEC="
if defined PINOKIO_PY if exist "%PINOKIO_PY%" set "PY_EXEC=%PINOKIO_PY%"
if "%PY_EXEC%"=="" if defined WGP_PYTHON if exist "%WGP_PYTHON%" set "PY_EXEC=%WGP_PYTHON%"

if "%PY_EXEC%"=="" if defined WGP_ROOT (
    if exist "%WGP_ROOT%\venv\Scripts\python.exe" set "PY_EXEC=%WGP_ROOT%\venv\Scripts\python.exe"
    if "!PY_EXEC!"=="" if exist "%WGP_ROOT%\..\env\Scripts\python.exe" set "PY_EXEC=%WGP_ROOT%\..\env\Scripts\python.exe"
    if "!PY_EXEC!"=="" if exist "%WGP_ROOT%\env\Scripts\python.exe" set "PY_EXEC=%WGP_ROOT%\env\Scripts\python.exe"
)

if "%PY_EXEC%"=="" (
    for %%B in (
        "%USERPROFILE%\pinokio"
        "%LOCALAPPDATA%\pinokio"
        "C:\pinokio"
        "D:\pinokio"
        "E:\pinokio"
        "F:\pinokio"
    ) do (
        for %%P in (
            "%%~B\api\wan.git\app\venv\Scripts\python.exe"
            "%%~B\api\wan.git\app\env\Scripts\python.exe"
            "%%~B\api\wan.git\env\Scripts\python.exe"
            "%%~B\api\Wan2GP.git\app\venv\Scripts\python.exe"
            "%%~B\api\Wan2GP.git\app\env\Scripts\python.exe"
        ) do (
            if "!PY_EXEC!"=="" if exist %%~P set "PY_EXEC=%%~P"
        )
    )
)

if "%PY_EXEC%"=="" if exist "work\ui\server.py" (
    for /f "delims=" %%I in ('python -c "import sys; sys.path.insert(0, 'work'); from ui.server import resolve_engine_python; print(resolve_engine_python())" 2^>nul') do (
        if exist "%%I" set "PY_EXEC=%%I"
    )
)

if "%PY_EXEC%"=="" set "PY_EXEC=python"

set "PYTHONUNBUFFERED=1"
set "PYTHONUTF8=1"
set "REMOTE_WGP_WRAPPER=1"
set "DAEMON_SCRIPT=work\remote_wgp_daemon.py"
if not exist "%DAEMON_SCRIPT%" if exist "remote_wgp_daemon.py" set "DAEMON_SCRIPT=remote_wgp_daemon.py"

:run_loop
echo [RemoteWGP] Using Python: "%PY_EXEC%"
"%PY_EXEC%" -u "%DAEMON_SCRIPT%" --port %REMOTE_WGP_PORT% %*
set "EXIT_CODE=%ERRORLEVEL%"
if "%EXIT_CODE%"=="42" (
    echo [RemoteWGP] Restarting daemon after remote update...
    timeout /t 1 /nobreak >nul
    goto :run_loop
)
endlocal
