"""End-to-end tests for P0/P1/P2 roadmap upgrades:
- /v1/config bidirectional sync for screenshot_mode / ops_group_enabled / planner_prewarm_enabled
- ops_group with @eN refs and STALE_REF fail-closed protection
- Persistent stdio MCP session pool, Streamable HTTP MCP, System 2 mcp_call loop, and kind="mcp" delegation
- Offline runs/ diagnostics ops_group & screenshot=auto metrics + /v1/diagnostics/runs & /replay endpoints
- Upstream fixes: rescue role alternation, Kimi/DeepSeek payloads, FrameRetentionPolicy, midnight recall,
  mic enqueue_audio_chunk QueueFull guard, WS ASR empty final retraction, Korean/kana filler check
- SQLite auto profile extraction + System 2 dual-memory recall integration
- CUA A/B Benchmark harness & CLI
"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import textwrap
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.api.session_audio import is_voice_filler
from skydive_agent.audio.asr import WebSocketStreamingASR
from skydive_agent.audio.mic import enqueue_audio_chunk
from skydive_agent.config import ASRConfig, AppConfig, LLMConfig
from skydive_agent.context.history_store import FrameRetentionPolicy, HistoryStore
from skydive_agent.context.sqlite_memory import ForegroundMemoryStore, extract_profile_facts
from skydive_agent.diagnostics.benchmark import (
    compare_run_dirs,
    format_benchmark_report_text,
    run_cua_benchmark,
    write_benchmark_html,
)
from skydive_agent.diagnostics.cli import main as diag_cli_main
from skydive_agent.diagnostics.loader import load_run
from skydive_agent.llm.client import (
    LLMCallResult,
    UnifiedDualModeLLM,
    _is_temperature_rejection,
    _with_rescue_instruction,
)
from skydive_agent.sidecar.tool_bridge import (
    ExternalToolBridge,
    McpServerConfig,
    parse_mcp_directive,
)
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _make_frame(seq: int = 1) -> ScreenFrame:
    im = Image.new("RGB", (640, 360), (20, 30, 40))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=55)
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=640, height=360, seq=seq)


class _ScriptedLLM:
    def __init__(self, fast_replies: list[str], reflect_replies: list[str] | None = None) -> None:
        self._fast = list(fast_replies)
        self._reflect = list(
            reflect_replies or ['{"task_completed": true, "should_continue": false, "next_action_plan": ""}']
        )
        self.fast_calls: list[list[dict[str, Any]]] = []
        self.reflect_calls: list[list[dict[str, Any]]] = []
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 10.0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_calls.append(messages)
        reply = self._fast.pop(0) if self._fast else 'done "ok"'
        yield reply + "\n"

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls.append(messages)
        reply = self._reflect.pop(0) if self._reflect else '{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
        return LLMCallResult(content=reply, elapsed_ms=8.0)

    async def aclose(self) -> None:
        pass


class _RecordingExecutor:
    def __init__(self) -> None:
        self.executed: list[ActionCommand] = []

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.executed.append(cmd)
        return ActionResult(command=cmd, ok=True, elapsed_ms=2.0)


def test_config_endpoint_bidirectional_sync_and_diagnostics_replay(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    app = create_app(cfg)

    with TestClient(app) as client:
        # Update new P0-3 fields via HTTP /v1/config
        r_upd = client.post(
            "/v1/config",
            json={
                "screenshot_mode": "auto",
                "ops_group_enabled": False,
                "planner_prewarm_enabled": False,
            },
        )
        assert r_upd.status_code == 200
        agent_cfg = r_upd.json()["agent"]
        assert agent_cfg["screenshot_mode"] == "auto"
        assert agent_cfg["ops_group_enabled"] is False
        assert agent_cfg["planner_prewarm_enabled"] is False

        # Diagnostics runs listing & one-click HTML replay generation
        r_runs = client.get("/v1/diagnostics/runs")
        assert r_runs.status_code == 200
        assert len(r_runs.json()["runs"]) >= 1

        r_rep = client.post("/v1/diagnostics/replay", json={})
        assert r_rep.status_code == 200
        payload = r_rep.json()
        assert payload["ok"] is True
        assert Path(payload["reportPath"]).is_file()

        r_html = client.get(payload["reportUrl"])
        assert r_html.status_code == 200
        assert "<!doctype html>" in r_html.text.lower() or "<html" in r_html.text.lower()


def test_ops_group_resolves_ui_refs_and_fails_closed_on_stale_ref(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "runs")
        cfg.agent.dry_run = False
        cfg.agent.reflect_mode = "turbo"
        cfg.agent.screenshot_mode = "auto"
        cfg.agent.post_action_settle_ms = 0

        ui_text = "\n".join(
            [
                "Active UI elements (app=Form, coords=pixel 640x360, count=6; prefer `@eN`):",
                '- @e1 textfield "Name" @(120,80) [focused]',
                '- @e2 button "Submit" @(300,200)',
                '- @e3 button "Cancel" @(400,200)',
                '- @e4 link "Help" @(500,40)',
                '- @e5 checkbox "Agree" @(120,150)',
                '- @e6 tab "Main" @(60,30)',
            ]
        )
        llm = _ScriptedLLM(
            [
                'ops_group click @e1 ; type "Alice" ; click @e99 ; click @e2',
                'done "done"',
            ]
        )
        rec = _RecordingExecutor()
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,  # type: ignore[arg-type]
            executor=rec,  # type: ignore[arg-type]
            frame_provider=_make_frame,
            ui_tree_provider=lambda _fr: ui_text,
        )
        await rt.submit_text("填写表单", wait=True)
        # @e1 resolved to (120, 80), type ran, then @e99 hit STALE_REF and halted the rest of the group (@e2 skipped!)
        assert [c.verb for c in rec.executed[:2]] == ["click", "type"]
        assert rec.executed[0].args["x"] == 120
        assert rec.executed[0].args["y"] == 80
        assert len([c for c in rec.executed if c.verb == "click"]) == 1

        # Verify diagnostics loader detects ops_group & screenshot_omitted_steps
        loaded = load_run(rt.history.session_dir)
        assert loaded.summary is not None
        assert loaded.summary.ops_group_count >= 1
        assert loaded.summary.ops_group_substeps >= 3
        assert loaded.summary.screenshot_omitted_steps >= 1
        await rt.aclose()

    asyncio.run(_run())


def test_persistent_mcp_stdio_pool_and_reflector_mcp_tool_loop(tmp_path: Path) -> None:
    # Tiny real stdio JSON-RPC MCP server script returning its own PID so we can assert connection pooling!
    mcp_script = tmp_path / "echo_mcp.py"
    mcp_script.write_text(
        textwrap.dedent(
            """\
            import json, os, sys
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                req = json.loads(line)
                rid = req.get("id")
                method = req.get("method")
                if rid is None:
                    continue
                if method == "initialize":
                    res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "echo"}}
                elif method == "tools/list":
                    res = {"tools": [{"name": "ping", "description": "return pid & echo"}]}
                elif method == "tools/call":
                    args = (req.get("params") or {}).get("arguments") or {}
                    res = {"content": [{"type": "text", "text": f"pid={os.getpid()} msg={args.get('msg', '')}"}]}
                else:
                    res = {}
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\\n")
                sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )

    assert parse_mcp_directive("mcp_list") == {"action": "list", "server": None}
    assert parse_mcp_directive('mcp_call demo.ping {"msg": "hi"}') == {
        "action": "call",
        "server": "demo",
        "tool": "ping",
        "arguments": {"msg": "hi"},
    }

    async def _run() -> None:
        bridge = ExternalToolBridge(config_path=tmp_path / "mcp.json")
        bridge.upsert_mcp_server(
            McpServerConfig(name="demo", command=sys.executable, args=[str(mcp_script)], description="echo server")
        )
        try:
            tools = await bridge.list_mcp_tools("demo")
            assert tools and tools[0]["name"] == "ping"
            r1 = await bridge.call_mcp_tool("demo", "ping", {"msg": "one"})
            r2 = await bridge.call_mcp_tool("demo", "ping", {"msg": "two"})
            t1 = r1["content"][0]["text"]
            t2 = r2["content"][0]["text"]
            # Same PID proves persistent stdio pooling (no cold restart between calls!)
            assert t1.split()[0] == t2.split()[0]
            assert "msg=one" in t1 and "msg=two" in t2

            # System 2 reflect loop calling mcp_call automatically
            cfg = AppConfig()
            cfg.context.runs_dir = str(tmp_path / "runs_mcp")
            cfg.agent.dry_run = False
            cfg.agent.reflect_mode = "always"
            cfg.agent.post_action_settle_ms = 0
            llm = _ScriptedLLM(
                fast_replies=['escalate "use mcp"'],
                reflect_replies=[
                    '{"task_completed": false, "should_continue": true, "next_action_plan": "mcp_call demo.ping {\\"msg\\": \\"from_reflect\\"}"}',
                    '{"task_completed": true, "should_continue": false, "next_action_plan": "say \\"MCP done\\""}',
                ],
            )
            rt = SkyDiveRuntime(
                cfg,
                llm=llm,  # type: ignore[arg-type]
                executor=_RecordingExecutor(),  # type: ignore[arg-type]
                frame_provider=_make_frame,
                tool_bridge=bridge,
            )
            res = await rt.submit_text("测试 MCP 反思调用", wait=True)
            assert res["status"] == "completed"
            assert len(llm.reflect_calls) == 2
            assert any("msg=from_reflect" in str(m.get("content", "")) for m in llm.reflect_calls[1])
            await rt.aclose()
        finally:
            await bridge.aclose()

    asyncio.run(_run())


