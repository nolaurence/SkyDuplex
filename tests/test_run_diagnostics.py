"""SkyDuplex `runs/` 离线可视化诊断与评测回放工具单元测试。"""
from __future__ import annotations

import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from PIL import Image

from skydive_agent.diagnostics import (
    FAILURE_BASH_ERROR,
    FAILURE_EXECUTOR_ERROR,
    FAILURE_INTERRUPTED,
    FAILURE_LOOP_WARNING,
    FAILURE_SAFETY_BLOCKED,
    FAILURE_STALE_REF,
    FAILURE_UIPI,
    compute_batch_summary,
    load_run,
    main,
    render_batch_index_html,
    render_run_report_html,
    write_batch_reports,
    write_run_report,
)


class _ExternalResourceScanner(HTMLParser):
    """扫描 HTML 中所有外部 URL 资源引用（script/link/img/source/iframe 及 style 中 url()）。"""

    def __init__(self) -> None:
        super().__init__()
        self.external_refs: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l == "style":
            self._in_style = True
        for k, v in attrs:
            if not v:
                continue
            val = v.strip()
            if k.lower() in ("src", "href", "poster") and re.match(r"^(?:https?:)?//", val, re.IGNORECASE):
                self.external_refs.append(f"<{tag_l} {k}={val!r}>")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            for m in re.finditer(r"url\(\s*['\"]?((?:https?:)?//[^)'\"]+)['\"]?\s*\)", data, re.IGNORECASE):
                self.external_refs.append(f"<style url({m.group(1)})>")
            for m in re.finditer(r"@import\s+['\"]((?:https?:)?//[^'\"]+)['\"]", data, re.IGNORECASE):
                self.external_refs.append(f"<style @import {m.group(1)}>")


def _assert_zero_external_resources(html_text: str) -> None:
    scanner = _ExternalResourceScanner()
    scanner.feed(html_text)
    assert scanner.external_refs == [], f"检测到非自包含外部资源引用：{scanner.external_refs}"


def _make_jpeg_bytes(width: int = 1280, height: int = 720, color: tuple[int, int, int] = (30, 80, 140)) -> bytes:
    im = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _write_frame(run_dir: Path, rel_path: str, width: int = 1280, height: int = 720) -> Path:
    fpath = run_dir / rel_path
    fpath.parent.mkdir(parents=True, exist_ok=True)
    fpath.write_bytes(_make_jpeg_bytes(width, height))
    return fpath


