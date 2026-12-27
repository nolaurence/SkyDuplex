<div align="center">
  <img src="assets/logo.png" width="112" height="112" alt="SkyDuplex Logo" />
  <h1>SkyDuplex</h1>
  <p><strong>Full-Duplex Real-Time Voice &amp; Vision Desktop Computer-Use Agent</strong></p>
  <p>Speak naturally, interrupt anytime, and watch your desktop act in real time.</p>

  <p>
    <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS-0ea5e9?style=flat-square" alt="Platform: Windows | macOS" />
    <img src="https://img.shields.io/badge/Desktop-Electron%2033%20%2B%20React%2018-4f46e5?style=flat-square&logo=electron&logoColor=white" alt="Electron + React" />
    <img src="https://img.shields.io/badge/Backend-Python%203.11%2B%20Sidecar-3b82f6?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
  </p>

  <p>
    <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
  </p>
</div>

---

## Overview

**SkyDuplex** is a cross-platform, full-duplex desktop Computer-Use Agent built with an **Electron + React** frontend shell and a high-speed **Python Sidecar** execution engine.

By decoupling the **real-time multimodal voice loop** from **multi-step GUI planning & execution**, SkyDuplex lets you talk, steer, or interrupt the agent naturally while it observes your screen and operates mouse and keyboard actions asynchronously in the background.

## Key Features

- **Pluggable Full-Duplex Voice Frontend (Non-Blocking)**
  - Native support for **ModelBest MiniCPM-o 5.5**, **Qwen-Omni-Realtime**, **GLM-Realtime**, **OpenAI Realtime**, **Gemini Live**, **Zero-PyTorch Local GGUF Omni (`llama-omni-server` + MiniCPM-o 4.5)**, and **Offline Local ASR Fallback (Silero VAD + SenseVoice-Small)**.
  - Live **barge-in** interruption: start speaking anytime to cut in, redirect (`steer_cua`), or stop (`stop_cua`) running tasks without blocking the audio stream.
- **Dual-Brain Execution Sidecar (Fast Action + Deep Reflection)**
  - Supports **Antigravity ACP** standalone OAuth login as well as any **OpenAI-compatible Vision LLM API** (DeepSeek, Qwen-VL, OpenAI, vLLM, SGLang, etc.).
  - **Turbo reflection**, native pixel coordinate grounding (`coord_space = "pixel"`, with optional `0..1000` normalized mode), pointer landing feedback, and cross-app **Computer Memory** for long-horizon context recall.
- **Hybrid Visual + Accessibility Perception**
  - Combines live screen capture with lightweight **macOS AX Tree** and **Windows UIA** element inspection (`ui_tree_enabled`, batched `IUIAutomationCacheRequest` + Windows taskbar capture) and snapshot-scoped **`@eN` element references** (e.g. `click @e1`, with fail-closed `STALE_REF` guard), plus silent fallback to pure vision when needed.
- **Native-Feel Floating Desktop UI**
  - **Floating Companion Pill**: Frameless, translucent always-on-top control bar automatically excluded from screen capture (`setContentProtection`) so the vision model never gets distracted by the UI.
  - **Virtual AI Cursor & Live Subtitles**: Full-screen click-through overlay visualizing where the agent clicks, scrolls, or types with animated ripples and real-time captions.
  - **Unified Settings Center**: Clean Ant Design settings window covering Realtime Voice, Execution Brain (VLM), Local GGUF Models (with mirror acceleration & VRAM progress), macOS TCC Permissions, and Global Hotkeys.
- **Safety-First Guardrails**
  - High-risk action approval dialog for sensitive operations (deleting files, payments, sending messages, etc.).
  - Global emergency abort hotkey (`Ctrl+Shift+Esc` / `Cmd+Shift+Esc`), **Dry-Run** simulation mode, and loopback-only (`127.0.0.1`) API origin/host security guard.

## Architecture

