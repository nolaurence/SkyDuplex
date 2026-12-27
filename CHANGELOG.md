# 更新日志 (Changelog)

本文档记录 **SkyDuplex** 的重要功能演进、架构重构与问题修复。版本号遵循语义化版本规范（[SemVer](https://semver.org/lang/zh-CN/)）。

## [0.0.2] - 2026-12-27

### 新增 (Added)
- **Windows UIPI 一键管理员提权重启**：
  - Electron 主进程新增 `elevation.ts` 与 `settingsStore.ts`，安全转义 Win32/PowerShell 参数并通过 `Start-Process -Verb RunAs` 触发 UAC 提权重启，自动处理单实例锁释放、Sidecar 停止与用户取消后的恢复回退。
  - 新增 `permissions:get-windows-elevation` / `app:relaunch-as-admin` IPC 通道、`isUipiBlockedMessage` 拦截识别器、系统托盘提权菜单、悬浮条（`FloatingBar`）UIPI 提示条与设置页权限状态卡片。
- **UIA / AX `@eN` 控件引用与精确显示坐标执行**：
  - `ui_tree.py` 支持 Windows UIA 批量 `IUIAutomationCacheRequest` 与任务栏控件抓取，生成快照级 `@eN` 控件引用及精确显示坐标映射。
  - `parser.py`、`executor.py`、`windows_executor.py` 与 `runtime.py` 支持解析并执行 `@eN` 指令（`click @e1`、`drag @e1 @e2`、`scroll @e5 ...` 等），对过期/缺失引用实施 fail-closed `STALE_REF` 保护。
- **`runs/` 历史会话目录自动轮转与清理**：
  - `config.py` 与 `config.toml` 新增 `runs_max_count = 30`、`runs_max_age_days = 14`（及环境变量 `SKYDIVE_RUNS_MAX_COUNT`、`SKYDIVE_RUNS_MAX_AGE_DAYS`）。
  - `history_store.py` 新增 `prune_old_runs` 与 `HistoryStore.from_config`，按数量与保留天数自动清理最旧归档目录，严格保护活跃会话、持久化桌面记忆目录及非会话文件夹。
- **Electron 单元测试体系（Vitest）**：
  - 集成 `vitest` 测试框架与 `vitest.config.ts`，首批覆盖协议工具、音频编解码、主进程提权/配置模块、`SidecarClient` 及 `RealtimeVoiceManager` 核心路径。

### 重构 (Changed)
- **SettingsWindow 模块化拆分**：将 `electron-app/src/renderer/views/SettingsWindow.tsx` 按功能域拆分为 `RealtimeTab`、`ExecutionBrainTab`、`LocalModelsTab`、`PermissionsTab`、`GeneralTab`、`SettingToggleRow` 等独立组件，并优化 Vite `manualChunks` 构建分包。
- **Runtime 帧处理与感知逻辑抽离**：从 `src/skydive_agent/agent/runtime.py` 抽离无状态视觉帧工具 `frame_utils.py` 与 UI 感知/引用解析/步骤耗时诊断模块 `perception.py`。
- **全平台品牌统一与版本对齐**：将 Python 后端、Electron 桌面端、Android 端、macOS plist 与插件清单版本号统一至 `0.0.2`，清理残留旧品牌标识（保留旧配置目录自动迁移兼容），同步中英文 `README` 文档与默认 `coord_space = "pixel"` 配置说明。

### 修复 (Fixed)
- 修复 `test_mcp_stdio_subprocess_roundtrip` 在隔离环境下子进程未透传 `src/` 到 `PYTHONPATH` 的问题。
- 修复 `early_partial` 分支未清空上一轮 `_active_ui_refs` 导致的潜在过期引用误用风险。

---

## [0.0.1] - 2026-12-25

### 初始基线
- 完成全双工实时语音前台 + 快慢双脑 CUA 执行 Sidecar 核心架构。
- 支持 ModelBest MiniCPM-o 5.5、阿里云 Qwen-Omni、智谱 GLM-Realtime、OpenAI Realtime、Google Gemini Live、本地 llama-omni-server 与本地流式 ASR 回退。
- 支持 macOS / Windows / Linux 桌面与 Android ADB 控制、Windows 系统级 WASAPI 回声消除（AEC）、DeepSeek/OpenAI 兼容视觉执行大脑与 Antigravity ACP 登录。
- 恢复默认原生像素坐标空间（`coord_space = "pixel"`）与 Windows UIA 定位增强，使用悬浮回答卡片替代 SAPI5 TTS。
