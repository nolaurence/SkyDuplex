"""Unit tests for DeepSeek V4.1 Flash Computer Use optimizations (P0 + P0 + P1 + P2)."""
from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest
from PIL import Image

from skydive_agent.actions import ui_tree as ui_tree_mod
from skydive_agent.actions.executor import DryRunExecutor, coords_to_logical
from skydive_agent.actions.parser import LineActionParser, parse_action_line
from skydive_agent.actions.ui_tree import (
    UIElementNode,
    UIElementsSnapshot,
    capture_active_ui_elements,
    format_ui_elements_summary,
    format_ui_elements_with_refs,
    parse_ui_refs_from_text,
    project_ui_point,
)
from skydive_agent.actions.windows_executor import map_windows_coords
from skydive_agent.agent.prompts import build_system_prompt
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, LLMConfig, VADConfig, load_config
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM, extract_reasoning_tokens
from skydive_agent.sidecar.engine import SidecarSession
from skydive_agent.types import ActionCommand, ScreenFrame


def _sample_jpeg(w: int = 1024, h: int = 640) -> bytes:
    im = Image.new("RGB", (w, h), (40, 80, 120))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=60)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# P0-1: Official DeepSeek API thinking switch & reasoning_effort vs vLLM
# ---------------------------------------------------------------------------
def test_deepseek_official_api_vs_vllm_payloads():
    official = UnifiedDualModeLLM(
        LLMConfig(
            dialect="deepseek",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-flash",
            reflect_reasoning_effort="low",
        )
    )
    o_fast = official.build_fast_action_payload([{"role": "user", "content": "click ok"}])
    assert o_fast["thinking"] == {"type": "disabled"}
    assert "chat_template_kwargs" not in o_fast
    assert "reasoning_effort" not in o_fast

    o_ref = official.build_low_reflect_payload([{"role": "user", "content": "reflect"}])
    assert o_ref["thinking"] == {"type": "enabled"}
    assert o_ref["reasoning_effort"] == "low"
    assert o_ref["max_tokens"] == 2048
    assert "chat_template_kwargs" not in o_ref

    # Self-hosted vLLM/SGLang preserves chat_template_kwargs compatibility
    vllm = UnifiedDualModeLLM(
        LLMConfig(
            dialect="deepseek",
            base_url="http://127.0.0.1:8000/v1",
            model="deepseek-flash",
            reflect_reasoning_effort="low",
        )
    )
    v_fast = vllm.build_fast_action_payload([{"role": "user", "content": "click ok"}])
    assert v_fast["chat_template_kwargs"] == {"enable_thinking": False, "thinking_mode": "chat"}
    assert "thinking" not in v_fast

    v_ref = vllm.build_low_reflect_payload([{"role": "user", "content": "reflect"}])
    assert v_ref["chat_template_kwargs"] == {
        "enable_thinking": True,
        "thinking_mode": "thinking",
        "reasoning_effort": "low",
    }
    assert "thinking" not in v_ref


# ---------------------------------------------------------------------------
# P0-2: macOS Accessibility + Screen Recording fail-fast in SidecarSession
# ---------------------------------------------------------------------------
class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def accept(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


class _NeverCalledLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = None

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.calls += 1
        yield 'done "should not run"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.calls += 1
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def aclose(self) -> None:
        return None


def test_sidecar_fails_fast_when_macos_accessibility_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        "skydive_agent.sidecar.engine.check_macos_permissions",
        lambda: {
            "platform": "darwin",
            "quartz_available": True,
            "screen_recording": True,
            "accessibility": False,
        },
    )

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(dry_run=False, device_target="macos", safety_confirm_enabled=False),
    )
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.persistent_desktop_memory = False

    llm = _NeverCalledLLM()
    base_rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=DryRunExecutor(),
        history=HistoryStore(tmp_path / "runs", session_id="perm-base"),
    )
    ws = _FakeWS()
    session = SidecarSession(ws, base_rt)  # type: ignore[arg-type]

    async def _run() -> None:
        await session._execute_intent("task-perm-1", "点击右上角设置按钮", "auto")

    asyncio.run(_run())

    # Must fail fast BEFORE calling VLM / System 2!
    assert llm.calls == 0
    failed = [m for m in ws.sent if m.get("type") == "task_event" and m.get("event") == "failed"]
    err_status = [m for m in ws.sent if m.get("type") == "status" and m.get("state") == "error"]
    assert failed and "辅助功能" in failed[0]["message"]
    assert "系统权限" in failed[0]["message"]
    assert err_status and "辅助功能" in err_status[0]["summary"]


