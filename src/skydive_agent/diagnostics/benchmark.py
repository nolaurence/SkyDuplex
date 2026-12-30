"""SkyDuplex 离线 CUA 回归基准与 A/B 对比评测引擎（Benchmark Harness）。

支持两类评测模式：
1. **内置可复现矩阵基准 (`run_cua_benchmark`)**：通过真实 `SkyDiveRuntime` 驱动一组代表性桌面任务，
   横向对比 `baseline`（`screenshot=always` + 禁用 `ops_group` + 纯坐标）与
   `optimized`（`screenshot=auto` + 启用 `ops_group` + UIA `@eN` 引用）在任务成功率、
   VLM 往返步数、截屏上传节省率、`@eN` 命中率与 `ops_group` 批处理收益上的量化差异。
2. **真实 `runs/` 目录 A/B 对比 (`compare_run_dirs`)**：直接对比两次真实运行的离线指标变化。
"""
from __future__ import annotations

import asyncio
import html
import io
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from PIL import Image

from ..agent.runtime import SkyDiveRuntime
from ..config import AppConfig
from ..llm.client import LLMCallResult
from ..types import ActionCommand, ActionResult, ScreenFrame
from .loader import load_run


@dataclass(frozen=True)
class BenchmarkPreset:
    name: str
    screenshot_mode: str = "always"  # "always" | "auto" | "off"
    ops_group_enabled: bool = False
    use_refs: bool = False
    reflect_mode: str = "turbo"


@dataclass(frozen=True)
class BenchmarkScenario:
    id: str
    title: str
    goal: str
    dense_ui: str
    baseline_replies: tuple[str, ...]
    optimized_replies: tuple[str, ...]
    expected_verbs: tuple[str, ...]


@dataclass
class ScenarioOutcome:
    scenario_id: str
    title: str
    status: str
    passed: bool
    steps: int
    vlm_calls: int
    screenshots_sent: int
    screenshots_omitted: int
    actions_executed: int
    ref_actions: int
    ops_groups: int
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PresetBenchmarkSummary:
    preset: str
    screenshot_mode: str
    ops_group_enabled: bool
    use_refs: bool
    total_scenarios: int
    passed_scenarios: int
    pass_rate: float
    total_steps: int
    total_vlm_calls: int
    total_screenshots_sent: int
    total_screenshots_omitted: int
    screenshot_savings_rate: float
    total_actions: int
    total_ref_actions: int
    total_ops_groups: int
    avg_elapsed_ms: float
    scenarios: list[ScenarioOutcome] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BenchmarkComparisonReport:
    presets: list[PresetBenchmarkSummary]
    deltas: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_BENCHMARK_PRESETS: tuple[BenchmarkPreset, ...] = (
    BenchmarkPreset(
        name="baseline",
        screenshot_mode="always",
        ops_group_enabled=False,
        use_refs=False,
        reflect_mode="turbo",
    ),
    BenchmarkPreset(
        name="optimized",
        screenshot_mode="auto",
        ops_group_enabled=True,
        use_refs=True,
        reflect_mode="turbo",
    ),
)

_DENSE_FORM_UI = "\n".join(
    [
        "Active UI elements (app=Browser, coords=pixel 640x360, count=7; prefer `@eN`):",
        '- @e1 textfield "姓名" @(200,100) [focused]',
        '- @e2 textfield "邮箱" @(200,150)',
        '- @e3 checkbox "同意协议" @(140,210)',
        '- @e4 button "提交表单" @(320,270)',
        '- @e5 button "重置" @(420,270)',
        '- @e6 link "帮助文档" @(540,40)',
        '- @e7 tab "基础信息" @(90,40)',
    ]
)

_DENSE_SETTINGS_UI = "\n".join(
    [
        "Active UI elements (app=Settings, coords=pixel 640x360, count=6; prefer `@eN`):",
        '- @e1 textfield "搜索设置" @(220,50) [focused]',
        '- @e2 button "深色模式" @(300,120)',
        '- @e3 button "自动更新" @(300,170)',
        '- @e4 button "保存设置" @(480,310)',
        '- @e5 button "取消" @(560,310)',
        '- @e6 link "关于" @(80,310)',
    ]
)

