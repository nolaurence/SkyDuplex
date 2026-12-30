# SkyDuplex `runs/` 离线可视化诊断与评测回放工具使用指南

`skydive_agent.diagnostics` 是面向 SkyDuplex 生产会话归档目录（`runs/<run_id>/`）的离线诊断与评测回放工具，可将 `events.jsonl`、`history.txt` 与 `frames/*.jpg` 转换为**零外部依赖、双击即可离线打开的单文件中文 HTML 诊断报告**，并支持多会话批量横向对比与结构化 JSON 指标导出。

---

## 核心能力一览

1. **双格式容错解析与时间轴重建**
   - 优先解析结构化 `events.jsonl`，并自动从同目录 `history.txt` 补齐慢路径低思考推理摘要（`low_think_summary`）；
   - 当 `events.jsonl` 不存在或为空时，自动回退解析 `history.txt`；
   - 自动跳过损坏 JSON 行、兼容缺失截屏文件与空会话目录，绝不中断生成。
2. **完整评测诊断指标**
   - **基础概览**：会话起止时间、总时长、用户回合数、总步数、动作成功率、截屏帧数、Fast Action TTFT（均值/P50/P95/最大）与动词频次分布；
   - **UIA `@eN` 命中率与 `STALE_REF` 统计**：统计所有指针/交互类动作中 `@eN` 采用率、纯坐标动作数、`@eN` 执行成功命中率，以及每次 `STALE_REF` 的步骤定位与原始错误详情；
   - **慢路径反思耗时分布与 Token 效率**：反思总次数、总耗时、均值/P50/P95/最小/最大、五档耗时直方图（`<1s`、`1-2s`、`2-4s`、`4-8s`、`>=8s`）、`reasoning_tokens` 总量/均值、Prompt 缓存命中率（`cached_tokens / prompt_tokens`）；
   - **失败归因自动汇总**：自动归类 `STALE_REF 引用失效`、`Windows UIPI 权限拦截`、`安全策略拦截`、`Bash/PowerShell 命令失败`、`动作执行器异常`、`任务中断/取消`、`循环/停滞告警`、`其他错误`，每条错误均支持在网页端一键跳转至时间轴对应步骤。
3. **坐标空间自适应识别**
   - 支持 `--coord-space auto|pixel|1000`，默认 `auto` 自动综合事件字段、截屏尺寸越界边界、`display_x/display_y` 纵横比及日志线索，在原生截图像素坐标与 `0..1000` 归一化坐标间精准映射点击/拖拽落点。
4. **零外部依赖自包含中文 HTML 报告**
   - **0 外部 CDN、0 外部 JS/CSS/字体请求**，可在完全离线环境下双击直接在浏览器中打开；
   - 默认以 Base64 内嵌截屏并按 `--max-image-width` 适度压缩，同时支持 `--no-embed-images` 相对路径轻量模式；
   - 交互式回放台：播放/暂停、0.5x–4x 倍速、进度滑块、键盘快捷键（`←`/`→` 切步、`Space` 播放/暂停、`B` 切换操作前/操作后截屏）、按回合/类型/失败/关键词筛选、高清 SVG 落点准星与拖拽箭头标注、暗色/亮色主题切换；
   - 批量模式自动生成各会话独立 `.html` 报告与横向对比 `index.html` 总览仪表盘。

---

## 快速开始（CLI 用法）

支持三种完全等效的命令行入口：
- `python -m skydive_agent.diagnostics ...`
- `skydive-diag ...`（安装包后直接可用）
- `skydive-agent diag ...`

### 1. 生成单个会话的离线自包含 HTML 报告

```bash
# 标准子命令写法
python -m skydive_agent.diagnostics report runs/sc_d7840066b8dc48 -o sc_d7840066b8dc48_report.html

# 快捷写法（省略 report 子命令）
python -m skydive_agent.diagnostics runs/sc_d7840066b8dc48 -o sc_d7840066b8dc48_report.html
```

### 2. 同时导出结构化 JSON 评测指标

```bash
python -m skydive_agent.diagnostics report runs/sc_d7840066b8dc48 \
  -o report.html \
  --json metrics.json
```

### 3. 仅在终端打印中文诊断指标（不生成 HTML）