def test_upstream_ported_fixes_llm_history_and_audio(tmp_path: Path) -> None:
    # 1. Rescue instruction avoids consecutive user/user messages
    orig = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]
    rescued = _with_rescue_instruction(orig, "output JSON")
    assert len(rescued) == 2
    assert rescued[-1]["role"] == "user"
    assert "goal" in rescued[-1]["content"] and "output JSON" in rescued[-1]["content"]
    assert orig[-1]["content"] == "goal"  # caller list not mutated

    # 2. Kimi & official DeepSeek payload builders + temperature rejection detection
    assert _is_temperature_rejection(400, "invalid temperature: only 1 is allowed") is True
    kimi_llm = UnifiedDualModeLLM(LLMConfig(base_url="https://api.kimi.com/v1", model="kimi-k2.5"))
    kp = kimi_llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    assert "temperature" not in kp and kp["reasoning_effort"] == "none"

    ds_llm = UnifiedDualModeLLM(
        LLMConfig(base_url="https://api.deepseek.com/v1", model="deepseek-chat", reflect_reasoning_effort="none")
    )
    dp_fast = ds_llm.build_fast_action_payload([{"role": "user", "content": "hi"}])
    dp_ref = ds_llm.build_low_reflect_payload([{"role": "user", "content": "hi"}])
    assert dp_fast["thinking"] == {"type": "disabled"}
    assert dp_ref["thinking"] == {"type": "disabled"}
    assert asyncio.run(ds_llm.prefill_cache([{"role": "user", "content": "hi"}])) == 0.0

    # 3. FrameRetentionPolicy 7x24 pruning
    policy = FrameRetentionPolicy(max_files=5, max_bytes=0, max_age_s=0.0, min_keep=2)
    hs = HistoryStore(tmp_path / "ret_runs", session_id="s_ret", frame_retention=policy)
    for i in range(1, 10):
        hs.save_frame(_make_frame(i), label="step")
    kept_files = list(hs.frames_dir.glob("seq_*.jpg"))
    assert 2 <= len(kept_files) <= 5

    # 4. Clock-only midnight recall across date boundary
    hs_mid = HistoryStore(tmp_path / "mid_runs", session_id="s_mid")
    t_late = datetime(2026, 12, 29, 23, 55, 0).timestamp()
    t_early = datetime(2026, 12, 30, 0, 5, 0).timestamp()
    hs_mid.log_user_input("midnight-before", source="text", ts=t_late)
    hs_mid.log_user_input("midnight-after", source="text", ts=t_early)
    recalled = hs_mid.recall_window("23:50:00", "00:10:00")
    joined = "\n".join(recalled.lines)
    assert "midnight-before" in joined and "midnight-after" in joined

    # 5. Mic enqueue_audio_chunk never raises QueueFull
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
    enqueue_audio_chunk(q, b"a")
    enqueue_audio_chunk(q, b"b")  # dropped silently without raising
    assert q.qsize() == 1

    # 6. Korean and kana-only speech not dropped as filler
    assert is_voice_filler("스크린샷") is False
    assert is_voice_filler("ひらいて") is False
    assert is_voice_filler("음") is True

    # 7. WebSocketStreamingASR retracts partial on empty final
    class _FakeWS:
        def __init__(self, msgs: list[str]) -> None:
            self._msgs = list(msgs)
        async def send(self, _data: Any) -> None:
            pass
        async def close(self) -> None:
            pass
        def __aiter__(self):
            return self
        async def __anext__(self) -> str:
            if not self._msgs:
                raise StopAsyncIteration
            return self._msgs.pop(0)

    async def _fake_connect(_url: str, _headers: dict[str, str]):
        return _FakeWS([json.dumps({"partial": "noise"}), json.dumps({"is_final": True, "text": ""})])

    ws_asr = WebSocketStreamingASR(ASRConfig(mode="ws"), connect=_fake_connect)
    ev = asyncio.run(ws_asr.transcribe(b"\x00" * 3200, 16000))
    assert ev.text == ""