DEFAULT_BENCHMARK_SCENARIOS: tuple[BenchmarkScenario, ...] = (
    BenchmarkScenario(
        id="form_fill_submit",
        title="多字段表单填写并提交",
        goal="在表单中输入姓名张三、勾选协议并点击提交",
        dense_ui=_DENSE_FORM_UI,
        baseline_replies=(
            "click 200 100",
            'type "张三"',
            "click 140 210",
            "click 320 270",
            'done "表单已提交"',
        ),
        optimized_replies=(
            'ops_group click @e1 ; type "张三" ; click @e3 ; click @e4',
            'done "表单已提交"',
        ),
        expected_verbs=("click", "type", "click", "click"),
    ),
    BenchmarkScenario(
        id="settings_toggle_save",
        title="搜索并切换设置项后保存",
        goal="开启深色模式和自动更新并保存设置",
        dense_ui=_DENSE_SETTINGS_UI,
        baseline_replies=(
            "click 300 120",
            "click 300 170",
            "click 480 310",
            'done "设置已保存"',
        ),
        optimized_replies=(
            "ops_group click @e2 ; click @e3 ; click @e4",
            'done "设置已保存"',
        ),
        expected_verbs=("click", "click", "click"),
    ),
    BenchmarkScenario(
        id="search_and_enter",
        title="聚焦搜索框输入关键词并回车",
        goal="在搜索框输入 SkyDuplex 并回车搜索",
        dense_ui=_DENSE_SETTINGS_UI,
        baseline_replies=(
            "click 220 50",
            'type "SkyDuplex"',
            "press enter",
            'done "已搜索"',
        ),
        optimized_replies=(
            'ops_group click @e1 ; type "SkyDuplex" ; press enter',
            'done "已搜索"',
        ),
        expected_verbs=("click", "type", "press"),
    ),
    BenchmarkScenario(
        id="direct_screen_qa",
        title="纯屏幕问答（无需点击）",
        goal="告诉我当前页面是什么",
        dense_ui=_DENSE_SETTINGS_UI,
        baseline_replies=('say "当前在设置页面"\ndone "已回答"',),
        optimized_replies=('say "当前在设置页面"\ndone "已回答"',),
        expected_verbs=("say",),
    ),
)


def _make_synthetic_frame(seq: int) -> ScreenFrame:
    im = Image.new("RGB", (640, 360), (24, 32, (48 + seq * 17) % 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=55)
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=640, height=360, seq=seq)


class _BenchmarkScriptedLLM:
    def __init__(self, replies: tuple[str, ...]) -> None:
        self._replies = list(replies)
        self.fast_calls: list[list[dict[str, Any]]] = []
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 8.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_calls.append(messages)
        reply = self._replies.pop(0) if self._replies else 'done "ok"'
        yield reply + "\n"

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(
            content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}',
            elapsed_ms=5.0,
        )

    async def aclose(self) -> None:
        pass


class _BenchmarkExecutor:
    def __init__(self) -> None:
        self.executed: list[ActionCommand] = []

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.executed.append(cmd)
        return ActionResult(command=cmd, ok=True, elapsed_ms=1.2)


def _count_attached_images_in_last_user(messages: list[dict[str, Any]]) -> int:
    if not messages:
        return 0
    content = messages[-1].get("content")
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")


async def _run_single_scenario(
    preset: BenchmarkPreset,
    scenario: BenchmarkScenario,
    runs_root: Path,
) -> ScenarioOutcome:
    cfg = AppConfig()
    cfg.context.runs_dir = str(runs_root)
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = False
    cfg.agent.reflect_mode = preset.reflect_mode
    cfg.agent.screenshot_mode = preset.screenshot_mode
    cfg.agent.ops_group_enabled = preset.ops_group_enabled
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.annotate_pointer_marker = False
    cfg.agent.annotate_coord_ruler = False

    replies = scenario.optimized_replies if preset.ops_group_enabled else scenario.baseline_replies
    llm = _BenchmarkScriptedLLM(replies)
    executor = _BenchmarkExecutor()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm,  # type: ignore[arg-type]
        executor=executor,  # type: ignore[arg-type]
        frame_provider=_make_synthetic_frame,
        ui_tree_provider=lambda _fr: scenario.dense_ui,
    )
    t0 = time.perf_counter()
    try:
        res = await rt.submit_text(scenario.goal, wait=True)
    finally:
        await rt.aclose()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    executed_verbs = [c.verb for c in executor.executed if c.verb != "done"]
    passed = res.get("status") == "completed" and tuple(executed_verbs[: len(scenario.expected_verbs)]) == scenario.expected_verbs
    shots_sent = sum(_count_attached_images_in_last_user(msgs) for msgs in llm.fast_calls)
    shots_omitted = max(0, len(llm.fast_calls) - shots_sent)
    ref_actions = sum(1 for c in executor.executed if "ref" in c.args or "ref2" in c.args)
    loaded = load_run(rt.history.session_dir)
    ops_groups = loaded.summary.ops_group_count if loaded.summary else 0

    return ScenarioOutcome(
        scenario_id=scenario.id,
        title=scenario.title,
        status=str(res.get("status") or "unknown"),
        passed=passed,
        steps=int(res.get("total_steps") or 0),
        vlm_calls=len(llm.fast_calls),
        screenshots_sent=shots_sent,
        screenshots_omitted=shots_omitted,
        actions_executed=len(executed_verbs),
        ref_actions=ref_actions,
        ops_groups=ops_groups,
        elapsed_ms=round(elapsed_ms, 2),
    )