```bash
python -m skydive_agent.diagnostics report runs/sc_d7840066b8dc48 --summary-only
```

### 4. 超大 Run 使用轻量相对路径模式（不内嵌 Base64 图片）

```bash
python -m skydive_agent.diagnostics report runs/sc_c2173c241b3044 \
  -o reports/sc_c2173c241b3044.html \
  --no-embed-images
```

### 5. 批量扫描整个 `runs/` 目录生成总览页 `index.html`

```bash
python -m skydive_agent.diagnostics report runs --all -o diagnostics_out --json diagnostics_out/batch_metrics.json
```

生成后直接双击打开 `diagnostics_out/index.html`，即可横向对比全部会话的步数、成功率、`@eN` 命中率、`STALE_REF` 次数、反思 P95 与失败归因，并点击任意会话进入对应的单会话回放页。

---

## CLI 参数说明

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `target` | 必填 | 单个会话目录（如 `runs/sc_xxx`）、会话内日志文件，或包含多个会话的 `runs/` 根目录 |
| `-o, --output <path>` | 自动命名 | 单会话模式为输出 `.html` 路径（或目录）；批量模式为输出目录 |
| `--json <path>` | 不导出 | 导出结构化诊断指标 JSON 文件路径 |
| `--embed-images` | 开启 | 将截屏编码为 Base64 Data URI 内嵌进单个 HTML 文件，便于离线分享 |
| `--no-embed-images` | 关闭 | 以相对路径引用 `frames/` 图片，生成更快、文件体积极小 |
| `--max-image-width <int>` | `960` | 内嵌模式下的图片最大宽度（像素），`0` 表示保持原始分辨率不缩放 |
| `--coord-space <mode>` | `auto` | 落点坐标空间：`auto`（自动识别）、`pixel`（原生截图像素）、`1000`（0..1000 归一化） |
| `--all` | 自动判断 | 强制以批量模式扫描目录下所有会话并生成独立报告及 `index.html` |
| `--summary-only` | 关闭 | 仅在终端打印中文指标摘要，不写入 HTML 文件 |

---

## Python API 调用示例

```python
from skydive_agent.diagnostics import (
    compute_batch_summary,
    discover_run_dirs,
    load_run,
    write_batch_reports,
    write_run_report,
)

# 1. 加载单个会话并查看指标
loaded = load_run("runs/sc_d7840066b8dc48", coord_space="auto")
print(loaded.summary.to_dict())
write_run_report(loaded, "out/sc_d7840066b8dc48.html", embed_images=True, max_image_width=960)

# 2. 批量扫描与汇总
_, run_dirs = discover_run_dirs("runs")
runs = [load_run(d) for d in run_dirs]
batch = compute_batch_summary("runs", runs)
index_path, report_paths = write_batch_reports(runs, batch, "out/batch")
```

---

## 回放报告交互快捷键

- `←` / `→`：切换上一步 / 下一步
- `Space`：开始 / 暂停时间轴自动回放
- `B`：在**操作前截屏**与**操作后截屏**之间快速切换对比
- 点击反思趋势图柱子、STALE_REF 明细行或失败归因表中的**定位/跳转**按钮，均可自动复位筛选并精准滚动至对应时间轴步骤。

---

## CUA A/B 回归基准与实时诊断面板联动

### 1. 运行内置 CUA A/B 基准矩阵

对比 `baseline`（`screenshot=always`、无 `ops_group`、纯坐标）与 `optimized`（`screenshot=auto`、启用 `ops_group`、`@eN` 控件引用）在 VLM 往返次数、截屏上传节省率与步数上的量化收益：

```bash
python -m skydive_agent.diagnostics benchmark -o benchmark_report.html --json benchmark_metrics.json
```

### 2. 直接对比两次真实 `runs/` 会话

```bash
python -m skydive_agent.diagnostics benchmark --compare runs/run_a runs/run_b
```

### 3. Electron「诊断与扩展」一键回放

在设置页的「诊断与扩展」Tab 中，可直接查看最近 `runs/` 会话列表（含 `ops_group` 批处理组数、`screenshot=auto` 省截屏步数与失败计数），点击「生成并打开最新回放」即可自动调用 `POST /v1/diagnostics/replay` 并在浏览器中打开交互式 HTML 回放报告。