def test_sqlite_auto_profile_extraction_and_dual_memory_recall(tmp_path: Path) -> None:
    facts = extract_profile_facts("我平时用 Chrome，项目目录是 F:\\projects\\SkyDuplex，回复尽量简短")
    assert facts["preferred_browser"] == "Chrome"
    assert facts["workspace_dir"] == "F:\\projects\\SkyDuplex"
    assert facts["reply_style"] == "concise"

    store = ForegroundMemoryStore(tmp_path / "mem.sqlite3")
    try:
        store.record_turn("s1", "user", "我常用 Cursor 写代码，平时用 Edge 浏览器")
        store.record_receipt("s1", "t1", "导出财务报表", "completed", "已保存到桌面")
        prof = store.get_profile()
        assert prof["preferred_editor"] == "Cursor"
        assert prof["preferred_browser"] == "Edge"

        ctx = store.build_planner_memory_context("财务报表")
        assert "preferred_editor=Cursor" in ctx
        assert "导出财务报表" in ctx

        # Verify SkyDiveRuntime injects SQLite memory into startup digest & recall_history
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "dual_runs")
        cfg.context.persistent_desktop_memory = False
        cfg.context.restore_recent_memory = True
        cfg.agent.dry_run = False
        cfg.agent.reflect_mode = "always"
        cfg.agent.post_action_settle_ms = 0

        llm = _ScriptedLLM(
            fast_replies=['escalate "check memory"'],
            reflect_replies=[
                '{"task_completed": false, "should_continue": true, "next_action_plan": "recall_history \\"财务报表\\""}',
                '{"task_completed": true, "should_continue": false, "next_action_plan": ""}',
            ],
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,  # type: ignore[arg-type]
            executor=_RecordingExecutor(),  # type: ignore[arg-type]
            frame_provider=_make_frame,
            memory_store=store,
        )
        # Startup digest includes SQLite user profile
        msgs_init = rt.memory.messages()
        assert any("preferred_editor=Cursor" in str(m.get("content", "")) for m in msgs_init)

        res = asyncio.run(rt.submit_text("查一下之前的财务报表", wait=True))
        assert res["status"] == "completed"
        assert len(llm.reflect_calls) == 2
        assert any("PERSISTENT SQLITE MEMORY" in str(m.get("content", "")) for m in llm.reflect_calls[1])
        asyncio.run(rt.aclose())
    finally:
        store.close()