def test_sidecar_permission_error_reports_both_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        "skydive_agent.sidecar.engine.check_macos_permissions",
        lambda: {
            "platform": "darwin",
            "quartz_available": True,
            "screen_recording": False,
            "accessibility": False,
        },
    )
    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(dry_run=False, device_target="macos"),
    )
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.persistent_desktop_memory = False
    base_rt = SkyDiveRuntime(cfg, llm=_NeverCalledLLM(), asr=MockASR(), executor=DryRunExecutor())
    session = SidecarSession(_FakeWS(), base_rt)  # type: ignore[arg-type]
    err = session._macos_permission_error()
    assert err is not None
    assert "屏幕录制" in err and "辅助功能" in err


# ---------------------------------------------------------------------------
# P1: Tightened reflection budget & reasoning_tokens logging
# ---------------------------------------------------------------------------
def test_config_toml_budget_and_coord_space_defaults():
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(repo_root / "config.toml")
    assert cfg.llm.reflect_max_tokens == 2048
    assert cfg.agent.slow_max_tool_rounds == 5
    assert cfg.agent.coord_space == "pixel"
    assert cfg.agent.ui_tree_enabled is True
    assert cfg.agent.ui_tree_max_nodes == 80
    assert cfg.agent.ui_tree_timeout_ms == 350


def test_reflector_json_tolerates_trailing_extra_data():
    from skydive_agent.agent.reflector import parse_reflection_json

    raw = (
        '{"task_completed": false, "should_continue": true, "next_action_plan": "click 104 96"}'
        ' {"extra": true}'
    )
    dec = parse_reflection_json(raw)
    assert dec.task_completed is False
    assert dec.should_continue is True
    assert dec.next_action_plan == "click 104 96"


def test_extract_reasoning_tokens_formats():
    assert extract_reasoning_tokens(None) is None
    assert extract_reasoning_tokens({}) is None
    assert extract_reasoning_tokens({"completion_tokens_details": {"reasoning_tokens": 0}}) == 0
    assert extract_reasoning_tokens({"completion_tokens_details": {"reasoning_tokens": 184}}) == 184
    assert extract_reasoning_tokens({"output_tokens_details": {"reasoning_tokens": 55}}) == 55
    assert extract_reasoning_tokens({"reasoning_tokens": 77}) == 77


def test_runtime_logs_reasoning_tokens_for_fast_and_reflect(tmp_path: Path, capsys):
    class _UsageLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 22.0
            self.last_decode_ms: float | None = 15.0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.last_usage = {
                "prompt_tokens": 1200,
                "completion_tokens": 14,
                "prompt_cache_hit_tokens": 900,
                "completion_tokens_details": {"reasoning_tokens": 0},
            }
            yield 'click 500 500\ndone "clicked"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(
                content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}',
                reasoning_content="Verified target state cleanly.",
                elapsed_ms=110.0,
                usage={
                    "prompt_tokens": 1400,
                    "completion_tokens": 60,
                    "completion_tokens_details": {"reasoning_tokens": 38},
                },
            )

        async def aclose(self) -> None:
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(dry_run=True, reflect_mode="always", coord_space="1000"),
    )
    hist = HistoryStore(tmp_path / "runs", session_id="rtok-test")
    rt = SkyDiveRuntime(
        cfg,
        llm=_UsageLLM(),
        asr=MockASR(),
        executor=DryRunExecutor(),
        history=hist,
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_sample_jpeg(), width=1024, height=640, seq=seq),
    )
    reflect_events: list[dict[str, Any]] = []
    rt.on_event(lambda ev: reflect_events.append(ev.data) if ev.type == "reflection.json" else None)

    res = asyncio.run(rt.submit_text("点击中间按钮", wait=True))
    assert res["status"] == "completed"

    out = capsys.readouterr().out
    assert "[LATENCY]" in out and "reasoning_tokens=0" in out
    assert "[REFLECT]" in out and "reasoning_tokens=38" in out
    assert rt.status()["last_step_latency"]["reasoning_tokens"] == 0
    assert reflect_events and reflect_events[0]["reasoning_tokens"] == 38

    # Verify history.txt and events.jsonl persisted reasoning_tokens
    assert "reasoning_tokens=38" in hist.history_path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in hist.events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ref_ev = [e for e in events if e.get("kind") == "reflection"]
    assert ref_ev and ref_ev[0]["reasoning_tokens"] == 38


