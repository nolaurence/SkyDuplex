"""Unit tests for runs/ auto-rotation, 0.0.2 WIP UIA/COM/ref hardening, modular frame/perception helpers, and brand/doc sync."""
from __future__ import annotations

import asyncio
import io
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest
from PIL import Image

from skydive_agent.actions import ui_tree as ui_tree_mod
from skydive_agent.actions.executor import MacOSExecutor
from skydive_agent.actions.parser import LineActionParser, parse_action_line
from skydive_agent.actions.ui_tree import (
    ResolvedUIElement,
    UIElementNode,
    UIElementsSnapshot,
    _clear_taskbar_cache,
    _in_visible_bounds,
    capture_active_ui_elements,
    project_ui_point,
)
from skydive_agent.actions.windows_executor import WindowsExecutor
from skydive_agent.agent.frame_utils import (
    format_resolution_note,
    sample_motion_frames,
    visual_diff_ratio,
)
from skydive_agent.agent.perception import (
    build_reflect_loop_note,
    build_step_latency_record,
    detect_action_cycle,
    format_step_latency_log,
    resolve_element_refs,
)
from skydive_agent.agent.prompts import build_system_prompt
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, ContextConfig, VADConfig, load_config
from skydive_agent.context.history_store import HistoryStore, prune_old_runs
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.llm.realtime_bridge import build_realtime_system_prompt
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _make_jpeg(w: int = 320, h: int = 180, color: tuple[int, int, int] = (30, 60, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _create_fake_run(runs_dir: Path, name: str, mtime: float) -> Path:
    d = runs_dir / name
    (d / "frames").mkdir(parents=True, exist_ok=True)
    hist = d / "history.txt"
    hist.write_text(f"=== SESSION {name} ===\n", encoding="utf-8")
    ev = d / "events.jsonl"
    ev.write_text('{"idx": 1, "kind": "user_input"}\n', encoding="utf-8")
    for p in (hist, ev, d / "frames", d):
        os.utime(p, (mtime, mtime))
    return d


# ---------------------------------------------------------------------------
# 1. runs/ auto-rotation & cleanup
# ---------------------------------------------------------------------------
def test_prune_old_runs_count_age_protection_and_safety(tmp_path: Path, monkeypatch) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    now = 1_800_000_000.0
    day = 86400.0

    # Create 5 archived sessions with staggered ages (1, 3, 6, 10, 20 days ago)
    _create_fake_run(runs_dir, "s_1d", now - 1 * day)
    _create_fake_run(runs_dir, "s_3d", now - 3 * day)
    _create_fake_run(runs_dir, "s_6d", now - 6 * day)
    _create_fake_run(runs_dir, "s_10d", now - 10 * day)
    _create_fake_run(runs_dir, "s_20d", now - 20 * day)
    _create_fake_run(runs_dir, "desktop", now - 30 * day)

    # Unrelated user directory inside runs_dir (no history.txt / events.jsonl / frames/) MUST NEVER be touched
    unrelated = runs_dir / "my_notes"
    unrelated.mkdir()
    (unrelated / "readme.txt").write_text("keep me", encoding="utf-8")

    # Disabled policy (0, 0) deletes nothing
    assert prune_old_runs(runs_dir, max_runs=0, max_age_days=0, now=now) == []

    # Age-only pruning (> 14 days): removes s_20d, protects desktop & unrelated
    removed_age = prune_old_runs(
        runs_dir,
        max_runs=0,
        max_age_days=14.0,
        keep_session_ids={"desktop"},
        now=now,
    )
    assert [p.name for p in removed_age] == ["s_20d"]
    assert (runs_dir / "desktop").is_dir()
    assert unrelated.is_dir()

    # Count-based pruning (max_runs=3, desktop protected -> keep desktop + 2 newest: s_1d, s_3d; delete s_6d, s_10d)
    removed_cnt = prune_old_runs(
        runs_dir,
        max_runs=3,
        max_age_days=0,
        keep_session_ids={"desktop"},
        now=now,
    )
    assert sorted(p.name for p in removed_cnt) == ["s_10d", "s_6d"]
    assert sorted(p.name for p in runs_dir.iterdir()) == ["desktop", "my_notes", "s_1d", "s_3d"]

    # OSError during rmtree (e.g. locked file on Windows) must be silently skipped
    _create_fake_run(runs_dir, "s_locked", now - 40 * day)
    import shutil as _shutil

    orig_rmtree = _shutil.rmtree

    def _flaky_rmtree(path: Path, *a: Any, **kw: Any) -> None:
        if Path(path).name == "s_locked":
            raise PermissionError("file in use")
        orig_rmtree(path, *a, **kw)

    monkeypatch.setattr(_shutil, "rmtree", _flaky_rmtree)
    removed_locked = prune_old_runs(runs_dir, max_runs=1, keep_session_ids={"desktop"}, now=now)
    assert all(p.name != "s_locked" for p in removed_locked)
    assert (runs_dir / "s_locked").is_dir()


def test_history_store_from_config_prunes_on_session_start_and_config_env(tmp_path: Path, monkeypatch) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    now = time.time()
    _create_fake_run(runs_dir, "desktop", now - 20 * 86400.0)
    _create_fake_run(runs_dir, "sc_old1", now - 5 * 3600.0)
    _create_fake_run(runs_dir, "sc_old2", now - 4 * 3600.0)
    _create_fake_run(runs_dir, "sc_old3", now - 3 * 3600.0)

    ctx_cfg = ContextConfig(
        runs_dir=str(runs_dir),
        runs_max_count=3,
        runs_max_age_days=14.0,
        persistent_desktop_memory=True,
        desktop_memory_id="desktop",
    )
    store = HistoryStore.from_config(ctx_cfg, session_id="sc_new")
    assert store.session_dir.is_dir()
    # Protected: desktop + sc_new (2 dirs) -> keep 1 newest historical dir (sc_old3), prune sc_old1 & sc_old2
    remaining = sorted(p.name for p in runs_dir.iterdir())
    assert remaining == ["desktop", "sc_new", "sc_old3"]

    # Verify config.toml defaults and SKYDIVE_RUNS_* env overrides
    repo_cfg = load_config(Path(__file__).resolve().parents[1] / "config.toml")
    assert repo_cfg.context.runs_max_count == 30
    assert repo_cfg.context.runs_max_age_days == 14
    assert repo_cfg.agent.coord_space == "pixel"

    monkeypatch.setenv("SKYDIVE_RUNS_MAX_COUNT", "12")
    monkeypatch.setenv("SKYDIVE_RUNS_MAX_AGE_DAYS", "7.5")
    env_cfg = load_config(Path(__file__).resolve().parents[1] / "config.toml")
    assert env_cfg.context.runs_max_count == 12
    assert env_cfg.context.runs_max_age_days == 7.5


# ---------------------------------------------------------------------------
# 2. Windows UIA COM CacheRequest, Taskbar, HiDPI, NaN & Cross-platform safety
# ---------------------------------------------------------------------------
def test_ui_tree_nan_inf_bounds_and_cross_platform_fallback(monkeypatch) -> None:
    bounds = (0.0, 0.0, 3840.0, 2160.0)
    assert _in_visible_bounds(float("nan"), 10.0, 50.0, 20.0, bounds) == (False, 0.0, 0.0)
    assert _in_visible_bounds(10.0, 10.0, float("inf"), 20.0, bounds) == (False, 0.0, 0.0)
    assert _in_visible_bounds(10.0, 10.0, 0.5, 20.0, bounds) == (False, 0.0, 0.0)
    assert project_ui_point(float("nan"), float("inf"), display_bounds=bounds, coord_space="pixel") == (0, 0)

    # Cross-platform safety: Windows target on Linux/macOS returns empty snapshot silently
    monkeypatch.setattr(ui_tree_mod.sys, "platform", "linux")
    snap_win_on_linux = capture_active_ui_elements(target="windows", max_nodes=40, timeout_ms=100)
    assert snap_win_on_linux.elements == []
    snap_mac_on_linux = capture_active_ui_elements(target="macos", max_nodes=40, timeout_ms=100)
    assert snap_mac_on_linux.elements == []


def test_windows_uia_cached_com_taskbar_dedup_cache_invalidation_and_com_cleanup(monkeypatch) -> None:
    _clear_taskbar_cache()
    com_events: list[str] = []

    class _FakeRect:
        def __init__(self, left: float, top: float, right: float, bottom: float) -> None:
            self.left, self.top, self.right, self.bottom = left, top, right, bottom

    class _FakeElementArray:
        def __init__(self, items: list[Any]) -> None:
            self._items = items
            self.Length = len(items)

        def GetElement(self, idx: int) -> Any:
            return self._items[idx]

    class _FakeCOMEl:
        def __init__(
            self,
            name: str,
            ctype: int,
            rect: _FakeRect,
            *,
            cls_name: str = "",
            offscreen: bool = False,
            enabled: bool = True,
            focused: bool = False,
            children: list[Any] | None = None,
        ) -> None:
            self.CachedName = name
            self.CachedClassName = cls_name
            self.CachedControlType = ctype
            self.CachedBoundingRectangle = rect
            self.CachedIsOffscreen = offscreen
            self.CachedIsEnabled = enabled
            self.CachedHasKeyboardFocus = focused
            self._children = children or []

        def FindAllBuildCache(self, scope: int, cond: Any, cr: Any) -> Any:
            return _FakeElementArray(self._children)

    walked_hwnds: list[int] = []
    tb_root = _FakeCOMEl(
        "Taskbar",
        50033,
        _FakeRect(0, 2080, 3840, 2160),
        cls_name="Shell_TrayWnd",
        children=[
            _FakeCOMEl("T3 Code - 1 running window\nTooltip line", 50000, _FakeRect(1020, 2080, 1096, 2160)),
        ],
    )
    fg_root = _FakeCOMEl(
        "Editor",
        50032,
        _FakeRect(0, 0, 3840, 2080),
        cls_name="Chrome_WidgetWin_1",
        children=[
            _FakeCOMEl("Save", 50000, _FakeRect(100, 100, 200, 140), focused=True),
            _FakeCOMEl("BrokenNaN", 50000, _FakeRect(float("nan"), 100, 200, 140)),
        ],
    )

    class _FakeUIA:
        def CreateCacheRequest(self) -> Any:
            return SimpleNamespace(AddProperty=lambda p: None, TreeScope=0)

        def CreateTrueCondition(self) -> Any:
            return object()

        def ElementFromHandleBuildCache(self, hwnd: int, cr: Any) -> Any:
            walked_hwnds.append(hwnd)
            if hwnd == 200:
                return tb_root
            if hwnd == 100:
                return fg_root
            return None

    class _FakeInit:
        def __init__(self, debug: bool = False) -> None:
            self.debug = debug

        def __enter__(self) -> _FakeInit:
            com_events.append("enter")
            return self

        def __exit__(self, *exc: Any) -> None:
            com_events.append("exit")
            raise RuntimeError("harmless COM teardown error")

    fake_auto = SimpleNamespace(
        __file__="fake_uia.py",
        UIAutomationInitializerInThread=_FakeInit,
        GetForegroundControl=lambda: None,
    )
    fg_state = {"fg": 100, "bounds": (0, 0, 3840, 2160)}

    fake_user32 = SimpleNamespace(
        FindWindowW=lambda cls, title: 200 if cls == "Shell_TrayWnd" else 0,
        GetForegroundWindow=lambda: fg_state["fg"],
    )
    monkeypatch.setattr(ui_tree_mod.sys, "platform", "win32")
    monkeypatch.setattr(ui_tree_mod, "get_windows_primary_bounds", lambda: fg_state["bounds"])
    monkeypatch.setattr(ui_tree_mod, "_get_windows_uia_com_client", lambda auto: _FakeUIA())
    monkeypatch.setattr(ui_tree_mod.ctypes, "windll", SimpleNamespace(user32=fake_user32), raising=False)
    monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)

    # 1. Foreground app (hwnd=100) + Taskbar (hwnd=200): both collected, NaN filtered, COM exit error swallowed
    snap1 = capture_active_ui_elements(target="windows", max_nodes=40, timeout_ms=200)
    assert com_events == ["enter", "exit"]
    assert [(e.role, e.label) for e in snap1.elements] == [
        ("button", "Save"),
        ("taskbar", "T3 Code - 1 running window"),
    ]
    assert snap1.elements[0].focused is True

    # 2. Foreground IS the taskbar (hwnd=200): must NOT walk Shell_TrayWnd twice!
    walked_hwnds.clear()
    fg_state["fg"] = 200
    snap2 = capture_active_ui_elements(target="windows", max_nodes=40, timeout_ms=200)
    assert walked_hwnds == []  # Taskbar cache hit + skipped duplicate fg walk!
    assert [(e.role, e.label) for e in snap2.elements] == [("taskbar", "T3 Code - 1 running window")]

    # 3. Display bounds change (DPI / resolution change): taskbar cache MUST invalidate!
    walked_hwnds.clear()
    fg_state["bounds"] = (0, 0, 1920, 1080)
    fg_state["fg"] = 100
    snap3 = capture_active_ui_elements(target="windows", max_nodes=40, timeout_ms=200)
    assert 200 in walked_hwnds  # Re-queried taskbar for new bounds instead of serving stale 4K cache
    assert all(e.role != "taskbar" for e in snap3.elements)  # 4K taskbar rect is outside 1080p bounds

    _clear_taskbar_cache()


# ---------------------------------------------------------------------------
# 3. @eN ref parsing, DSML blocks, Windows/macOS _cmd_pt, and stale-ref isolation
# ---------------------------------------------------------------------------
def test_parser_mouse_and_dsml_ref_variants() -> None:
    assert parse_action_line("mouse_down @e3").args == {"ref": "e3"}  # type: ignore[union-attr]
    assert parse_action_line("mouse_up [e4]").args == {"ref": "e4"}  # type: ignore[union-attr]

    p = LineActionParser()
    cmds = p.feed(
        '<|DSML|invoke name="click"><|DSML|parameter name="ref">@e2</|DSML|parameter>'
        '<|DSML|parameter name="button">right</|DSML|parameter></|DSML|invoke>\n'
        '<|DSML|invoke name="drag"><|DSML|parameter name="ref">@e1</|DSML|parameter>'
        '<|DSML|parameter name="ref2">@e5</|DSML|parameter></|DSML|invoke>\n'
        '<|DSML|invoke name="drag"><|DSML|parameter name="ref1">@e3</|DSML|parameter>'
        '<|DSML|parameter name="x2">400</|DSML|parameter><|DSML|parameter name="y2">300</|DSML|parameter></|DSML|invoke>\n'
    )
    assert len(cmds) == 3
    assert cmds[0].verb == "click" and cmds[0].args == {"ref": "e2", "button": "right"}
    assert cmds[1].verb == "drag" and cmds[1].args == {"ref": "e1", "ref2": "e5"}
    assert cmds[2].verb == "drag" and cmds[2].args == {"ref": "e3", "x2": 400, "y2": 300}


def test_windows_and_macos_executors_honor_exact_display_coords(monkeypatch) -> None:
    # WindowsExecutor: display_x/display_y bypasses screenshot scaling and clamps to primary bounds
    from skydive_agent.actions import windows_executor as win_mod

    moved_to: list[tuple[int, int]] = []
    monkeypatch.setattr(win_mod, "get_windows_primary_bounds", lambda: (0, 0, 3840, 2160))
    monkeypatch.setattr(win_mod, "check_windows_uipi_target", lambda tx=None, ty=None: (True, ""))
    w_ex = WindowsExecutor(app_open_wait_ms=0, coord_space="pixel")
    monkeypatch.setattr(w_ex, "_move_abs", lambda x, y: moved_to.append((x, y)))
    monkeypatch.setattr(w_ex, "_send_inputs", lambda inputs: None)
    monkeypatch.setattr(w_ex, "_mouse_input", lambda *a, **kw: object())

    frame = ScreenFrame(jpeg_bytes=_make_jpeg(1280, 720), width=1280, height=720, seq=1)
    cmd_exact = ActionCommand(
        verb="click",
        args={"x": 352, "y": 706, "display_x": 1057.4, "display_y": 2118.2, "ref": "e1"},
        raw="click @e1",
    )
    w_ex._exec_win32_sync(cmd_exact, frame)
    assert moved_to == [(1057, 2118)]

    # Out-of-bounds display_x/y clamps cleanly within [0, 3839] x [0, 2159]
    moved_to.clear()
    cmd_clamp = ActionCommand(
        verb="move",
        args={"x": 0, "y": 0, "display_x": 9999.0, "display_y": -50.0},
        raw="move @e2",
    )
    w_ex._exec_win32_sync(cmd_clamp, frame)
    assert moved_to == [(3839, 0)]

    # MacOSExecutor: mouse_down / mouse_up / click / drag honor display_x/display_y
    from skydive_agent.actions import executor as mac_mod

    posted: list[tuple[int, float, float]] = []

    class _FakeQuartz:
        kCGEventMouseMoved = 1
        kCGEventLeftMouseDown = 2
        kCGEventLeftMouseUp = 3
        kCGEventLeftMouseDragged = 4
        kCGMouseButtonLeft = 0
        kCGEventSourceUserData = 0
        kCGMouseEventClickState = 1
        kCGHIDEventTap = 0

        @staticmethod
        def CGEventCreateMouseEvent(_src: Any, ev_type: int, pt: tuple[float, float], _btn: int) -> Any:
            return (ev_type, pt[0], pt[1])

        @staticmethod
        def CGEventSetIntegerValueField(_ev: Any, _field: int, _val: int) -> None:
            return None

        @staticmethod
        def CGEventPost(_tap: int, ev: Any) -> None:
            posted.append(ev)

    monkeypatch.setitem(sys.modules, "Quartz", _FakeQuartz)
    monkeypatch.setattr(mac_mod, "get_macos_logical_bounds", lambda: (0.0, 0.0, 1440.0, 900.0))
    m_ex = MacOSExecutor(app_open_wait_ms=0, coord_space="pixel")
    m_ex._exec_quartz_sync("mouse_down", {"x": 100, "y": 100, "display_x": 725.5, "display_y": 412.5}, frame)
    m_ex._exec_quartz_sync("mouse_up", {"x": 100, "y": 100, "display_x": 725.5, "display_y": 412.5}, frame)
    assert posted[0] == (1, 725.5, 412.5)
    assert posted[-1] == (3, 725.5, 412.5)


def test_runtime_clears_active_ui_refs_across_tasks_and_partial_watch(tmp_path: Path) -> None:
    class _DoneLLM:
        last_usage: dict[str, Any] = {}
        last_ttft_ms: float | None = 3.0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            yield "click @e1\n"

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

        async def aclose(self) -> None:
            return None

    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        context=ContextConfig(runs_dir=str(tmp_path / "runs"), persistent_desktop_memory=False),
        agent=AgentConfig(dry_run=True, reflect_mode="turbo", ui_tree_enabled=True, early_action_on_partial=True),
    )
    rt = SkyDiveRuntime(
        cfg,
        llm=_DoneLLM(),
        asr=MockASR(),
        history=HistoryStore(tmp_path / "runs", session_id="ref-clear"),
        frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_make_jpeg(), width=320, height=180, seq=seq),
    )
    # Seed a stale ref from an earlier turn; early_partial MUST clear it and fail closed with STALE_REF!
    rt._active_ui_refs = {
        "e1": ResolvedUIElement(ref="e1", role="button", label="Old", x=10, y=10, cx=10.0, cy=10.0, snapshot_id="s1")
    }
    res = asyncio.run(rt.submit_partial_speech("帮我点一下", wait=True, allow_instant_match=False))
    assert res["status"] == "early_noop"
    assert "STALE_REF" in (res["steps"][0]["actions"][0]["error"] or "")
    assert rt._active_ui_refs == {}