def _create_rich_run(tmp_path: Path, run_id: str = "sc_rich_case") -> Path:
    """构造覆盖全量事件、@eN/STALE_REF、UIPI、Bash、反思、中断与缺失帧的综合样例会话。"""
    run_dir = tmp_path / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    _write_frame(run_dir, "frames/seq_0001_initial.jpg", 1280, 720)
    _write_frame(run_dir, "frames/seq_0002_after_step_1.jpg", 1280, 720)
    _write_frame(run_dir, "frames/seq_0003_during_think.jpg", 1280, 720)
    # 故意不创建 frames/seq_0004_missing.jpg，验证缺失帧容错

    events = [
        {
            "idx": 1,
            "event_id": "e1",
            "ts": 1700000000.0,
            "ts_str": "2026-12-25 10:00:00.000",
            "kind": "user_input",
            "source": "sidecar",
            "text": "打开设置并提交表单",
        },
        {
            "idx": 2,
            "event_id": "e2",
            "ts": 1700000000.2,
            "ts_str": "2026-12-25 10:00:00.200",
            "kind": "screenshot",
            "label": "initial",
            "seq": 1,
            "width": 1280,
            "height": 720,
            "file": "frames/seq_0001_initial.jpg",
        },
        {
            "idx": 3,
            "event_id": "e3",
            "ts": 1700000001.0,
            "ts_str": "2026-12-25 10:00:01.000",
            "kind": "fast_action",
            "step": 1,
            "ttft_ms": 420.0,
            "raw": "click @e1\ntype \"hello </script> world\"",
            "results": [
                {
                    "raw": "click @e1",
                    "verb": "click",
                    "args": {
                        "ref": "e1",
                        "ref_label": "提交按钮",
                        "ref_role": "button",
                        "x": 640,
                        "y": 360,
                        "display_x": 960.0,
                        "display_y": 540.0,
                    },
                    "ok": True,
                    "error": None,
                    "elapsed_ms": 32.5,
                    "simulated": False,
                    "ts": "2026-12-25 10:00:00.900",
                },
                {
                    "raw": 'type "hello </script> world"',
                    "verb": "type",
                    "args": {"text": "hello </script> world"},
                    "ok": True,
                    "error": None,
                    "elapsed_ms": 8.0,
                    "simulated": False,
                    "ts": "2026-12-25 10:00:00.980",
                },
            ],
        },
        {
            "idx": 4,
            "event_id": "e4",
            "ts": 1700000001.3,
            "ts_str": "2026-12-25 10:00:01.300",
            "kind": "screenshot",
            "label": "after_step_1",
            "seq": 2,
            "width": 1280,
            "height": 720,
            "file": "frames/seq_0002_after_step_1.jpg",
        },
        {
            "idx": 5,
            "event_id": "e5",
            "ts": 1700000002.1,
            "ts_str": "2026-12-25 10:00:02.100",
            "kind": "fast_action",
            "step": 2,
            "ttft_ms": 680.0,
            "raw": "click @e9",
            "results": [
                {
                    "raw": "click @e9",
                    "verb": "click",
                    "args": {"ref": "e9"},
                    "ok": False,
                    "error": "STALE_REF: @e9 is not in the current UI snapshot; re-check Active UI elements or use exact X Y coordinates",
                    "elapsed_ms": 0.0,
                    "simulated": False,
                    "ts": "2026-12-25 10:00:02.100",
                }
            ],
        },
        {
            "idx": 6,
            "event_id": "e6",
            "ts": 1700000002.8,
            "ts_str": "2026-12-25 10:00:02.800",
            "kind": "fast_action",
            "step": 3,
            "ttft_ms": 510.0,
            "raw": "click 1100 500",
            "results": [
                {
                    "raw": "click 1100 500",
                    "verb": "click",
                    "args": {"x": 1100, "y": 500},
                    "ok": False,
                    "error": "Windows UIPI blocked: target window '用户帐户控制' runs at High/Admin (12288), higher than MiniSkydive (Medium (8192), UIAccess=0).",
                    "elapsed_ms": 1.2,
                    "simulated": False,
                    "ts": "2026-12-25 10:00:02.800",
                }
            ],
        },
        {
            "idx": 7,
            "event_id": "e7",
            "ts": 1700000003.2,
            "ts_str": "2026-12-25 10:00:03.200",
            "kind": "screenshot",
            "label": "during_think",
            "seq": 3,
            "width": 1280,
            "height": 720,
            "file": "frames/seq_0003_during_think.jpg",
        },
        {
            "idx": 8,
            "event_id": "e8",
            "ts": 1700000004.7,
            "ts_str": "2026-12-25 10:00:04.700",
            "kind": "reflection",
            "step": 3,
            "elapsed_ms": 1500.0,
            "decision": {
                "task_completed": False,
                "should_continue": True,
                "next_action_plan": "run_bash dir /b",
            },
            "reasoning_tokens": 120,
            "usage": {
                "prompt_tokens": 10000,
                "prompt_cache_hit_tokens": 6000,
                "completion_tokens": 200,
            },
        },
        {
            "idx": 9,
            "event_id": "e9",
            "ts": 1700000005.1,
            "ts_str": "2026-12-25 10:00:05.100",
            "kind": "bash",
            "command": "rm -rf /",
            "exit_code": -1,
            "blocked": True,
            "elapsed_ms": 1.0,
            "stdout": "",
            "stderr": "destructive recursive delete on root/home",
        },
        {
            "idx": 10,
            "event_id": "e10",
            "ts": 1700000005.8,
            "ts_str": "2026-12-25 10:00:05.800",
            "kind": "bash",
            "command": "powershell -Command bad-syntax",
            "exit_code": 1,
            "blocked": False,
            "elapsed_ms": 230.0,
            "stdout": "",
            "stderr": "ParserError: syntax error",
        },
        {
            "idx": 11,
            "event_id": "e11",
            "ts": 1700000009.5,
            "ts_str": "2026-12-25 10:00:09.500",
            "kind": "reflection",
            "step": 4,
            "elapsed_ms": 4800.0,
            "decision": {
                "task_completed": False,
                "should_continue": True,
                "next_action_plan": "Fast executor entered a 2-step repeating loop; switch strategy.",
            },
            "reasoning_tokens": 480,
            "usage": {
                "prompt_tokens": 12000,
                "prompt_tokens_details": {"cached_tokens": 9000},
                "completion_tokens_details": {"reasoning_tokens": 480},
            },
        },
        {
            "idx": 12,
            "event_id": "e12",
            "ts": 1700000010.0,
            "ts_str": "2026-12-25 10:00:10.000",
            "kind": "fast_action",
            "step": 5,
            "ttft_ms": 900.0,
            "raw": "open_app \"不存在的应用\"",
            "results": [
                {
                    "raw": 'open_app "不存在的应用"',
                    "verb": "open_app",
                    "args": {"text": "不存在的应用"},
                    "ok": False,
                    "error": "Failed to open app '不存在的应用': not found",
                    "elapsed_ms": 50.0,
                    "simulated": False,
                    "ts": "2026-12-25 10:00:10.000",
                }
            ],
        },
        {
            "idx": 13,
            "event_id": "e13",
            "ts": 1700000011.0,
            "ts_str": "2026-12-25 10:00:11.000",
            "kind": "fast_action",
            "step": 6,
            "ttft_ms": 300.0,
            "raw": "# interrupted by user before any action executed",
            "results": [],
        },
        {
            "idx": 14,
            "event_id": "e14",
            "ts": 1700000011.5,
            "ts_str": "2026-12-25 10:00:11.500",
            "kind": "screenshot",
            "label": "after_step_6",
            "seq": 4,
            "width": 1280,
            "height": 720,
            "file": "frames/seq_0004_missing.jpg",
        },
        {
            "idx": 15,
            "event_id": "e15",
            "ts": 1700000012.0,
            "ts_str": "2026-12-25 10:00:12.000",
            "kind": "recall",
            "range": "last 5m",
            "keyword": "设置",
            "matched_lines": 12,
            "attached_frames": 2,
        },
        {
            "idx": 16,
            "event_id": "e16",
            "ts": 1700000012.5,
            "ts_str": "2026-12-25 10:00:12.500",
            "kind": "eviction",
            "evicted": 30,
            "kept": 40,
            "est_tokens": 52000,
        },
        {
            "idx": 17,
            "event_id": "e17",
            "ts": 1700000013.0,
            "ts_str": "2026-12-25 10:00:13.000",
            "kind": "watch",
            "text": "检测到页面加载完成",
        },
        {
            "idx": 18,
            "event_id": "e18",
            "ts": 1700000013.5,
            "ts_str": "2026-12-25 10:00:13.500",
            "kind": "summary",
            "summary": "阶段性任务摘要",
        },
    ]

    # 故意混入 1 行损坏 JSON 和 1 行非对象 JSON，验证容错能力
    lines = [json.dumps(ev, ensure_ascii=False) for ev in events]
    lines.insert(4, "{broken_json_line")
    lines.insert(8, "[1, 2, 3]")
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 附带 history.txt，验证自动回补 low_think_summary
    (run_dir / "history.txt").write_text(
        "=== SKYDIVE-AGENT SESSION sc_rich_case STARTED AT 2026-12-25 10:00:00.000 ===\n"
        "[2026-12-25 10:00:04.700] [LOW_THINK_REFLECT step=3 1500.0ms reasoning_tokens=120] {\"task_completed\": false}\n"
        "  - low_think_summary: 需要检查当前目录权限并排查 UIPI 拦截原因。\n",
        encoding="utf-8",
    )
    return run_dir