# ---------------------------------------------------------------------------
# P2: Cross-platform AX Tree / UIA hybrid perception & 0..1000 coord space
# ---------------------------------------------------------------------------
def test_ui_tree_projection_and_summary_for_1000_and_pixel():
    nodes = [
        UIElementNode(role="button", label="登录", cx=720.0, cy=450.0, width=80.0, height=32.0),
        UIElementNode(role="textfield", label="搜索框", cx=360.0, cy=90.0, width=300.0, height=28.0),
        # Near-duplicate button should be deduplicated
        UIElementNode(role="button", label="登录", cx=721.0, cy=450.0, width=80.0, height=32.0),
    ]
    frame = ScreenFrame(jpeg_bytes=b"x", width=1024, height=640, seq=1)
    bounds = (0.0, 0.0, 1440.0, 900.0)

    assert project_ui_point(720.0, 450.0, display_bounds=bounds, coord_space="1000", frame=frame) == (500, 500)
    assert project_ui_point(720.0, 450.0, display_bounds=bounds, coord_space="pixel", frame=frame) == (512, 320)

    summary_1000, refs_1000 = format_ui_elements_with_refs(
        nodes, display_bounds=bounds, coord_space="1000", frame=frame, active_app="Chrome", max_nodes=80, snapshot_id="s1"
    )
    assert "coords=0..1000" in summary_1000
    assert "count=2" in summary_1000
    assert '- @e1 button "登录" @(500,500)' in summary_1000
    assert '- @e2 textfield "搜索框" @(250,100)' in summary_1000
    assert refs_1000["e1"].x == 500 and refs_1000["e1"].y == 500
    assert refs_1000["e1"].cx == 720.0 and refs_1000["e1"].cy == 450.0
    assert refs_1000["e2"].label == "搜索框" and refs_1000["e2"].snapshot_id == "s1"

    summary_px = format_ui_elements_summary(
        nodes, display_bounds=bounds, coord_space="pixel", frame=frame, active_app="Chrome", max_nodes=80
    )
    assert "coords=pixel 1024x640" in summary_px
    assert '- @e1 button "登录" @(512,320)' in summary_px


def test_macos_ax_tree_collection_and_untrusted_fallback(monkeypatch):
    class _Pt:
        def __init__(self, x: float, y: float) -> None:
            self.x = x
            self.y = y

    class _Sz:
        def __init__(self, w: float, h: float) -> None:
            self.width = w
            self.height = h

    btn_visible = {
        "AXRole": "AXButton",
        "AXTitle": "Submit",
        "AXEnabled": True,
        "AXPosition": ("pt", _Pt(680, 430)),
        "AXSize": ("sz", _Sz(80, 40)),
    }
    btn_offscreen = {
        "AXRole": "AXButton",
        "AXTitle": "Hidden",
        "AXEnabled": True,
        "AXPosition": ("pt", _Pt(2000, 1200)),
        "AXSize": ("sz", _Sz(80, 40)),
    }
    tab_item = {
        "AXRole": "AXRadioButton",
        "AXSubrole": "AXTabButton",
        "AXTitle": "Settings",
        "AXEnabled": True,
        "AXPosition": ("pt", _Pt(100, 20)),
        "AXSize": ("sz", _Sz(88, 28)),
    }
    root_win = {
        "AXRole": "AXWindow",
        "AXTitle": "Main Window",
        "AXChildren": [btn_visible, btn_offscreen, tab_item],
    }
    app_node = {"AXFocusedWindow": root_win}

    trusted_flag = {"v": True}

    fake_as = SimpleNamespace(
        kAXValueCGPointType=1,
        kAXValueCGSizeType=2,
        AXIsProcessTrusted=lambda: trusted_flag["v"],
        AXUIElementCreateApplication=lambda pid: app_node,
        AXUIElementCopyAttributeValue=lambda elem, attr, _: (0, elem[attr]) if attr in elem else (-25212, None),
        AXValueGetValue=lambda val, kind, _: (True, val[1]),
    )
    fake_appkit = SimpleNamespace(
        NSWorkspace=SimpleNamespace(
            sharedWorkspace=lambda: SimpleNamespace(
                frontmostApplication=lambda: SimpleNamespace(
                    processIdentifier=lambda: 1234,
                    localizedName=lambda: "Google Chrome",
                )
            )
        )
    )

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ui_tree_mod, "get_macos_logical_bounds", lambda: (0.0, 0.0, 1440.0, 900.0))
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_as)
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)

    snap = capture_active_ui_elements(target="macos", max_nodes=80, timeout_ms=150)
    assert snap.active_app == "Google Chrome"
    assert snap.window_title == "Main Window"
    assert [(e.role, e.label) for e in snap.elements] == [("button", "Submit"), ("tab", "Settings")]
    text = snap.format_summary(coord_space="1000")
    assert '- @e1 button "Submit" @(500,500)' in text
    assert "Hidden" not in text

    # Untrusted Accessibility -> silent empty fallback (never raises)
    trusted_flag["v"] = False
    snap_untrusted = capture_active_ui_elements(target="macos", max_nodes=80, timeout_ms=150)
    assert snap_untrusted.elements == []