# ---------------------------------------------------------------------------
# 4. Extracted perception & frame_utils helpers + brand/docs sync
# ---------------------------------------------------------------------------
def test_extracted_perception_and_frame_utils_helpers() -> None:
    refs = {
        "e1": ResolvedUIElement(ref="e1", role="button", label="OK", x=100, y=200, cx=300.0, cy=600.0, snapshot_id="s1"),
        "e2": ResolvedUIElement(ref="e2", role="textfield", label="Box", x=400, y=500, cx=1200.0, cy=1500.0, snapshot_id="s1"),
    }
    cmd_drag = ActionCommand(verb="drag", args={"ref": "e1", "ref2": "e2"}, raw="drag @e1 @e2")
    resolved, err = resolve_element_refs(cmd_drag, refs)
    assert err is None and resolved is not None
    assert resolved.args["x1"] == 100 and resolved.args["y1"] == 200
    assert resolved.args["x2"] == 400 and resolved.args["y2"] == 500
    assert resolved.args["display_x1"] == 300.0 and resolved.args["display_y2"] == 1500.0

    bad_cmd, bad_err = resolve_element_refs(
        ActionCommand(verb="drag", args={"ref": "e1", "ref2": "e99"}, raw="drag @e1 @e99"),
        refs,
    )
    assert bad_cmd is None and bad_err and "STALE_REF" in bad_err

    assert detect_action_cycle(["a", "a"]) == 1
    assert detect_action_cycle(["a", "b", "a", "b"]) == 2
    assert detect_action_cycle(["a", "b", "c", "a", "b", "c"]) == 3
    assert detect_action_cycle(["a", "b", "c"]) == 0
    assert "2-step repeating loop" in build_reflect_loop_note(
        cycle_len=2, recent_signatures=["a", "b", "a", "b"], consecutive_waits=0, fast_gave_up_noop=False
    )

    f = ScreenFrame(jpeg_bytes=_make_jpeg(1280, 720), width=1280, height=720, seq=1)
    assert "1280x720 pixels" in format_resolution_note(f, coord_space="pixel")
    assert "normalized 0..1000" in format_resolution_note(f, coord_space="1000")

    f2 = ScreenFrame(jpeg_bytes=_make_jpeg(1280, 720, (220, 220, 220)), width=1280, height=720, seq=2)
    assert visual_diff_ratio(f.jpeg_bytes, f.jpeg_bytes) == 0.0
    assert visual_diff_ratio(f.jpeg_bytes, f2.jpeg_bytes) > 0.5
    primary, extras = sample_motion_frames([f, f2], max_frames=5)
    assert primary is not None and len(extras) == 1 and extras[-1].width == 1280

    lat = build_step_latency_record(
        step=1,
        ttft_ms=120.4,
        decode_ms=45.2,
        step_results=[ActionResult(command=ActionCommand(verb="click", args={}, raw="click @e1"), ok=True, elapsed_ms=12.0)],
        settle_ms=60.0,
        capture_ms=30.0,
        total_step_ms=270.0,
        fast_usage={"prompt_tokens": 1000, "prompt_cache_hit_tokens": 800},
    )
    assert lat["cached_tokens"] == 800 and lat["prompt_tokens"] == 1000
    log_line = format_step_latency_log(lat, "click @e1")
    assert "[LATENCY] step=1" in log_line and "cache=800/1000" in log_line


def test_branding_and_readme_coord_space_consistency() -> None:
    prompt = build_system_prompt("windows")
    assert "You are SkyDuplex" in prompt
    assert "MiniSkydive" not in prompt
    assert "exact screenshot pixel coordinates" in prompt

    rt_prompt = build_realtime_system_prompt()
    assert "You are SkyDuplex" in rt_prompt and "MiniSkydive" not in rt_prompt

    repo_root = Path(__file__).resolve().parents[1]
    for doc_name in ("README.md", "README.zh-CN.md"):
        content = (repo_root / doc_name).read_text(encoding="utf-8")
        assert 'coord_space = "pixel"' in content
        assert 'coord_space = "1000"' not in content
        assert "runs_max_count" in content
