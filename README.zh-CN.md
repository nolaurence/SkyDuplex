<div align="center">
  <img src="assets/logo.png" width="112" height="112" alt="SkyDuplex Logo" />
  <h1>SkyDuplex</h1>
  <p><strong>全双工实时语音 + 视觉桌面智能体（Computer-Use Agent）</strong></p>
  <p>自然开口、随时打断纠偏，所见即所得地实时操控你的电脑。</p>

  <p>
    <img src="https://img.shields.io/badge/平台-Windows%20%7C%20macOS-0ea5e9?style=flat-square" alt="支持平台：Windows | macOS" />
    <img src="https://img.shields.io/badge/桌面端-Electron%2033%20%2B%20React%2018-4f46e5?style=flat-square&logo=electron&logoColor=white" alt="Electron + React" />
    <img src="https://img.shields.io/badge/执行引擎-Python%203.11%2B%20Sidecar-3b82f6?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/开源协议-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
  </p>

  <p>
    <a href="README.md">English</a> &nbsp;|&nbsp; <strong>简体中文</strong>
  </p>
</div>

---

## 项目简介

**SkyDuplex** 是一款跨平台全双工桌面 Computer-Use Agent，采用 **Electron + React** 现代桌面外壳与高性能 **Python Sidecar** 执行引擎分离架构。

通过将**实时多模态语音交互前台**与**多步桌面视觉规划与操控后台**解耦，你可以在 Agent 操作鼠标、键盘执行复杂任务的过程中持续与它自由对话、实时纠偏或一键打断，彻底告别传统桌面 Agent「说一句、卡半天」的回合制体验。

## 核心特性

- **可插拔全双工实时语音前台（永不阻塞语音流）**
  - 原生内置 7 种语音接入方案：**ModelBest MiniCPM-o 5.5**、**阿里云百炼 Qwen-Omni-Realtime**、**智谱 GLM-Realtime**、**OpenAI Realtime**、**Google Gemini Live**、**零 PyTorch 本地全双工 GGUF 引擎（`llama-omni-server` + MiniCPM-o 4.5）**，以及**离线本地流式 ASR 回退（Silero VAD + SenseVoice-Small）**。
  - 支持自然**打断（Barge-in）**与非阻塞异步工具调度（`run_cua` / `steer_cua` / `stop_cua` / `confirm_cua`），开口即可中断播报、调整目标或终止任务。
- **快慢双脑执行 Sidecar（快执行 + 深度反思）**
  - 后台执行大脑同时支持 **Antigravity ACP** 独立 OAuth 登录与任意 **OpenAI 兼容视觉大模型 API**（DeepSeek、Qwen-VL、OpenAI、本地 vLLM / SGLang 等）。
  - 集成 **Turbo 反思加速**、原生像素坐标空间（默认 `coord_space = "pixel"`，可选 `0..1000` 归一化模式）、点击落点标记反馈与跨软件长程 **Computer Memory** 历史回溯。
- **视觉 + 无障碍树混合感知**
  - 结合实时截屏视觉理解与轻量级跨平台 **macOS AX Tree / Windows UIA** 控件树感知（`ui_tree_enabled`，Windows 端支持批量 `IUIAutomationCacheRequest` 与任务栏抓取），通过快照级 **`@eN` 控件引用**（如 `click @e1`）与防漂移 `STALE_REF` 保护显著提升点击定位精度与速度，不可用时自动无感回退至纯视觉模式。
- **沉浸式跨平台桌面交互界面**
  - **悬浮毛玻璃控制条**：无边框透明置顶胶囊条，自带截屏自排除（`setContentProtection`），避免视觉模型误读自身 UI。
  - **全屏虚拟 AI 光标与实时字幕**：点击穿透覆盖层，以靛青光标、点击涟漪和底部字幕直观呈现每一步操作意图。
  - **统一设置中心（Ant Design）**：清晰划分「实时语音前台 / 执行大脑 (VLM) / 本地模型 (GGUF) / 系统权限 / 常规与快捷键」五大面板，内置国内下载镜像自动加速与显存加载进度条。
- **安全审批与权限防护**
  - 检测到删除、付款、发送等高危动作时自动弹出置顶安全确认窗。
  - 支持全局急停热键（`Ctrl+Shift+Esc` / `Cmd+Shift+Esc`）、**仅演练模式（Dry-Run）**、macOS 屏幕录制/辅助功能/麦克风权限实时校验与一键授权，以及本地回环（`127.0.0.1`）来源校验防护。

## 系统架构

