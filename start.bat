@echo off
setlocal
cd /d "%~dp0"

if not exist "%~dp0frontend\node_modules" (
  echo [ERROR] frontend\node_modules not found.
  echo Run first:  cd /d "%~dp0frontend" ^&^& npm install
  pause
  exit /b 1
)

for /f "delims=" %%i in ('wsl.exe wslpath -a -u "%CD%"') do set "WSLDIR=%%i"
if not defined WSLDIR (
  echo [ERROR] Cannot resolve WSL path. Is WSL installed?
  pause
  exit /b 1
)

echo Starting backend (WSL) on http://127.0.0.1:8787 ...
start "EASE API" wsl.exe bash -lc "cd '%WSLDIR%' && PYTHONPATH=. .venv/bin/python -m evolva.cli serve --host 127.0.0.1 --port 8787"

echo Starting frontend (Vite) on http://127.0.0.1:5173 ...
rem --strictPort: fail loudly instead of silently moving to 5174, which would
rem leave the browser below pointing at a stale dev server.
start "EASE Web" /d "%~dp0frontend" cmd /k "npm run dev -- --strictPort"

echo.
echo Close the two windows to stop the services.
echo Waiting for API and frontend (up to 60s) ...

set /a WAITED=0
:wait_services
curl -fsS -m 2 http://127.0.0.1:8787/api/health >nul 2>&1
if errorlevel 1 goto services_not_ready
curl -fsS -m 2 http://127.0.0.1:5173/ >nul 2>&1
if errorlevel 1 goto services_not_ready
goto services_ready

:services_not_ready
set /a WAITED+=1
if %WAITED% GEQ 60 goto services_timeout
timeout /t 1 /nobreak >nul
goto wait_services

:services_timeout
echo [WARN] Services not ready after 60s, opening the browser anyway.
echo        Check the "EASE API" and "EASE Web" windows for errors.

:services_ready
start "" "http://127.0.0.1:5173"

endlocal
