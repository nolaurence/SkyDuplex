# 更新日志 (Changelog)

本文档记录 **SkyDuplex** 的重要功能演进、架构重构与问题修复。版本号遵循语义化版本规范（[SemVer](https://semver.org/lang/zh-CN/)）。

## [Unreleased]

### 新增 (Added)
- **P0/P1/P2 全栈架构闭环与工程能力升级**：
  - **GitHub Actions Electron CI**：在 `.github/workflows/ci.yml` 新增 `electron-app` 工作流，自动校验 `tsc --noEmit`、`vitest run` 与主/渲染进程生产构建。
  - **持久化 MCP 连接池与双端自动调用**：升级 `tool_bridge.py` 支持常驻 stdio 会话池（自动复用子进程与断线重连）与 Streamable HTTP/SSE MCP 传输；将 `mcp_list` / `mcp_call` 接入 System 2 慢反思工具循环（`reflect_runner.py`），并将 `kind="mcp"` 接入语音前台 `delegate_task` 与 `SidecarEngine`。
  - **实时诊断面板 ↔ `runs/` 离线可视化回放联动**：`skydive_agent.diagnostics` 新增 `ops_group` 批处理与 `screenshot=auto/off` 省截屏统计；后端新增 `/v1/diagnostics/runs`、`/v1/diagnostics/replay` 与 `/v1/diagnostics/report/{run_id}`，Electron「诊断与扩展」面板支持一键生成并打开最新 HTML 回放报告。
  - **SQLite 记忆与 System 2 双向打通**：`sqlite_memory.py` 新增规则式用户画像自动抽取（常用浏览器/编辑器/工作目录/回复偏好）与 `build_planner_memory_context`，并联动注入 System 2 启动摘要与 `recall_history` 记忆检索。
  - **CUA A/B 回归基准引擎**：新增 `skydive_agent.diagnostics.benchmark` 与 `python -m skydive_agent.diagnostics benchmark` CLI（支持 `baseline` vs `optimized` 矩阵对比、自包含 HTML 报告与真实 `runs/` 目录 `--compare` 差异分析）。
  - **移植上游 `MiG-NJU/MiniSkydive` 高价值修复**：反思救援请求保持 user/assistant 交替、官方 DeepSeek thinking 开关与 Kimi 固定 temperature 兼容、7×24 归档截屏上限裁剪（`FrameRetentionPolicy`）、跨午夜纯时钟 `recall_history` 窗口解析、Win32 1970 时间戳保护、麦克风队列 `QueueFull` 防护、WebSocket ASR 空终句撤回及韩文/假名短语过滤修复。
- **`runs/` 离线可视化诊断与评测回放工具（`skydive_agent.diagnostics`）**：
  - 新增 `src/skydive_agent/diagnostics/` 完整诊断引擎与 CLI（支持 `python -m skydive_agent.diagnostics`、`skydive-diag` 与 `skydive-agent diag`），自动容错解析 `events.jsonl` 并支持 `history.txt` 回退与 `low_think_summary` 回补。
  - 生成**零外部依赖的自包含中文 HTML 诊断报告**，支持暗色/亮色主题、交互式时间轴回放（播放/倍速/快捷键/筛选）、每步操作前后截图对比、SVG 点击落点准星与拖拽箭头标注、UIA `@eN` 命中率与 `STALE_REF` 统计、反思耗时分布直方图与缓存命中率、8 类失败归因一键定位，以及全目录 `--all` 批量对比 `index.html`。
  - 新增完整中文使用指南 [`docs/run-diagnostics.zh-CN.md`](docs/run-diagnostics.zh-CN.md) 与单元测试 [`tests/test_run_diagnostics.py`](tests/test_run_diagnostics.py)。
- **全栈自动化测试大幅扩充**：
  - Electron Vitest 测试由 4 文件 31 用例扩充至 **8 文件 67 用例**：覆盖全部 7 种实时语音协议 Adapter、`aecMic.ts`（WASAPI AEC 回退/音频调度/打断清空）、`FloatingBar` 核心交互逻辑及主进程 IPC/窗口/托盘/热键/提权边界。
  - Python `pytest` 新增 5 组专题测试文件（新增 **87 个测试用例**），深度覆盖多屏高 DPI 坐标映射、UIPI 权限拦截降级、锁屏/切屏恢复、`windows_aec.py` 真实回声消除与重采样边界、模块化 session/runtime 契约与 `runs/` 离线诊断回放。

### 重构 (Changed)
- **Electron 实时语音引擎协议解耦**：将 `electron-app/src/renderer/realtime/manager.ts`（1,142 行 → 292 行）拆分为 7 种协议高内聚独立 Adapter（MiniCPM-o 5.5 / Qwen-Omni / GLM / OpenAI / Gemini Live / Local Omni / Local ASR）与公共契约/预设/工具调度模块，并抽离 `floatingBarLogic.ts`、`relaunchAdmin.ts` 与 `ipcHandlers.ts`。
- **Python 后端三大核心巨型模块高内聚拆解（100% 向后兼容）**：
  - `src/skydive_agent/actions/windows_executor.py`（1,677 行 → 509 行）拆分为 `windows_win32.py`、`windows_uipi.py`、`windows_screen.py`、`windows_input.py`、`windows_apps.py` 五大模块并保留门面重导出与 monkeypatch 穿透。
  - `src/skydive_agent/api/skydive_session.py`（1,652 行 → 686 行）拆分为 `overlay_ink.py`、`command_translator.py`、`wire_executor.py`、`session_audio.py`、`session_screen.py`、`session_events.py` 六大模块。
  - `src/skydive_agent/agent/runtime.py`（1,914 行 → 729 行）拆分为 `frame_capture.py`、`turn_context.py`、`fast_executor.py`、`reflect_runner.py`、`voice_watch.py` 五大模块。

### 修复 (Fixed)
- 修复 `src/skydive_agent/audio/windows_aec.py` 在设备重连初始化临时失败后可能以空 `dmo` 调用 COM `ProcessOutput` 的潜在崩溃隐患，并加固 `resample_pcm16_mono` 对非法采样率与奇数字节残缺帧的防御校验。
- 加固 `windows_executor` 在 `drag` / `hotkey` 执行异常时的修饰键与按键释放隔离以及 GDI 截屏句柄零泄漏保护。

---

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