def test_cua_benchmark_harness_and_cli(tmp_path: Path) -> None:
    report = run_cua_benchmark()
    assert len(report.presets) == 2
    base, opt = report.presets[0], report.presets[1]
    assert base.pass_rate == 1.0 and opt.pass_rate == 1.0
    assert opt.total_vlm_calls < base.total_vlm_calls
    assert opt.total_screenshots_sent < base.total_screenshots_sent
    assert opt.total_ref_actions > 0
    assert opt.total_ops_groups >= 3
    assert report.deltas["vlmCallReductionRate"] > 0.3

    txt = format_benchmark_report_text(report)
    assert "baseline" in txt and "optimized" in txt

    html_out = write_benchmark_html(report, tmp_path / "bench.html")
    assert html_out.is_file() and "SkyDuplex CUA A/B" in html_out.read_text(encoding="utf-8")

    # CLI subcommand smoke test
    json_out = tmp_path / "bench.json"
    rc = diag_cli_main(["benchmark", "--json", str(json_out), "-o", str(tmp_path / "cli_bench.html")])
    assert rc == 0
    assert json_out.is_file() and (tmp_path / "cli_bench.html").is_file()

    # compare_run_dirs smoke test
    h1 = HistoryStore(tmp_path / "cmp", session_id="run_a")
    h2 = HistoryStore(tmp_path / "cmp", session_id="run_b")
    h1.log_user_input("hello", source="text")
    h2.log_user_input("hello", source="text")
    diff = compare_run_dirs(h1.session_dir, h2.session_dir)
    assert diff["runA"] == "run_a" and diff["runB"] == "run_b"