async def run_cua_benchmark_async(
    *,
    presets: tuple[BenchmarkPreset, ...] = DEFAULT_BENCHMARK_PRESETS,
    scenarios: tuple[BenchmarkScenario, ...] = DEFAULT_BENCHMARK_SCENARIOS,
) -> BenchmarkComparisonReport:
    """Run all presets across all scenarios in isolated temporary run dirs and compute A/B deltas."""
    summaries: list[PresetBenchmarkSummary] = []
    with tempfile.TemporaryDirectory(prefix="skyduplex_bench_") as tmp_dir:
        base = Path(tmp_dir)
        for preset in presets:
            outcomes: list[ScenarioOutcome] = []
            for sc in scenarios:
                outcomes.append(await _run_single_scenario(preset, sc, base / preset.name))
            total_sc = len(outcomes)
            passed_sc = sum(1 for o in outcomes if o.passed)
            shots_sent = sum(o.screenshots_sent for o in outcomes)
            shots_omitted = sum(o.screenshots_omitted for o in outcomes)
            total_shot_slots = shots_sent + shots_omitted
            summaries.append(
                PresetBenchmarkSummary(
                    preset=preset.name,
                    screenshot_mode=preset.screenshot_mode,
                    ops_group_enabled=preset.ops_group_enabled,
                    use_refs=preset.use_refs,
                    total_scenarios=total_sc,
                    passed_scenarios=passed_sc,
                    pass_rate=round(passed_sc / total_sc, 4) if total_sc else 0.0,
                    total_steps=sum(o.steps for o in outcomes),
                    total_vlm_calls=sum(o.vlm_calls for o in outcomes),
                    total_screenshots_sent=shots_sent,
                    total_screenshots_omitted=shots_omitted,
                    screenshot_savings_rate=round(shots_omitted / total_shot_slots, 4) if total_shot_slots else 0.0,
                    total_actions=sum(o.actions_executed for o in outcomes),
                    total_ref_actions=sum(o.ref_actions for o in outcomes),
                    total_ops_groups=sum(o.ops_groups for o in outcomes),
                    avg_elapsed_ms=round(sum(o.elapsed_ms for o in outcomes) / total_sc, 2) if total_sc else 0.0,
                    scenarios=outcomes,
                )
            )

    deltas: dict[str, Any] = {}
    if len(summaries) >= 2:
        a, b = summaries[0], summaries[1]
        vlm_red = (a.total_vlm_calls - b.total_vlm_calls) / a.total_vlm_calls if a.total_vlm_calls else 0.0
        shot_red = (
            (a.total_screenshots_sent - b.total_screenshots_sent) / a.total_screenshots_sent
            if a.total_screenshots_sent
            else 0.0
        )
        deltas = {
            "basePreset": a.preset,
            "targetPreset": b.preset,
            "passRateDelta": round(b.pass_rate - a.pass_rate, 4),
            "vlmCallReductionRate": round(vlm_red, 4),
            "screenshotReductionRate": round(shot_red, 4),
            "stepsSaved": a.total_steps - b.total_steps,
            "refActionsAdded": b.total_ref_actions - a.total_ref_actions,
        }
    return BenchmarkComparisonReport(presets=summaries, deltas=deltas)


def run_cua_benchmark(
    *,
    presets: tuple[BenchmarkPreset, ...] = DEFAULT_BENCHMARK_PRESETS,
    scenarios: tuple[BenchmarkScenario, ...] = DEFAULT_BENCHMARK_SCENARIOS,
) -> BenchmarkComparisonReport:
    return asyncio.run(run_cua_benchmark_async(presets=presets, scenarios=scenarios))


