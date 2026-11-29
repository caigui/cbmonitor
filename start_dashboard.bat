@echo off
setlocal EnableExtensions
chcp 936 >nul
title CBMonitor Launcher (8100 + 5174)

set "ROOT=%~dp0"
set "ROOT=%ROOT:~0,-1%"
set "BACKEND=%ROOT%\backend"

echo ========================================
echo   CBMonitor ��תծ���
echo   ��� 8100 / ǰ�� 5174 �� FastAPI + Vite ˫����
echo ========================================
echo.

REM ---------- [1/4] Python ����������Ŀ .venv ���ȣ������� PATH ��� python ----------
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

REM ---------- [2/4] ���������������ճ� lofarb-master/start_dashboard.bat �ĲȿӾ��飩 ----------
REM PYTHONPATH����ֹ�̳� QMT / WorkBuddy ���ⲿ·�������� import ��ζ��ɰ� defusedxml ���� venv
set "PYTHONPATH="
REM ���������� VPN ������ HTTP(S)_PROXY��requests �ᱻ�ٳ֣�����ץȡȫ�� ProxyError ʧ��
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "http_proxy="
set "https_proxy="
set "ALL_PROXY="
set "all_proxy="

REM ---------- [2.5/4] �����Լ죺FastAPI ȫ�ײ��ڱ�׼�⣬ȱ��ֱ������ ----------
"%PY%" -c "import fastapi, uvicorn, sqlalchemy, pydantic" >nul 2>&1
if errorlevel 1 (
  echo [FATAL] ��ǰ Python ȱ������: fastapi / uvicorn / sqlalchemy / pydantic
  echo [FATAL] ��ǰ������: %PY%
  echo.
  echo �����Ƚ��������⻷����װ��requirements �ﶤ�� numpy==1.26��ֱ��װ��ϵͳ Python �ή����ͻ��:
  echo     cd /d "%BACKEND%"
  echo     python -m venv .venv
  echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
  echo װ�ú�����˫�����ű����ű����Զ������� %ROOT%\.venv��
  echo.
  pause
  exit /b 1
)

REM ---------- [2.6/4] ǰ��������node_modules ȱʧʱ�� npm install ----------
where npm >nul 2>&1
if errorlevel 1 (
  echo [FATAL] δ�ҵ� npm�����Ȱ�װ Node.js��ǰ����Ҫ Vite ������������
  pause
  exit /b 1
)
if not exist "%ROOT%\frontend\node_modules" (
  echo [�״�����] δ��⵽ frontend\node_modules����ʼ npm install��Լ 1~3 ���ӣ�...
  pushd "%ROOT%\frontend"
  call npm install
  popd
)


REM ---------- [3/4] �ͷŶ˿� 8100���ϴ�û�ظɾ��Ĳ���������ǿɱ ----------
REM �� Get-NetTCPConnection ȡ OwningProcess �� netstat �����ȣ��Ҳ�����ɱ�޹ؽ���
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8100 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
powershell -NoProfile -Command "for($i=0;$i -lt 5;$i++){ if(-not (Get-NetTCPConnection -LocalPort 8100 -State Listen -ErrorAction SilentlyContinue)){ break }; Start-Sleep -Seconds 1 }"

REM ---------- [3.5/4] ˳���ͷ�ǰ�˶˿� 5174 ----------
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 5174 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"

echo [1/2] ������� (8100) ...
start "CBMonitor Backend" cmd /k "cd /d %BACKEND% && %PY% main.py"
timeout /t 5 /nobreak >nul

echo [2/2] ����ǰ�� (5174) ...
start "CBMonitor Frontend" cmd /k "cd /d %ROOT%\frontend && npm run dev"
timeout /t 5 /nobreak >nul
start "" "http://127.0.0.1:5174/"

echo.
echo ========================================
echo   ��� API : http://127.0.0.1:8100
echo   API �ĵ� : http://127.0.0.1:8100/docs
echo   ǰ��ҳ�� : http://127.0.0.1:5174
echo   ֹͣ���ֱ���ǰ��/��˴��ڰ� Ctrl+C
echo ========================================
timeout /t 3 /nobreak >nul

REM ---------- [4/4] launch notice alert suite (separate window, independent of cbmonitor) ----------
REM main.bat itself does `cd /d %~dp0`, so launching the bat directly is enough.
set "NOTICE_BAT=%ROOT%\notice\main.bat"
if not exist "%NOTICE_BAT%" (
  echo [WARN] notice launcher not found: %NOTICE_BAT%
) else (
  echo [3/3] starting notice alerts (notice\main.bat) ...
  start "Notice Alerts" "%NOTICE_BAT%"
)
