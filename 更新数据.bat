@echo off
setlocal
cd /d "%~dp0"

REM SignalHub: refresh lagging daily bars + rebuild front-end JSON.
REM index-signals.json / sector-trends.json stopped generating 2026-12-03.
REM This script refreshes indices, institutions, ETF, ETF share flow, broad inflow,
REM and rebuilds etf-volume-events.json. Sector (90 THS industry indices) is no longer
REM pulled here -- no consumer, 10-30 min full refresh.
REM Run python -m pipeline.bootstrap if you really need sector data.
REM
REM Usage:
REM   update-data.bat            refresh missing bars, then rebuild (default)
REM   update-data.bat --force    ignore "already backfilled today" mark

set "PY="

if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
  if not errorlevel 1 set "PY=.venv\Scripts\python.exe"
)

if not defined PY (
  py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
  if not errorlevel 1 set "PY=py -3"
)

if not defined PY (
  python3 -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
  if not errorlevel 1 set "PY=python3"
)

if not defined PY (
  python -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
  if not errorlevel 1 set "PY=python"
)

if not defined PY goto :no_python

echo ============================================================
echo   SignalHub Refresh + Rebuild
echo ============================================================
echo.

set "FORCE="
for %%A in (%1 %2) do (
  if /i "%%~A"=="--force" set "FORCE=--force"
  if /i "%%~A"=="/f" set "FORCE=--force"
)

echo Mode: refresh missing indices / institutions / ETFs / share flow / broad inflow,
echo then rebuild etf-volume-events.json. Sector data NOT refreshed here (no consumer).
echo.

%PY% pipeline\refresh_and_rebuild.py %FORCE%
if errorlevel 1 goto :failed

echo.
echo [OK] Done. data\etf-volume-events.json refreshed.
echo index-signals.json / sector-trends.json are not touched (stopped 2026-12-03).
echo Running service picks up changes within 30 seconds; no restart needed.
echo.

%PY% pipeline\report_asof.py
goto :end

:failed
echo.
echo [FAILED] Refresh + rebuild did not complete.
echo Existing data files kept unchanged. Check error output above.

:end
echo.
pause
goto :eof

:no_python
echo.
echo [ERROR] Python 3.10+ not found.
echo The "python" on PATH may be Python 2, which this project does not support.
echo Fix: install Python 3.10+ and check "Add python.exe to PATH",
echo or run: py -3 -m venv .venv
echo.
pause