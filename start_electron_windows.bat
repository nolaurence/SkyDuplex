@echo off
setlocal EnableExtensions
cd /d "%~dp0electron-app" || goto :fail

if not exist "node_modules" goto :install_deps
if not exist "node_modules\.package-lock.json" goto :install_deps

node -e "const fs=require('fs');const pkg=JSON.parse(fs.readFileSync('package.json','utf8'));const deps=Object.assign({},pkg.dependencies,pkg.devDependencies);for(const k of Object.keys(deps)){if(!fs.existsSync('node_modules/'+k+'/package.json'))process.exit(1);}const lockMtime=fs.statSync('node_modules/.package-lock.json').mtimeMs;for(const f of ['package.json','package-lock.json']){if(fs.existsSync(f)&&fs.statSync(f).mtimeMs>lockMtime+1000)process.exit(1);}" >nul 2>&1
if errorlevel 1 goto :install_deps
goto :check_electron

:install_deps
echo [SkyDuplex] Installing / syncing Electron app dependencies...
call npm install || goto :fail

:check_electron
if not exist "node_modules\electron\dist\electron.exe" (
  echo [SkyDuplex] Installing Electron binary...
  call node node_modules\electron\install.js || goto :fail
)

if /i "%~1"=="--no-build" (
  if exist "dist\main\main\index.js" goto :launch
)

echo [SkyDuplex] Building Electron shell...
call npm run build || goto :fail

:launch
echo [SkyDuplex] Launching SkyDuplex (Electron + Python Sidecar)...
set "ELECTRON_RUN_AS_NODE="
if exist "node_modules\.bin\electron.cmd" (
  call "node_modules\.bin\electron.cmd" .
) else (
  call npx electron .
)
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo [SkyDuplex] Launch failed with exit code %ERRORLEVEL%.
echo %cmdcmdline% | find /i "/c" >nul && pause
exit /b 1
