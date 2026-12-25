@echo off
setlocal
cd /d "%~dp0electron-app"
if not exist "node_modules" (
  echo [SkyDuplex] Installing Electron app dependencies...
  call npm install || exit /b 1
)
echo [SkyDuplex] Building Electron shell...
call npm run build || exit /b 1
echo [SkyDuplex] Launching SkyDuplex (Electron + Python Sidecar)...
call npx electron .
