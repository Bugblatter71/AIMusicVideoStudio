@echo off
setlocal
for %%I in ("%~dp0..") do set "PIPELINE_ROOT=%%~fI"
cd /d "%PIPELINE_ROOT%"

if exist "%PIPELINE_ROOT%\config.local.bat" call "%PIPELINE_ROOT%\config.local.bat"
set "_PY=%PINOKIO_PY%"
if "%_PY%"=="" set "_PY=python"

echo [Studio UI] Restarting ONLY the UI Server (:7860) — active renders keep running...
"%_PY%" -u "%PIPELINE_ROOT%\work\ui\process_ctl.py" restart-ui --port 7860 %*
endlocal