def test_windows_uia_collection_and_missing_dependency_fallback(monkeypatch):
    class _Rect:
        def __init__(self, l: int, t: int, r: int, b: int) -> None:
            self.left, self.top, self.right, self.bottom = l, t, r, b

    class _Ctrl:
        def __init__(
            self,
            ctype: str,
            name: str,
            rect: _Rect | None = None,
            *,
            offscreen: bool = False,
            children: list[Any] | None = None,
            class_name: str = "",
        ) -> None:
            self.ControlTypeName = ctype
            self.Name = name
            self.BoundingRectangle = rect
            self.IsOffscreen = offscreen
            self.IsEnabled = True
            self.ClassName = class_name
            self._children = children or []

        def GetChildren(self) -> list[Any]:
            return self._children

    root = _Ctrl(
        "WindowControl",
        "Browser",
        class_name="Chrome_WidgetWin_1",
        children=[
            _Ctrl("ButtonControl", "Search", _Rect(910, 520, 1010, 560)),
            _Ctrl("HyperlinkControl", "Offscreen Link", _Rect(10, 10, 100, 30), offscreen=True),
            _Ctrl("EditControl", "Address Bar", _Rect(300, 40, 1620, 68)),
        ],
    )
    fake_auto = SimpleNamespace(GetForegroundControl=lambda: root)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_tree_mod, "get_windows_primary_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)

    snap = capture_active_ui_elements(target="windows", max_nodes=80, timeout_ms=150)
    assert [(e.role, e.label) for e in snap.elements] == [("button", "Search"), ("textfield", "Address Bar")]
    summary = snap.format_summary(coord_space="1000")
    assert '- @e1 button "Search" @(500,500)' in summary
    assert "Offscreen Link" not in summary

    # Missing uiautomation package -> silent empty fallback
    monkeypatch.setitem(sys.modules, "uiautomation", None)
    snap_missing = capture_active_ui_elements(target="windows", max_nodes=80, timeout_ms=150)
    assert snap_missing.elements == []


