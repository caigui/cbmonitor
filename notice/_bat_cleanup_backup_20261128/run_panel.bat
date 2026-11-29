@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title broad_based - risk premium panel

rem ---- Prefer the Python that has pandas/numpy/matplotlib/akshare/lxml ----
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

if not defined PYCMD (
    echo [ERROR] Python not found. Please install Python 3 with pandas/numpy/matplotlib/akshare/lxml.
    goto end
)

echo Working dir : %CD%
echo Command     : %PYCMD% risk_premium_panel.py --update
echo.

if /i "%~1"=="/auto" (
    "%PYCMD%" "%~dp0risk_premium_panel.py" --update >> "%~dp0risk_premium_update.log" 2>&1
) else (
    "%PYCMD%" "%~dp0risk_premium_panel.py" --update
)
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo [OK] risk_premium_panel.py --update finished successfully.
) else (
    echo [ERROR] risk_premium_panel.py --update failed with exit code %RC%.
)

:end
echo.
rem Scheduled task calls with /auto - never pause in that case.
if /i "%~1"=="/auto" goto no_pause
if defined NOTICE_NO_PAUSE goto no_pause
pause
:no_pause
endlocal
