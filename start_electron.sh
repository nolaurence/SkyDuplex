#!/bin/bash
# One-command launcher for SkyDuplex Electron UI + Python Sidecar (macOS / Linux)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$ROOT/electron-app"

# 1. Ensure Python backend virtualenv (.venv)
if [ ! -x "$ROOT/.venv/bin/python" ]; then
  echo "[MiniSkydive] .venv not found, setting up Python backend..."
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 "$ROOT/.venv" || uv venv "$ROOT/.venv"
    uv pip install --python "$ROOT/.venv/bin/python" -e "$ROOT"
    uv pip install --python "$ROOT/.venv/bin/python" --no-deps silero-vad || \
      echo "[MiniSkydive] silero-vad optional install skipped (will fall back to energy VAD)."
  else
    python3 -m venv "$ROOT/.venv"
    "$ROOT/.venv/bin/python" -m pip install --upgrade pip
    "$ROOT/.venv/bin/python" -m pip install -e "$ROOT"
    "$ROOT/.venv/bin/python" -m pip install --no-deps silero-vad || true
  fi
fi

cd "$APP_DIR"

# 2. Ensure Node dependencies & Electron binary
if [ ! -d "node_modules" ]; then
  echo "[MiniSkydive] Installing Electron app dependencies..."
  npm install
fi

if [ ! -f "node_modules/electron/path.txt" ] || [ ! -d "node_modules/electron/dist" ]; then
  echo "[MiniSkydive] Installing Electron binary..."
  node node_modules/electron/install.js
fi

# 3. Build & launch (pass --no-build to skip rebuild if dist/ already exists)
if [ "${1:-}" != "--no-build" ] || [ ! -f "dist/main/main/index.js" ]; then
  echo "[MiniSkydive] Building Electron app..."
  npm run build
fi

echo "[MiniSkydive] Launching MiniSkydive (Electron + Python Sidecar)..."
exec ./node_modules/.bin/electron .