def test_events_jsonl_full_metrics_and_attribution(tmp_path: Path) -> None:
    run_dir = _create_rich_run(tmp_path)
    loaded = load_run(run_dir, coord_space="auto")
    summary = loaded.summary
    assert summary is not None

    # 容错统计与基础指标
    assert loaded.source_format == "events.jsonl"
    assert loaded.coord_space_resolved == "pixel"  # 因存在 x=1100 > 1005
    assert summary.corrupt_line_count == 2
    assert summary.missing_frame_count == 1
    assert summary.turn_count == 1
    assert summary.screenshot_count == 4
    assert summary.recall_count == 1
    assert summary.eviction_count == 1
    assert summary.interrupted_count == 1
    assert summary.bash_count == 2
    assert summary.bash_blocked_count == 1
    assert summary.bash_failed_count == 1

    # 动作总数：click @e1(ok) + type(ok) + click @e9(err) + click 1100 500(err) + open_app(err) = 5
    assert summary.action_total == 5
    assert summary.action_success == 2
    assert summary.action_failed == 3
    assert summary.action_success_rate == pytest.approx(0.4, abs=1e-4)

    # TTFT 统计：[300, 420, 510, 680, 900]
    assert summary.ttft.count == 5
    assert summary.ttft.p50_ms == pytest.approx(510.0)
    assert summary.ttft.max_ms == pytest.approx(900.0)

    # UIA @eN 命中率与 STALE_REF 统计
    # 指针交互动作共 3 条：click @e1(ref, ok), click @e9(ref, STALE_REF), click 1100 500(coord_only, err)
    uia = summary.uia_refs
    assert uia.pointer_action_total == 3
    assert uia.ref_action_total == 2
    assert uia.coord_only_action_total == 1
    assert uia.ref_adoption_rate == pytest.approx(2 / 3, abs=1e-4)
    assert uia.ref_success_count == 1
    assert uia.ref_hit_rate == pytest.approx(0.5, abs=1e-4)
    assert uia.stale_ref_count == 1
    assert uia.stale_ref_rate_of_refs == pytest.approx(0.5, abs=1e-4)
    assert len(uia.stale_ref_incidents) == 1
    assert uia.stale_ref_incidents[0].refs == ["e9"]

    # 反思耗时分布与 Token 缓存命中率
    ref = summary.reflection
    assert ref.latency.count == 2
    assert ref.latency.min_ms == pytest.approx(1500.0)
    assert ref.latency.max_ms == pytest.approx(4800.0)
    assert ref.latency.p50_ms == pytest.approx(3150.0)
    assert ref.latency.p95_ms == pytest.approx(4635.0)
    bucket_map = {b.label: b.count for b in ref.buckets}
    assert bucket_map == {"<1s": 0, "1-2s": 1, "2-4s": 0, "4-8s": 1, ">=8s": 0}
    assert ref.total_reasoning_tokens == 600
    assert ref.mean_reasoning_tokens == pytest.approx(300.0)
    assert ref.total_prompt_tokens == 22000
    assert ref.total_cached_tokens == 15000
    assert ref.cache_hit_rate == pytest.approx(15000 / 22000, abs=1e-4)

    # 验证从 history.txt 自动补充了 low_think_summary
    reflect_steps = [s for s in loaded.steps if s.kind == "reflection"]
    assert len(reflect_steps) == 2
    assert "排查 UIPI 拦截原因" in reflect_steps[0].reasoning_summary

    # 验证操作前/操作后帧关联
    first_action_step = next(s for s in loaded.steps if s.kind == "fast_action")
    assert first_action_step.before_frame is not None
    assert first_action_step.before_frame.seq == 1
    assert first_action_step.after_frame is not None
    assert first_action_step.after_frame.seq == 2

    # 失败归因全分类验证
    cats = {c.category: c.count for c in summary.failures.categories}
    assert cats[FAILURE_STALE_REF] == 1
    assert cats[FAILURE_UIPI] == 1
    assert cats[FAILURE_SAFETY_BLOCKED] == 1
    assert cats[FAILURE_BASH_ERROR] == 1
    assert cats[FAILURE_EXECUTOR_ERROR] == 1
    assert cats[FAILURE_INTERRUPTED] == 1
    assert cats[FAILURE_LOOP_WARNING] == 1
    assert summary.failures.total_failures == 7