```text
┌────────────────────────────────────────────────────────────────────┐
│                    Electron Desktop Shell                          │
│  ┌──────────────┐  ┌──────────────────┐  ┌──────────────────────┐  │
│  │ Floating Bar │  │  Cursor Overlay  │  │   Settings Center    │  │
│  └──────┬───────┘  └────────▲─────────┘  └──────────┬───────────┘  │
│         │ Mic / Speaker     │ Cursor & Captions     │ Config / TCC │
│         ▼                   │                       ▼              │
│  ┌──────────────────────────┴───────────────────────────────────┐  │
│  │        Realtime Voice Manager (Full-Duplex WebSocket)        │  │
│  │  MiniCPM-o 5.5 · Qwen/GLM/OpenAI/Gemini · Local GGUF · ASR   │  │
│  └──────────────────────────┬───────────────────────────────────┘  │
└─────────────────────────────┼──────────────────────────────────────┘
                              │ Async Tool Calls (run / steer / stop)
                              │ & Live Status / Screen Frames (WS/HTTP)
                              ▼
┌────────────────────────────────────────────────────────────────────┐
│                Python Sidecar (127.0.0.1:8790)                     │
│  ┌──────────────────────┐        ┌──────────────────────────────┐  │
│  │   Dual-Brain Agent   │◄──────►│  VLM Brain / Antigravity ACP │  │
│  │ Fast Action · Turbo  │        │  OpenAI-Compat · Memory      │  │
│  │ Reflect · Safety Gate│        └──────────────────────────────┘  │
│  └──────────┬───────────┘                                          │
│             ▼                                                      │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │   OS Executors + Hybrid Perception (Screen + AX Tree / UIA)  │  │
│  │        Windows (Per-Monitor v2 DPI) · macOS · Linux          │  │
│  └──────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────┘
```

## Supported Providers

### 1. Real-Time Voice Frontend

| Preset ID | Provider | Default Model | Multimodal Frames & Tool Calling |
| :--- | :--- | :--- | :---: |
| `minicpm_o_5_5` | **ModelBest MiniCPM-o 5.5** *(Recommended)* | `MiniCPM-o-5.5` | Yes |
| `qwen_omni_realtime` | Alibaba DashScope Qwen-Omni-Realtime | `qwen-omni-turbo-realtime` | Yes |
| `glm_realtime` | Zhipu GLM-Realtime | `glm-realtime` | Yes |
| `openai_realtime` | OpenAI Realtime API | `gpt-4o-realtime-preview` | Yes |
| `gemini_live_1` | Google Gemini Live (`BidiGenerateContent`) | `gemini-live-2.5-flash-preview` | Yes |
| `local_omni` | Local Zero-PyTorch `llama-omni-server` | `minicpm-o-4.5` (GGUF) | Yes |
| `local_asr_fallback` | Offline Python Silero VAD + SenseVoice | `SenseVoiceSmall` | Audio-only |

### 2. Execution Brain (VLM Backend)

- **Antigravity ACP (`agy_acp`)**: Built-in OAuth login directly inside the Settings Center.
- **OpenAI-Compatible Vision API (`openai_compat`)**: Works with any vision-capable endpoint (`base_url`, `model`, `api_key`), including DeepSeek, Qwen-VL, OpenAI, or local vLLM / SGLang servers.

## Quick Start

### Prerequisites