```text
┌────────────────────────────────────────────────────────────────────┐
│                    Electron 桌面端外壳                              │
│  ┌──────────────┐  ┌──────────────────┐  ┌──────────────────────┐  │
│  │  悬浮控制条   │  │  虚拟光标与字幕层  │  │      设置中心         │  │
│  └──────┬───────┘  └────────▲─────────┘  └──────────┬───────────┘  │
│         │ 麦克风 / 扬声器     │ 光标定位与字幕         │ 配置 / TCC 权限│
│         ▼                   │                       ▼              │
│  ┌──────────────────────────┴───────────────────────────────────┐  │
│  │          实时语音前台管理器（全双工 WebSocket）                 │  │
│  │  MiniCPM-o 5.5 · Qwen/GLM/OpenAI/Gemini · 本地 GGUF · 本地 ASR │  │
│  └──────────────────────────┬───────────────────────────────────┘  │
└─────────────────────────────┼──────────────────────────────────────┘
                              │ 异步工具调用 (run / steer / stop)
                              │ 与实时状态 / 画面流推送 (WS / HTTP)
                              ▼
┌────────────────────────────────────────────────────────────────────┐
│                Python Sidecar 执行引擎 (127.0.0.1:8790)            │
│  ┌──────────────────────┐        ┌──────────────────────────────┐  │
│  │    快慢双脑 Agent     │◄──────►│  VLM 执行大脑 / Antigravity  │  │
│  │ 快路径 · Turbo 反思   │        │  OpenAI 兼容 API · 长程记忆   │  │
│  │ 高危操作安全审批闸门  │        └──────────────────────────────┘  │
│  └──────────┬───────────┘                                          │
│             ▼                                                      │
│  ┌──────────────────────────────────────────────────────────────┐  │
│  │      跨平台执行器 + 混合感知（屏幕截图 + AX Tree / UIA）       │  │
│  │        Windows（Per-Monitor v2 高 DPI）· macOS · Linux        │  │
│  └──────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────┘
```

## 支持的模型与服务

### 1. 实时语音前台预设

| 预设标识 | 服务提供商 | 默认模型 | 画面流 + Tool Calling |
| :--- | :--- | :--- | :---: |
| `minicpm_o_5_5` | **ModelBest MiniCPM-o 5.5**（云端原生全双工 · 推荐） | `MiniCPM-o-5.5` | 支持 |
| `qwen_omni_realtime` | 阿里云百炼 Qwen-Omni-Realtime | `qwen-omni-turbo-realtime` | 支持 |
| `glm_realtime` | 智谱 GLM-Realtime | `glm-realtime` | 支持 |
| `openai_realtime` | OpenAI Realtime API | `gpt-4o-realtime-preview` | 支持 |
| `gemini_live_1` | Google Gemini Live（`BidiGenerateContent`） | `gemini-live-2.5-flash-preview` | 支持 |
| `local_omni` | 本地零 PyTorch `llama-omni-server` | `minicpm-o-4.5`（GGUF） | 支持 |
| `local_asr_fallback` | 离线本地 Silero VAD + SenseVoice-Small | `SenseVoiceSmall` | 纯语音指令 |

### 2. 后台执行大脑（VLM）

- **Antigravity ACP（`agy_acp`）**：在设置中心一键独立登录授权，免手动配置接口。
- **OpenAI 兼容视觉接口（`openai_compat`）**：填写 `Base URL`、`Model` 与 `API Key`，兼容 DeepSeek、Qwen-VL、OpenAI 及各类本地 vLLM / SGLang 视觉推理服务。

## 快速开始

### 环境要求