def test_coord_space_1000_prompt_executors_and_sidecar_cursor(tmp_path: Path, monkeypatch):
    p_1000 = build_system_prompt("macos", coord_space="1000")
    assert "0..1000" in p_1000
    assert "Active UI elements" in p_1000
    assert "__COORD_SYSTEM_RULE__" not in p_1000

    p_px = build_system_prompt("macos", coord_space="pixel")
    assert "exact screenshot pixel coordinates" in p_px

    # macOS Retina logical bounds mapping
    lx, ly = coords_to_logical(500, 250, frame=None, bounds=(0.0, 0.0, 1440.0, 900.0), coord_space="1000")
    assert (lx, ly) == (720.0, 225.0)

    # Windows multi-DPI primary bounds mapping
    wx, wy = map_windows_coords(500, 500, frame=None, primary_bounds=(0, 0, 2560, 1440), coord_space="1000")
    assert (wx, wy) == (1280, 720)

    # Sidecar virtual cursor with coord_space="1000"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("skydive_agent.sidecar.engine.get_macos_logical_bounds", lambda: (0.0, 0.0, 1440.0, 900.0))
    cfg = AppConfig(vad=VADConfig(backend="energy"), agent=AgentConfig(dry_run=True, coord_space="1000"))
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.persistent_desktop_memory = False
    base_rt = SkyDiveRuntime(cfg, llm=_NeverCalledLLM(), asr=MockASR(), executor=DryRunExecutor())
    ws = _FakeWS()
    session = SidecarSession(ws, base_rt)  # type: ignore[arg-type]
    cmd = ActionCommand(verb="click", args={"x": 500, "y": 250}, raw="click 500 250")
    asyncio.run(session.emit_cursor_for_command(cmd, ScreenFrame(jpeg_bytes=b"x", width=1024, height=640, seq=1)))
    cursor_msgs = [m for m in ws.sent if m.get("type") == "cursor_target"]
    assert cursor_msgs and cursor_msgs[0]["nx"] == 0.5 and cursor_msgs[0]["ny"] == 0.25
    assert cursor_msgs[0]["x"] == 720 and cursor_msgs[0]["y"] == 225


def test_runtime_attaches_ui_elements_to_fast_and_reflect_prompts(tmp_path: Path):
    captured_fast_texts: list[str] = []
    captured_reflect_texts: list[str] = []

    class _InspectLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 10.0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            content = messages[-1]["content"]
            txt = content[0]["text"] if isinstance(content, list) else str(content)
            captured_fast_texts.append(txt)
            yield 'click 500 500\ndone "ok"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            content = messages[-1]["content"]
            txt = content[0]["text"] if isinstance(content, list) else str(content)
            captured_reflect_texts.append(txt)
            return LLMCallResult(
                content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}',
                elapsed_ms=20.0,
            )

        async def aclose(self) -> None:
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(dry_run=True, reflect_mode="always", coord_space="1000", ui_tree_enabled=True),
    )
    rt = SkyDiveRuntime(
        cfg,
        llm=_InspectLLM(),
        asr=MockASR(),
        executor=DryRunExecutor(),
        history=HistoryStore(tmp_path / "runs", session_id="ui-hybrid"),
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_sample_jpeg(), width=1024, height=640, seq=seq),
        ui_tree_provider=lambda _fr: 'Active UI elements (app=Chrome, coords=0..1000, count=1):\n- button "发送" @(500,500)',
    )

    res = asyncio.run(rt.submit_text("点击发送", wait=True))
    assert res["status"] == "completed"
    assert captured_fast_texts and '- button "发送" @(500,500)' in captured_fast_texts[0]
    assert "normalized 0..1000" in captured_fast_texts[0]
    assert captured_reflect_texts and '- button "发送" @(500,500)' in captured_reflect_texts[0]
    assert "normalized 0..1000" in captured_reflect_texts[0]


# ---------------------------------------------------------------------------
# @eN element-ref parsing, exact display-coord execution, and STALE_REF guard
# ---------------------------------------------------------------------------
def test_parser_element_ref_commands():
    assert parse_action_line("click @e12") == ActionCommand(
        verb="click", args={"ref": "e12"}, raw="click @e12", emitted_at=pytest.approx(time.time(), abs=5.0)
    )
    c_right = parse_action_line("click @e4 right")
    assert c_right is not None and c_right.verb == "click" and c_right.args == {"ref": "e4", "button": "right"}
    c_dbl = parse_action_line("double_click [e7]")
    assert c_dbl is not None and c_dbl.verb == "double_click" and c_dbl.args == {"ref": "e7"}
    c_rc = parse_action_line("right_click @s3:e9")
    assert c_rc is not None and c_rc.verb == "right_click" and c_rc.args == {"ref": "e9"}
    c_mv = parse_action_line("move e2")
    assert c_mv is not None and c_mv.verb == "move" and c_mv.args == {"ref": "e2"}
    c_sc = parse_action_line("scroll @e5 0 240")
    assert c_sc is not None and c_sc.verb == "scroll" and c_sc.args == {"ref": "e5", "dx": 0, "dy": 240}
    c_drag_rr = parse_action_line("drag @e1 @e2")
    assert c_drag_rr is not None and c_drag_rr.verb == "drag" and c_drag_rr.args == {"ref": "e1", "ref2": "e2"}
    c_drag_rp = parse_action_line("drag @e1 640 360")
    assert c_drag_rp is not None and c_drag_rp.args == {"ref": "e1", "x2": 640, "y2": 360}
    c_drag_pr = parse_action_line("drag 100 200 @e3")
    assert c_drag_pr is not None and c_drag_pr.args == {"x1": 100, "y1": 200, "ref2": "e3"}

    # DSML block with ref parameter
    p = LineActionParser()
    cmds = p.feed('<|DSML|invoke name="click"><|DSML|parameter name="ref">@e8</|DSML|parameter></|DSML|invoke>\n')
    assert len(cmds) == 1 and cmds[0].verb == "click" and cmds[0].args == {"ref": "e8"}


