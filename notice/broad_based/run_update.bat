@echo off
setlocal

rem Move to the directory where this .bat file lives
cd /d "%~dp0"

rem ---- Prefer Python with pandas/numpy/matplotlib/akshare/lxml ----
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

echo Working dir: %CD%
echo Command    : %PYCMD% index_options_panel.py --update
echo.

if /i "%~1"=="/auto" (
    %PYCMD% index_options_panel.py --update >> "%~dp0index_options_update.log" 2>&1
) else (
    %PYCMD% index_options_panel.py --update
)
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo [OK] index_options_panel.py --update finished successfully.
) else (
    echo [ERROR] index_options_panel.py --update failed with exit code %RC%.
)

:end
echo.
rem Scheduled task calls this with /auto - never pause in that case.
if /i "%~1"=="/auto" goto no_pause
if defined NOTICE_NO_PAUSE goto no_pause
pause
:no_pause
endlocal