- **Node.js** 18+ and **npm**
- **Python** 3.11+ (or [`uv`](https://docs.astral.sh/uv/) for automatic environment setup & standalone packaging)

### Launch on Windows

Double-click or run from a terminal:

```bat
start_electron_windows.bat
```

Pass `--no-build` to skip rebuilding Electron if `electron-app/dist` is already up to date.

### Launch on macOS / Linux

```bash
./start_electron.sh
```

The launcher automatically creates `.venv`, installs Python & Node dependencies, builds the Electron shell, and starts both the UI and Python Sidecar.

### First-Run Setup

1. Click the gear icon on the floating bar (or tray menu → **Open Settings**) to open the **Settings Center**.
2. In **Realtime Voice**, choose a provider preset (e.g., `MiniCPM-o 5.5` or `Local Omni GGUF`) and enter your endpoint / API key.
3. In **Execution Brain (VLM)**, either sign in with **Antigravity ACP** or configure your OpenAI-compatible Vision LLM API.
4. *(macOS only)* Open the **System Permissions** tab to verify and grant **Screen Recording**, **Accessibility**, and **Microphone** permissions with one click.

## Packaging Standalone Installers

SkyDuplex bundles a self-contained Python runtime (`electron-app/scripts/prepare-python.mjs`, powered by `uv`) so end users do not need a pre-installed Python environment.

### Windows (`x64` NSIS Installer)

```bash
cd electron-app
npm install
npm run dist:nsis
```

Output: `release/SkyDuplex-Setup-<version>-x64.exe`

### macOS (`arm64` DMG)

```bash
cd electron-app
npm install
npm run dist:mac
```

Output: `release/SkyDuplex-<version>-arm64.dmg`

## Default Hotkeys & Configuration

| Shortcut | Action |
| :--- | :--- |
| `Ctrl + Shift + Space` / `Cmd + Shift + Space` | Wake / pause voice interaction |
| `Ctrl + Shift + Esc` / `Cmd + Shift + Esc` | Emergency abort current task immediately |

Core backend tuning parameters (context window, `runs/` retention `runs_max_count = 30` / `runs_max_age_days = 14`, VAD/ASR, `coord_space = "pixel"`, `reflect_mode = "turbo"`, `ui_tree_enabled`, `proactive_screen_watch`, loopback security) live in [`config.toml`](config.toml) and can also be adjusted from the Settings UI.

## Project Structure

```text
SkyDuplex/
├── electron-app/            # Primary cross-platform Electron + React + Ant Design desktop app
│   ├── build/               # App icons (icon.ico, icon.icns)
│   ├── scripts/             # Standalone Python bundler & macOS afterPack signing
│   └── src/
│       ├── main/            # Tray, windows, global hotkeys, Sidecar lifecycle manager
│       ├── renderer/        # FloatingBar, CursorOverlay, SettingsWindow, ConfirmDialog, Realtime audio
│       └── shared/          # Shared TypeScript IPC & Sidecar protocol definitions
├── src/skydive_agent/       # Python Sidecar engine & Computer-Use backend
│   ├── actions/             # Windows / macOS / Linux / Android executors, AX/UIA ui_tree, bash tool
│   ├── agent/               # Fast/slow runtime, prompts, turbo reflector
│   ├── api/                 # Starlette HTTP/WS server & loopback security guard
│   ├── audio/               # Silero VAD, SenseVoice local ASR, Windows AEC
│   ├── context/             # Append-only KV-friendly context & cross-app Computer Memory
│   ├── diagnostics/         # Offline runs/ replay, UIA @eN metrics & self-contained HTML report CLI
│   ├── llm/                 # OpenAI-compat VLM client, Antigravity ACP provider, Realtime bridge
│   ├── models/              # Zero-PyTorch GGUF model manager & llama-omni-server runner
│   └── sidecar/             # Sidecar engine, fast-path dispatch, risk safety gate
├── app/                     # Native macOS SwiftUI client
├── windows/                 # Legacy lightweight Windows client & Go launcher
├── android/                 # Android companion preview client
├── plugin/                  # MCP server & skill integration
├── skydive-arena/           # Offline interactive real-time benchmark suite
├── tests/                   # Automated pytest test suites
├── config.toml              # Default Sidecar & agent configuration
├── start_electron.sh        # One-command launcher for macOS / Linux
└── start_electron_windows.bat  # One-command launcher for Windows
```

## Development & Testing

```bash
# Typecheck, test, and build the Electron app
cd electron-app
npm run typecheck
npm test
npm run build

# Run Python backend unit & regression tests
pytest

# Generate offline self-contained HTML diagnostic replay report for runs/
python -m skydive_agent.diagnostics report runs/<run_id> -o report.html
```

See [`docs/run-diagnostics.zh-CN.md`](docs/run-diagnostics.zh-CN.md) for the offline replay & evaluation guide.

## Acknowledgments & License

- **Upstream Origin**: Forked from [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) (Apache-2.0; see also the upstream technical report [arXiv:2612.35593](https://arxiv.org/abs/2612.35593)) and evolved into **SkyDuplex** with a redesigned cross-platform Electron desktop shell, pluggable full-duplex voice frontend, Windows system-level AEC, AX/UIA hybrid perception, and standalone packaging.
- **Open-Source Ecosystem**: Powered by **Electron**, **Ant Design**, **Silero VAD**, **Sherpa-ONNX / SenseVoice**, and **MiniCPM-o / llama.cpp**.
- **License**: Released under the [Apache License 2.0](LICENSE). All original license and third-party attribution files are preserved.
