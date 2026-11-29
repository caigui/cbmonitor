@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title broad_based - daily update (index options + risk premium)

rem ---- Python with pandas/numpy/matplotlib/akshare/lxml (cbmonitor .venv lacks matplotlib) ----
set "PYCMD=C:\Users\admin\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe"
if not exist "%PYCMD%" (
    where python >nul 2>nul
    if not errorlevel 1 (
        set "PYCMD=python"
    ) else (
        where py >nul 2>nul
        if not errorlevel 1 set "PYCMD=py -3"
    )
)

set "AUTO=0"
if /i "%~1"=="/auto" set "AUTO=1"

echo [%DATE% %TIME%] broad_based update start (python=%PYCMD%, auto=%AUTO%) >> "%~dp0broad_based_update.log"

rem ---- [1/2] index options panel ----
echo [1/2] index_options_panel.py --update
if "%AUTO%"=="1" (
    "%PYCMD%" "%~dp0index_options_panel.py" --update >> "%~dp0index_options_update.log" 2>&1
) else (
    "%PYCMD%" "%~dp0index_options_panel.py" --update
)
set "RC1=%ERRORLEVEL%"

rem ---- [2/2] risk premium panel ----
echo [2/2] risk_premium_panel.py --update
if "%AUTO%"=="1" (
    "%PYCMD%" "%~dp0risk_premium_panel.py" --update >> "%~dp0risk_premium_update.log" 2>&1
) else (
    "%PYCMD%" "%~dp0risk_premium_panel.py" --update
)
set "RC2=%ERRORLEVEL%"

echo [%DATE% %TIME%] done: index_rc=%RC1% risk_premium_rc=%RC2% >> "%~dp0broad_based_update.log"

echo.
echo index options : exit %RC1%
echo risk premium  : exit %RC2%
echo Logs: index_options_update.log / risk_premium_update.log / broad_based_update.log

rem Scheduled task calls with /auto - never pause in that case.
if "%AUTO%"=="1" goto no_pause
if defined NOTICE_NO_PAUSE goto no_pause
pause
:no_pause
endlocal