def test_history_txt_fallback_parsing(tmp_path: Path) -> None:
    """无 events.jsonl 时，自动回退解析 history.txt（含括号错误、@eN、反思与 Bash）。"""
    run_dir = tmp_path / "sc_legacy_history"
    run_dir.mkdir()
    _write_frame(run_dir, "frames/seq_0001_initial.jpg", 1024, 576)
    _write_frame(run_dir, "frames/seq_0002_after_step_1.jpg", 1024, 576)

    history_text = "\n".join(
        [
            "=== SKYDIVE-AGENT SESSION sc_legacy_history STARTED AT 2026-12-25 09:00:00.000 ===",
            "[2026-12-25 09:00:01.000] [USER:sidecar] 帮我点击确认按钮",
            "[2026-12-25 09:00:01.100] [SCREENSHOT:initial] seq=1 size=1024x576 file=frames/seq_0001_initial.jpg",
            "[2026-12-25 09:00:02.000] [FAST_ACTION step=1 ttft=450.5ms]",
            "  - [2026-12-25 09:00:02.000] click @e2 -> OK (22.0ms)",
            "  - [2026-12-25 09:00:02.050] click 700 660 -> ERR(Windows UIPI blocked: target window 'HYP.exe (Chrome Legacy Window)' runs at High/Admin (12288)) (1.1ms)",
            "[2026-12-25 09:00:02.300] [SCREENSHOT:after_step_1] seq=2 size=1024x576 file=frames/seq_0002_after_step_1.jpg",
            '[2026-12-25 09:00:04.800] [LOW_THINK_REFLECT step=1 2400.0ms reasoning_tokens=88] {"task_completed": false, "should_continue": true, "next_action_plan": "run_bash echo hi"}',
            "  - low_think_summary: 检查管理员窗口状态",
            "[2026-12-25 09:00:05.200] [SLOW_BASH exit=0 120.0ms] $ echo hi",
            "  - stdout: hi",
            "[2026-12-25 09:00:05.600] [SLOW_BASH BLOCKED 0.4ms] $ rm -rf /",
            "[2026-12-25 09:00:06.000] [HISTORY_RECALL] range=last 5m lines=5 frames=1/2",
            "[2026-12-25 09:00:06.500] [CONTEXT_32K_SLIDE] evicted=10 kept=20 est_tokens=30000",
        ]
    )
    (run_dir / "history.txt").write_text(history_text, encoding="utf-8")

    loaded = load_run(run_dir, coord_space="auto")
    assert loaded.source_format == "history.txt"
    # y=660 > 576 且 <= 1000，应自动识别为 0..1000 归一化坐标
    assert loaded.coord_space_resolved == "1000"
    assert loaded.summary is not None
    assert loaded.summary.turn_count == 1
    assert loaded.summary.action_total == 2
    assert loaded.summary.uia_refs.ref_action_total == 1
    assert loaded.summary.uia_refs.ref_success_count == 1
    assert loaded.summary.bash_count == 2
    assert loaded.summary.bash_blocked_count == 1
    assert loaded.summary.reflection.latency.count == 1
    assert loaded.summary.reflection.total_reasoning_tokens == 88

    # 校验含嵌套括号的 UIPI 错误文本没有被截断
    act_step = next(s for s in loaded.steps if s.kind == "fast_action")
    assert "High/Admin (12288)" in (act_step.actions[1].error or "")
    assert FAILURE_UIPI in act_step.failure_categories


