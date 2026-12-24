@echo off
setlocal
cd /d "%~dp0electron-app"
if not exist "node_modules" (
  echo [MiniSkydive] Installing Electron + Fluent UI v9 dependencies...
  call npm install || exit /b 1
)
echo [MiniSkydive] Building Electron shell...
call npm run build || exit /b 1
echo [MiniSkydive] Launching MiniSkydive (Windows Fluent UI + Python Sidecar)...
call npx electron .
