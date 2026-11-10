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
start "EASE Web" /d "%~dp0frontend" cmd /k "npm run dev"

echo.
echo Close the two windows to stop the services.
echo Opening browser in 6 seconds ...
timeout /t 6 /nobreak >nul
start "" "http://127.0.0.1:5173"

endlocal