- **Node.js** 18+ 与 **npm**
- **Python** 3.11+（推荐安装 [`uv`](https://docs.astral.sh/uv/)，用于自动创建虚拟环境与打包独立运行时）

### Windows 一键启动

双击运行或在终端执行：

```bat
start_electron_windows.bat
```

如果 `electron-app/dist` 已构建完成，可追加 `--no-build` 跳过重复编译直接启动。

### macOS / Linux 一键启动

```bash
./start_electron.sh
```

脚本会自动初始化 `.venv`、安装 Python 与 Node 依赖、编译 Electron 外壳并同步拉起前端与 Python Sidecar。

### 首次配置步骤

1. 点击悬浮条右侧齿轮图标（或系统托盘菜单 → **打开设置中心**）。
2. 在 **实时语音前台** 中选择预设（推荐 `MiniCPM-o 5.5` 或本地 GGUF 模型）并填入接口地址与 API Key。
3. 在 **执行大脑 (VLM)** 中登录 **Antigravity ACP** 账号，或配置 OpenAI 兼容视觉模型。
4. *（仅 macOS）* 进入 **系统权限** 标签页，实时检查并一键授予 **屏幕录制**、**辅助功能** 与 **麦克风** 权限。

## 打包独立安装包

项目内置独立 Python 运行时打包脚本（`electron-app/scripts/prepare-python.mjs`，基于 `uv`），打包出的桌面安装程序自带完整后端环境，终端用户无需预装 Python。

### Windows 安装包（`x64` NSIS）

```bash
cd electron-app
npm install
npm run dist:nsis
```

产物路径：`release/SkyDuplex-Setup-<version>-x64.exe`

### macOS 安装镜像（`arm64` DMG）

```bash
cd electron-app
npm install
npm run dist:mac
```

产物路径：`release/SkyDuplex-<version>-arm64.dmg`

## 默认快捷键与配置

| 快捷键 | 功能说明 |
| :--- | :--- |
| `Ctrl + Shift + Space` / `Cmd + Shift + Space` | 唤醒 / 暂停实时语音监听 |
| `Ctrl + Shift + Esc` / `Cmd + Shift + Esc` | 全局立即急停当前任务（Emergency Abort） |

后端核心运行参数（128K 上下文窗口、`runs/` 历史目录自动轮转清理 `runs_max_count = 30` / `runs_max_age_days = 14`、Silero VAD / SenseVoice ASR、`coord_space = "pixel"`、`reflect_mode = "turbo"`、`ui_tree_enabled`、主动视觉监听与回环安全校验）均集中在 [`config.toml`](config.toml)，并可在设置界面实时调整。

## 目录结构

```text
SkyDuplex/
├── electron-app/            # 主力跨平台 Electron + React + Ant Design 桌面端
│   ├── build/               # 桌面应用图标（icon.ico、icon.icns）
│   ├── scripts/             # 独立 Python 运行时打包与 macOS 签名脚本
│   └── src/
│       ├── main/            # 系统托盘、窗口管理、全局热键、Sidecar 进程管理
│       ├── renderer/        # 悬浮控制条、虚拟光标层、设置中心、高危确认窗、实时音频引擎
│       └── shared/          # 前后端共享 TypeScript 协议与配置定义
├── src/skydive_agent/       # Python Sidecar 执行与感知核心后端
│   ├── actions/             # Windows / macOS / Linux / Android 执行器、AX/UIA 感知与 Bash 工具
│   ├── agent/               # 快慢双脑调度、系统提示词、Turbo 反思器
│   ├── api/                 # Starlette HTTP/WS 服务与回环安全防护
│   ├── audio/               # Silero VAD、SenseVoice 本地流式 ASR、Windows AEC
│   ├── context/             # KV 缓存友好上下文与跨软件 Computer Memory
│   ├── diagnostics/         # runs/ 离线可视化回放、UIA @eN 统计与零依赖 HTML 诊断报告工具
│   ├── llm/                 # OpenAI 兼容 VLM 客户端、Antigravity ACP、Realtime 桥接
│   ├── models/              # 零 PyTorch 本地 GGUF 模型管理与 llama-omni-server 启动器
│   └── sidecar/             # Sidecar 引擎主循环、快路径与高危动作安全闸门
├── app/                     # macOS 原生 SwiftUI 客户端
├── windows/                 # 轻量版 Windows 客户端与 Go 启动器
├── android/                 # Android 手机端预览客户端
├── plugin/                  # MCP Server 与 Skill 插件集成
├── skydive-arena/           # 离线交互式实时评测基准套件
├── tests/                   # Pytest 自动化单元与回归测试
├── config.toml              # 默认 Sidecar 与 Agent 配置文件
├── start_electron.sh        # macOS / Linux 一键启动脚本
└── start_electron_windows.bat  # Windows 一键启动脚本
```

## 开发与测试

```bash
# Electron 类型检查、单元测试与构建
cd electron-app
npm run typecheck
npm test
npm run build

# 运行 Python 后端测试套件
pytest

# 生成 runs/ 离线可视化诊断与评测回放报告（零外部依赖单文件 HTML）
python -m skydive_agent.diagnostics report runs/<run_id> -o report.html
```

详细离线诊断与评测用法请参阅 [`docs/run-diagnostics.zh-CN.md`](docs/run-diagnostics.zh-CN.md)。

## 致谢与开源协议

- **上游来源**：本项目 Fork 自 [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive)（Apache-2.0，上游技术报告：[arXiv:2612.35593](https://arxiv.org/abs/2612.35593)），在其基础上演进并重塑为 **SkyDuplex**（新增跨平台 Electron 桌面外壳、可插拔多源全双工语音前台、Windows 系统级 AEC、AX/UIA 混合感知与独立安装包等）。
- **开源生态**：感谢 **Electron**、**Ant Design**、**Silero VAD**、**Sherpa-ONNX / SenseVoice**、**MiniCPM-o / llama.cpp** 等开源项目。
- **开源协议**：本项目基于 [Apache License 2.0](LICENSE) 协议开源，完整保留原有许可证及第三方组件归属声明。