def test_coordinate_mapping_pixel_and_1000_modes(tmp_path: Path) -> None:
    """验证点击与拖拽在 pixel 模式、1000 模式与 auto 模式下的精确百分比落点映射。"""
    run_dir = tmp_path / "sc_coords"
    run_dir.mkdir()
    _write_frame(run_dir, "frames/seq_0001_initial.jpg", 1280, 720)
    events = [
        {"idx": 1, "ts": 100.0, "ts_str": "2026-12-25 12:00:00.000", "kind": "screenshot", "label": "initial", "seq": 1, "width": 1280, "height": 720, "file": "frames/seq_0001_initial.jpg"},
        {
            "idx": 2,
            "ts": 101.0,
            "ts_str": "2026-12-25 12:00:01.000",
            "kind": "fast_action",
            "step": 1,
            "raw": "click 640 360\ndrag 320 180 960 540",
            "results": [
                {"raw": "click 640 360", "verb": "click", "args": {"x": 640, "y": 360}, "ok": True, "elapsed_ms": 10.0},
                {"raw": "drag 320 180 960 540", "verb": "drag", "args": {"x1": 320, "y1": 180, "x2": 960, "y2": 540}, "ok": True, "elapsed_ms": 20.0},
            ],
        },
    ]
    (run_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

    # 1. 显式 pixel 模式（1280x720）
    run_px = load_run(run_dir, coord_space="pixel")
    st_px = next(s for s in run_px.steps if s.kind == "fast_action")
    ov_click_px = st_px.actions[0].overlay
    ov_drag_px = st_px.actions[1].overlay
    assert ov_click_px is not None and ov_click_px.x_pct == pytest.approx(50.0) and ov_click_px.y_pct == pytest.approx(50.0)
    assert ov_drag_px is not None
    assert ov_drag_px.x_pct == pytest.approx(25.0) and ov_drag_px.y_pct == pytest.approx(25.0)
    assert ov_drag_px.x2_pct == pytest.approx(75.0) and ov_drag_px.y2_pct == pytest.approx(75.0)

    # 2. 显式 1000 归一化模式
    run_1000 = load_run(run_dir, coord_space="1000")
    st_1000 = next(s for s in run_1000.steps if s.kind == "fast_action")
    ov_click_1000 = st_1000.actions[0].overlay
    ov_drag_1000 = st_1000.actions[1].overlay
    assert ov_click_1000 is not None and ov_click_1000.x_pct == pytest.approx(64.0) and ov_click_1000.y_pct == pytest.approx(36.0)
    assert ov_drag_1000 is not None
    assert ov_drag_1000.x_pct == pytest.approx(32.0) and ov_drag_1000.y_pct == pytest.approx(18.0)
    assert ov_drag_1000.x2_pct == pytest.approx(96.0) and ov_drag_1000.y2_pct == pytest.approx(54.0)


def test_empty_run_dir_tolerance(tmp_path: Path) -> None:
    """仅有启动横幅的空会话目录不崩溃且能正常输出 HTML 报告。"""
    empty_dir = tmp_path / "sc_empty_case"
    empty_dir.mkdir()
    (empty_dir / "history.txt").write_text(
        "=== SKYDIVE-AGENT SESSION sc_empty_case STARTED AT 2026-12-25 23:12:43.112 ===\n",
        encoding="utf-8",
    )
    loaded = load_run(empty_dir)
    assert loaded.source_format == "empty"
    assert loaded.summary is not None
    assert loaded.summary.step_count == 0
    assert loaded.summary.started_at == "2026-12-25 23:12:43.112"

    html_text = render_run_report_html(loaded)
    _assert_zero_external_resources(html_text)
    assert "sc_empty_case" in html_text


def test_self_contained_html_embed_and_external_modes(tmp_path: Path) -> None:
    """验证自包含 HTML 零外部依赖、安全转义 `</script>`、内嵌压缩与相对路径两种模式。"""
    run_dir = _create_rich_run(tmp_path)
    loaded = load_run(run_dir)

    # 1. 内嵌图片模式（压缩宽度到 320px）
    out_embed = tmp_path / "out_embed" / "report.html"
    write_run_report(loaded, out_embed, embed_images=True, max_image_width=320)
    html_embed = out_embed.read_text(encoding="utf-8")
    _assert_zero_external_resources(html_embed)
    assert "data:image/jpeg;base64," in html_embed
    assert "SkyDuplex 离线诊断与评测回放" in html_embed
    assert "UIA @eN 元素引用命中率" in html_embed
    assert "失败归因汇总与定位清单" in html_embed
    # 确保日志里的 `</script>` 被转义为 `<\/script>`，不会提前截断脚本标签
    assert "hello <\\/script> world" in html_embed

    # 2. 相对路径轻量模式
    out_rel = tmp_path / "out_rel" / "report.html"
    write_run_report(loaded, out_rel, embed_images=False)
    html_rel = out_rel.read_text(encoding="utf-8")
    _assert_zero_external_resources(html_rel)
    assert "data:image/jpeg;base64," not in html_rel
    assert "frames/seq_0001_initial.jpg" in html_rel


def test_batch_summary_and_index_generation(tmp_path: Path) -> None:
    """验证批量扫描多会话目录生成单会话报告与零外部依赖 index.html 总览页。"""
    runs_root = tmp_path / "runs_root"
    runs_root.mkdir()
    _create_rich_run(runs_root, "sc_run_a")

    run_b = runs_root / "sc_run_b"
    run_b.mkdir()
    (run_b / "history.txt").write_text(
        "=== SKYDIVE-AGENT SESSION sc_run_b STARTED AT 2026-12-25 11:00:00.000 ===\n",
        encoding="utf-8",
    )

    loaded_runs = [load_run(runs_root / "sc_run_a"), load_run(run_b)]
    batch = compute_batch_summary(str(runs_root), loaded_runs)
    assert batch.total_runs == 2
    assert batch.active_runs == 1
    assert batch.empty_runs == 1
    assert batch.total_stale_refs == 1

    out_dir = tmp_path / "batch_out"
    index_path, files = write_batch_reports(loaded_runs, batch, out_dir, embed_images=True, max_image_width=320)
    assert index_path.is_file()
    assert len(files) == 2
    assert (out_dir / "sc_run_a.html").is_file()
    assert (out_dir / "sc_run_b.html").is_file()

    index_html = index_path.read_text(encoding="utf-8")
    _assert_zero_external_resources(index_html)
    assert "sc_run_a.html" in index_html
    assert "sc_run_b.html" in index_html
    assert "SkyDuplex 批量会话诊断评测总览" in index_html


def test_cli_single_batch_json_and_summary_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """验证 CLI 完整参数：单会话 report、直接路径、--json、--summary-only、--all、错误路径退出码。"""
    runs_root = tmp_path / "cli_runs"
    runs_root.mkdir()
    run_dir = _create_rich_run(runs_root, "sc_cli_test")

    # 1. --summary-only + --json（不生成 HTML）
    json_out = tmp_path / "metrics.json"
    html_unused = tmp_path / "should_not_exist.html"
    rc = main(["report", str(run_dir), "-o", str(html_unused), "--json", str(json_out), "--summary-only"])
    assert rc == 0
    assert json_out.is_file()
    assert not html_unused.exists()
    out_txt = capsys.readouterr().out
    assert "SkyDuplex 会话诊断摘要" in out_txt
    assert "STALE_REF" in out_txt
    parsed_json = json.loads(json_out.read_text(encoding="utf-8"))
    assert parsed_json["session_id"] == "sc_cli_test"
    assert parsed_json["uia_refs"]["stale_ref_count"] == 1

    # 2. 便捷路径模式（省略 report 子命令）生成 HTML
    html_out = tmp_path / "single.html"
    rc2 = main([str(run_dir), "-o", str(html_out), "--no-embed-images", "--coord-space", "pixel"])
    assert rc2 == 0
    assert html_out.is_file()
    _assert_zero_external_resources(html_out.read_text(encoding="utf-8"))

    # 3. 批量模式 --all + --json
    batch_dir = tmp_path / "batch_cli_out"
    batch_json = tmp_path / "batch_metrics.json"
    rc3 = main(["report", str(runs_root), "--all", "-o", str(batch_dir), "--json", str(batch_json), "--max-image-width", "320"])
    assert rc3 == 0
    assert (batch_dir / "index.html").is_file()
    assert (batch_dir / "sc_cli_test.html").is_file()
    assert batch_json.is_file()

    # 4. 不存在路径返回退出码 1
    rc4 = main(["report", str(tmp_path / "does_not_exist")])
    assert rc4 == 1


def test_real_production_run_sample_if_present(tmp_path: Path) -> None:
    """若工作区存在真实生产会话 `runs/sc_d7840066b8dc48`，执行端到端加载与报告生成校验。"""
    repo_root = Path(__file__).resolve().parents[1]
    real_run = repo_root / "runs" / "sc_d7840066b8dc48"
    if not real_run.is_dir():
        pytest.skip("工作区未包含样例目录 runs/sc_d7840066b8dc48")

    loaded = load_run(real_run, coord_space="auto")
    assert loaded.source_format == "events.jsonl"
    assert loaded.coord_space_resolved == "pixel"
    assert loaded.summary is not None
    assert loaded.summary.turn_count == 8
    assert loaded.summary.screenshot_count == 33
    assert loaded.summary.reflection.latency.count == 2
    assert loaded.summary.bash_count == 2
    assert loaded.summary.bash_failed_count == 1
    assert loaded.summary.interrupted_count == 1

    out_html = tmp_path / "real_sc_d7840066b8dc48.html"
    write_run_report(loaded, out_html, embed_images=True, max_image_width=640)
    html_text = out_html.read_text(encoding="utf-8")
    _assert_zero_external_resources(html_text)
    assert "data:image/jpeg;base64," in html_text
    assert "sc_d7840066b8dc48" in html_text


def test_auto_coord_space_display_ratio_and_consecutive_loop_detection(tmp_path: Path) -> None:
    """验证 auto 模式利用 display_x/display_y 反推 0..1000 坐标空间，及连续 3 步重复动作循环告警。"""
    run_dir = tmp_path / "sc_ratio_loop"
    run_dir.mkdir()
    _write_frame(run_dir, "frames/seq_0001_initial.jpg", 1280, 720)
    # 16:9 屏幕（2560x1440）：在 0..1000 空间中 (500, 500) 对应 display (1280, 720)
    # x/y = 1.0，但 display_x/display_y = 16/9 ≈ 1.778，obs_ratio = 0.5625 ≈ 720/1280 -> 识别为 1000
    events = [
        {"idx": 1, "ts": 10.0, "ts_str": "2026-12-25 13:00:00.000", "kind": "user_input", "source": "sidecar", "text": "点击中间按钮"},
        {"idx": 2, "ts": 10.1, "ts_str": "2026-12-25 13:00:00.100", "kind": "screenshot", "label": "initial", "seq": 1, "width": 1280, "height": 720, "file": "frames/seq_0001_initial.jpg"},
        {
            "idx": 3,
            "ts": 11.0,
            "ts_str": "2026-12-25 13:00:01.000",
            "kind": "fast_action",
            "step": 1,
            "raw": "click @e1",
            "results": [{"raw": "click @e1", "verb": "click", "args": {"ref": "e1", "x": 500, "y": 500, "display_x": 1280, "display_y": 720}, "ok": True, "elapsed_ms": 12.0}],
        },
        {
            "idx": 4,
            "ts": 12.0,
            "ts_str": "2026-12-25 13:00:02.000",
            "kind": "fast_action",
            "step": 2,
            "raw": "click @e1",
            "results": [{"raw": "click @e1", "verb": "click", "args": {"ref": "e1", "x": 500, "y": 500, "display_x": 1280, "display_y": 720}, "ok": True, "elapsed_ms": 12.0}],
        },
        {
            "idx": 5,
            "ts": 13.0,
            "ts_str": "2026-12-25 13:00:03.000",
            "kind": "fast_action",
            "step": 3,
            "raw": "click @e1",
            "results": [{"raw": "click @e1", "verb": "click", "args": {"ref": "e1", "x": 500, "y": 500, "display_x": 1280, "display_y": 720}, "ok": True, "elapsed_ms": 12.0}],
        },
    ]
    (run_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

    loaded = load_run(run_dir, coord_space="auto")
    assert loaded.coord_space_resolved == "1000"
    assert loaded.summary is not None
    assert loaded.summary.uia_refs.ref_adoption_rate == pytest.approx(1.0)
    assert loaded.summary.uia_refs.ref_hit_rate == pytest.approx(1.0)
    cats = {c.category: c.count for c in loaded.summary.failures.categories}
    assert cats.get(FAILURE_LOOP_WARNING) == 1
