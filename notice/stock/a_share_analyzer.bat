@echo off
setlocal EnableExtensions
rem Save script dir BEFORE any SHIFT (SHIFT overwrites %0 and breaks %~dp0)
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"
title A-share market analyzer - one-click

rem ============================================================
rem  One-click pipeline for A-share market concentration analysis
rem
rem  Steps:
rem    [1/3] update all_a_code.csv  (auto: trading days only)
rem    [2/3] ensure tmt_industry_stocks.csv (generate if missing)
rem    [3/3] run a_share_analyzer.py -> amount_result.csv
rem
rem  Options:
rem    /force        force refresh all_a_code.csv even on non-trading days
rem    /refresh-tmt  force regenerate tmt_industry_stocks.csv (slow, akshare)
rem    /auto         no pause at the end (for scheduled tasks)
rem ============================================================

rem ---- locate a Python 3 that has akshare + pandas + numpy + requests ----
set "PYCMD="
set "STORE_PY=C:/Users/admin/AppData/Local/Microsoft/WindowsApps/PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0/python.exe"
if exist "%STORE_PY%" (
    "%STORE_PY%" -c "import akshare, pandas, numpy, requests" >nul 2>&1
    if not errorlevel 1 set "PYCMD=%STORE_PY%"
)
if not defined PYCMD (
    python -c "import akshare, pandas, numpy, requests" >nul 2>&1
    if not errorlevel 1 set "PYCMD=python"
)
if not defined PYCMD (
    where py >nul 2>nul
    if not errorlevel 1 set "PYCMD=py -3"
)
if not defined PYCMD (
    echo [ERROR] Python 3 with akshare/pandas/numpy/requests not found.
    pause
    exit /b 1
)

rem ---- parse options (SHIFT below clobbers %~dp0, hence SCRIPT_DIR) ----
set "CODE_ARG="
set "REFRESH_TMT=0"
set "AUTO=0"
:parse
if "%~1"=="" goto parsed
if /i "%~1"=="/force"        set "CODE_ARG=--force"
if /i "%~1"=="/refresh-tmt"  set "REFRESH_TMT=1"
if /i "%~1"=="/auto"         set "AUTO=1"
shift
goto parse
:parsed

echo [%DATE% %TIME%] start (python=%PYCMD%, force=%CODE_ARG%, refresh_tmt=%REFRESH_TMT%) >> "%SCRIPT_DIR%a_share_analyzer.log"
echo Python: %PYCMD%
echo.

rem ---- [1/3] refresh all_a_code.csv (trading-day aware) ----
echo [1/3] update all_a_code.csv ...
"%PYCMD%" "%SCRIPT_DIR%get_all_code.py" %CODE_ARG%
set "RC1=%ERRORLEVEL%"

rem ---- [2/3] ensure tmt_industry_stocks.csv ----
echo.
echo [2/3] check tmt_industry_stocks.csv ...
if "%REFRESH_TMT%"=="1" (
    echo refresh TMT industry list ^(this calls akshare, may take a while^) ...
    "%PYCMD%" "%SCRIPT_DIR%get_sina_industry_stocks.py"
    set "RC2=%ERRORLEVEL%"
) else if not exist "%SCRIPT_DIR%tmt_industry_stocks.csv" (
    echo TMT list missing, generating it ...
    "%PYCMD%" "%SCRIPT_DIR%get_sina_industry_stocks.py"
    set "RC2=%ERRORLEVEL%"
) else (
    echo TMT list exists, skip ^(use /refresh-tmt to force^).
    set "RC2=0"
)

rem ---- [3/3] run the analysis ----
echo.
echo [3/3] run a_share_analyzer.py ...
"%PYCMD%" "%SCRIPT_DIR%a_share_analyzer.py"
set "RC3=%ERRORLEVEL%"

echo [%DATE% %TIME%] done: code=%RC1% tmt=%RC2% analyze=%RC3% >> "%SCRIPT_DIR%a_share_analyzer.log"
echo.
echo ============================================================
echo Done. code=%RC1%  tmt=%RC2%  analyze=%RC3%
echo Result: "%SCRIPT_DIR%amount_result.csv"
echo Log:    "%SCRIPT_DIR%a_share_analyzer.log"
echo ============================================================

if "%AUTO%"=="1" goto no_pause
pause
:no_pause
endlocal