def test_runtime_resolves_element_refs_and_blocks_stale_refs(tmp_path: Path):
    executed_cmds: list[ActionCommand] = []

    class _RecordingExecutor:
        async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None):
            from skydive_agent.types import ActionResult

            executed_cmds.append(cmd)
            return ActionResult(command=cmd, ok=True, elapsed_ms=1.0, simulated=True)

    class _RefLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 5.0
            self.step_calls = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            self.step_calls += 1
            if self.step_calls == 1:
                yield "click @e99\n"  # stale/missing ref -> must fail closed without clicking!
            else:
                yield 'click @e1\ndone "clicked"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(
                content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}',
                elapsed_ms=10.0,
            )

        async def aclose(self) -> None:
            return None

    # Use a real UIElementsSnapshot with 4K display bounds (3840x2160) & 1280x720 screenshot
    snap = UIElementsSnapshot(
        elements=[
            UIElementNode(role="taskbar", label="T3 Code", cx=1057.0, cy=2118.0, width=76.0, height=84.0),
        ],
        display_bounds=(0.0, 0.0, 3840.0, 2160.0),
        active_app="Explorer",
    )

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(dry_run=False, reflect_mode="turbo", coord_space="pixel", ui_tree_enabled=True, post_action_settle_ms=0),
    )
    rt = SkyDiveRuntime(
        cfg,
        llm=_RefLLM(),
        asr=MockASR(),
        executor=_RecordingExecutor(),
        history=HistoryStore(tmp_path / "runs", session_id="ref-resolve"),
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_sample_jpeg(1280, 720), width=1280, height=720, seq=seq),
    )
    # Monkeypatch UI snapshot capture to return our 4K snapshot
    async def _fake_snap() -> UIElementsSnapshot:
        return snap

    rt._capture_ui_tree_snapshot = _fake_snap  # type: ignore[method-assign]

    res = asyncio.run(rt.submit_text("点击任务栏 T3 Code", wait=True))
    assert res["status"] == "completed"

    # Step 1 emitted click @e99 -> STALE_REF error, NEVER reached executor!
    step1_actions = res["steps"][0]["actions"]
    assert step1_actions[0]["ok"] is False
    assert "STALE_REF" in (step1_actions[0]["error"] or "")

    # Step 2 emitted click @e1 -> resolved both projected pixel coords AND exact 4K display coords!
    click_cmds = [c for c in executed_cmds if c.verb == "click"]
    assert len(click_cmds) == 1
    assert click_cmds[0].args["ref"] == "e1"
    assert click_cmds[0].args["ref_label"] == "T3 Code"
    assert click_cmds[0].args["x"] == 352 and click_cmds[0].args["y"] == 706
    assert click_cmds[0].args["display_x"] == 1057.0 and click_cmds[0].args["display_y"] == 2118.0


def test_parse_ui_refs_from_text_roundtrip():
    txt = (
        'Active UI elements (app=Chrome, coords=pixel 1280x720, count=2):\n'
        '- @e1 button "发送" @(640,360)\n'
        '- @e2 textfield "输入" @(320,600) [focused]\n'
    )
    refs = parse_ui_refs_from_text(txt)
    assert set(refs.keys()) == {"e1", "e2"}
    assert refs["e1"].x == 640 and refs["e1"].y == 360 and refs["e1"].label == "发送"
    assert refs["e2"].focused is True and refs["e2"].role == "textfield"
