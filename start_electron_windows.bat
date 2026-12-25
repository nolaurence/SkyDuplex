@echo off
setlocal
cd /d "%~dp0electron-app"
if not exist "node_modules" (
  echo [MiniSkydive] Installing Electron app dependencies...
  call npm install || exit /b 1
)
echo [MiniSkydive] Building Electron shell...
call npm run build || exit /b 1
echo [MiniSkydive] Launching MiniSkydive (Electron + Python Sidecar)...
call npx electron .