def compare_run_dirs(run_dir_a: str | Path, run_dir_b: str | Path) -> dict[str, Any]:
    """Compare two real `runs/<id>/` directories and return structured A/B metric deltas."""
    ra = load_run(run_dir_a)
    rb = load_run(run_dir_b)
    sa = ra.summary
    sb = rb.summary
    assert sa is not None and sb is not None
    return {
        "runA": sa.session_id,
        "runB": sb.session_id,
        "steps": {"a": sa.step_count, "b": sb.step_count, "delta": sb.step_count - sa.step_count},
        "actions": {"a": sa.action_total, "b": sb.action_total, "delta": sb.action_total - sa.action_total},
        "actionSuccessRate": {"a": sa.action_success_rate, "b": sb.action_success_rate},
        "screenshots": {"a": sa.screenshot_count, "b": sb.screenshot_count, "delta": sb.screenshot_count - sa.screenshot_count},
        "screenshotOmittedSteps": {
            "a": sa.screenshot_omitted_steps,
            "b": sb.screenshot_omitted_steps,
            "delta": sb.screenshot_omitted_steps - sa.screenshot_omitted_steps,
        },
        "opsGroupCount": {"a": sa.ops_group_count, "b": sb.ops_group_count, "delta": sb.ops_group_count - sa.ops_group_count},
        "refHitRate": {"a": sa.uia_refs.ref_hit_rate, "b": sb.uia_refs.ref_hit_rate},
        "failures": {"a": sa.failures.total_failures, "b": sb.failures.total_failures, "delta": sb.failures.total_failures - sa.failures.total_failures},
    }


def format_benchmark_report_text(report: BenchmarkComparisonReport) -> str:
    lines = ["=== SkyDuplex CUA A/B 回归基准评测报告 ==="]
    header = f"{'配置 Preset':14s} {'通过率':>8s} {'VLM调用':>8s} {'截屏上传':>8s} {'省截屏':>8s} {'@eN引用':>8s} {'ops_group':>10s}"
    lines.append(header)
    lines.append("-" * len(header))
    for p in report.presets:
        lines.append(
            f"{p.preset:14s} {p.pass_rate * 100:7.1f}% {p.total_vlm_calls:8d} "
            f"{p.total_screenshots_sent:8d} {p.total_screenshots_omitted:8d} "
            f"{p.total_ref_actions:8d} {p.total_ops_groups:10d}"
        )
    if report.deltas:
        d = report.deltas
        lines.append("")
        lines.append(
            f"A/B 收益 ({d['basePreset']} -> {d['targetPreset']}): "
            f"VLM 往返减少 {d['vlmCallReductionRate'] * 100:.1f}% | "
            f"截屏上传减少 {d['screenshotReductionRate'] * 100:.1f}% | "
            f"节省步数 {d['stepsSaved']} 步 | 新增 @eN 引用 {d['refActionsAdded']} 次"
        )
    return "\n".join(lines)


def write_benchmark_html(report: BenchmarkComparisonReport, output_path: str | Path) -> Path:
    """Write a self-contained HTML comparison report for a CUA benchmark run."""
    out = Path(output_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in report.presets:
        rows.append(
            "<tr>"
            f"<td><strong>{html.escape(p.preset)}</strong></td>"
            f"<td>{html.escape(p.screenshot_mode)}</td>"
            f"<td>{'是' if p.ops_group_enabled else '否'}</td>"
            f"<td>{p.passed_scenarios}/{p.total_scenarios} ({p.pass_rate * 100:.1f}%)</td>"
            f"<td>{p.total_vlm_calls}</td>"
            f"<td>{p.total_screenshots_sent}</td>"
            f"<td>{p.total_screenshots_omitted}</td>"
            f"<td>{p.total_ref_actions}</td>"
            f"<td>{p.total_ops_groups}</td>"
            "</tr>"
        )
    d = report.deltas
    delta_banner = (
        f"<div class='banner'>A/B 收益（{html.escape(str(d.get('basePreset')))} → {html.escape(str(d.get('targetPreset')))}）："
        f"VLM 往返减少 <b>{float(d.get('vlmCallReductionRate', 0)) * 100:.1f}%</b>，"
        f"截屏上传减少 <b>{float(d.get('screenshotReductionRate', 0)) * 100:.1f}%</b>，"
        f"节省 <b>{int(d.get('stepsSaved', 0))}</b> 步</div>"
        if d
        else ""
    )
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>SkyDuplex CUA A/B Benchmark</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f131c;color:#e6edf7;margin:28px}}
h1{{margin:0 0 12px;font-size:20px}}
.banner{{background:#1b263b;border:1px solid #335c81;border-radius:10px;padding:12px 16px;margin:14px 0}}
table{{width:100%;border-collapse:collapse;background:#161b26;border-radius:10px;overflow:hidden}}
th,td{{padding:10px 12px;border-bottom:1px solid #263042;text-align:left;font-size:13px}}
th{{background:#1c2333;color:#9cb0cc}}
</style></head><body>
<h1>SkyDuplex CUA A/B 回归基准评测报告</h1>
{delta_banner}
<table>
<thead><tr><th>Preset</th><th>Screenshot</th><th>ops_group</th><th>通过率</th><th>VLM 往返</th><th>截屏上传</th><th>省截屏</th><th>@eN 引用</th><th>ops_group 组数</th></tr></thead>
<tbody>{''.join(rows)}</tbody>
</table></body></html>"""
    out.write_text(doc, encoding="utf-8")
    return out
