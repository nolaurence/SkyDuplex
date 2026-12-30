"""Comprehensive tests for P0/P1/P2 architecture upgrades inspired by CPM-o-Desktop."""
from __future__ import annotations

import asyncio
import hashlib
import io
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.actions.ui_tree import UIElementNode, UIElementsSnapshot
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.config import AppConfig
from skydive_agent.context.sqlite_memory import ForegroundMemoryStore
from skydive_agent.models.llama_omni_runner import (
    discover_local_o55_dir,
    locate_gguf_artifacts,
    verify_file_sha256,
    verify_gguf_header,
)
from skydive_agent.models.local_models import LOCAL_OMNI_CATALOG
from skydive_agent.sidecar.bus import AgentBus, TaskLedger
from skydive_agent.sidecar.safety import (
    ApprovalGate,
    SpeechPreferenceState,
    assess_intent_risk,
    parse_speech_preference,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.sidecar.telemetry import LatencyTracker
from skydive_agent.sidecar.tool_bridge import ExternalToolBridge, McpServerConfig
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _make_frame(seq: int = 1) -> ScreenFrame:
    im = Image.new("RGB", (640, 360), (20, 30, 40))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=60)
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=640, height=360, seq=seq)


class _ScriptedLLM:
    def __init__(self, fast_replies: list[str], reflect_reply: str = '{"task_completed": true, "should_continue": false, "next_action_plan": ""}') -> None:
        self._fast = list(fast_replies)
        self._reflect = reflect_reply
        self.fast_calls: list[list[dict[str, Any]]] = []
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 12.5

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_calls.append(messages)
        reply = self._fast.pop(0) if self._fast else 'done "ok"'
        yield reply + "\n"

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content=self._reflect, elapsed_ms=10.0)

    async def aclose(self) -> None:
        pass


class _RecordingExecutor:
    def __init__(self, *, fail_verb: str | None = None) -> None:
        self.executed: list[ActionCommand] = []
        self._fail_verb = fail_verb

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        self.executed.append(cmd)
        if self._fail_verb and cmd.verb == self._fail_verb:
            return ActionResult(command=cmd, ok=False, error="injected_failure", elapsed_ms=2.0)
        return ActionResult(command=cmd, ok=True, elapsed_ms=3.5)


def test_agent_bus_priority_loop_guard_and_ledger() -> None:
    async def _run() -> None:
        bus = AgentBus()
        seen_hi: list[str] = []
        seen_all: list[str] = []

        unsub = bus.subscribe("task.delegated", lambda m: seen_hi.append(m.id), subscriber="planner", min_priority=5)
        bus.subscribe("*", lambda m: seen_all.append(m.topic), subscriber="audit")

        r1 = await bus.publish("task.delegated", {"goal": "low"}, priority=1, source="fg")
        assert r1["verdict"] == "delivered"
        assert seen_hi == []
        assert seen_all == ["task.delegated"]

        r2 = await bus.publish("task.delegated", {"goal": "high"}, priority=8, source="fg")
        assert len(seen_hi) == 1
        assert "planner" in r2["deliveredTo"]

        r3 = await bus.publish("task.delegated", {"goal": "loop"}, hop=6, max_hop=6, source="fg")
        assert r3["verdict"] == "dropped_max_hop"

        unsub()
        topo = bus.topology_snapshot()
        assert topo["droppedMaxHop"] == 1
        assert any(t["topic"] == "task.delegated" for t in topo["topics"])

        ledger = TaskLedger()
        rec = ledger.create("打开微信", task_id="t_1", kind="cua", trace_id="tr_1", origin_call_id="call_old")
        assert rec.task_id == "t_1"
        ledger.update("t_1", status="running", inc_step=True)
        assert len(ledger.active_tasks()) == 1
        assert ledger.get("t_1").steps == 1

    asyncio.run(_run())


def test_sqlite_foreground_memory_search_and_handoff(tmp_path: Path) -> None:
    store = ForegroundMemoryStore(tmp_path / "fg_mem.sqlite3")
    try:
        store.set_profile("preferred_browser", "Chrome")
        for i in range(10):
            store.record_turn("s1", "user" if i % 2 == 0 else "assistant", f"帮我整理项目周报第 {i} 条 sk-secret1234567890")
        store.record_receipt("s1", "task_99", "整理项目周报", "completed", "已整理完成并保存周报")

        stats = store.stats()
        assert stats["turns"] == 10
        assert stats["summaries"] >= 1
        assert stats["receipts"] == 1

        hits = store.search("周报")
        assert len(hits) >= 1
        assert "[REDACTED]" in hits[0]["text"] or "周报" in hits[0]["text"]

        handoff = store.build_handoff_payload(
            session_id="s1",
            active_tasks=[{"taskId": "task_live", "status": "running", "goal": "编译项目", "summary": "进行中"}],
        )
        assert "Chrome" in handoff["handoffPrompt"]
        assert "task_live" in handoff["handoffPrompt"]
        assert "sk-secret1234567890" not in handoff["handoffPrompt"]
    finally:
        store.close()


def test_tiered_approval_gate_and_speech_preferences() -> None:
    async def _run() -> None:
        gate = ApprovalGate(default_timeout_s=5.0)
        sent: list[dict[str, Any]] = []

        async def _emit(payload: dict[str, Any]) -> None:
            sent.append(payload)

        risk = assess_intent_risk("删除旧日志文件")
        assert risk.requires_confirm and risk.category == "delete"

        # 1) First request resolved as allow_session
        task1 = asyncio.create_task(
            gate.request_approval(
                action=risk.action,
                description=risk.description,
                risk_level=risk.level,
                category=risk.category,
                emit_request=_emit,
            )
        )
        await asyncio.sleep(0.02)
        assert len(sent) == 1
        gate.resolve(sent[0]["confirmId"], True, decision="allow_session")
        ok1, reason1 = await task1
        assert ok1 is True and reason1 == "approved_session"
        assert "delete" in gate.list_session_grants()

        # 2) Second request of same category auto-approves without emitting prompt
        ok2, reason2 = await gate.request_approval(
            action="rm tmp",
            description="删除临时文件",
            risk_level="high",
            category="delete",
            emit_request=_emit,
        )
        assert ok2 is True and reason2 == "session_allowed"
        assert len(sent) == 1

        gate.reset_session_grants()
        assert gate.list_session_grants() == []

    asyncio.run(_run())

    assert parse_speech_preference("先别说话") == ("quiet", 300.0)
    assert parse_speech_preference("完成时告诉我") == ("announce_on_finish", None)
    assert parse_speech_preference("恢复默认") == ("default", None)

    pref = SpeechPreferenceState(mode="announce_on_finish")
    assert pref.should_speak(event_kind="step") is False
    assert pref.should_speak(event_kind="completed") is True


def test_ui_tree_search_ranking_and_density() -> None:
    snap = UIElementsSnapshot(
        elements=[
            UIElementNode("button", "文件", 50, 20, 40, 24),
            UIElementNode("button", "编辑", 110, 20, 40, 24),
            UIElementNode("textfield", "搜索", 300, 60, 200, 30, focused=True),
            UIElementNode("link", "财务季度报表 PDF", 400, 200, 180, 26),
            UIElementNode("button", "设置", 900, 20, 40, 24),
            UIElementNode("button", "导出", 820, 20, 40, 24),
        ],
        display_bounds=(0.0, 0.0, 1000.0, 1000.0),
        active_app="Finder",
    )
    assert snap.is_dense_enough() is True
    summary = snap.format_summary(query="打开季度报表")
    lines = summary.splitlines()
    assert "matches=1" in lines[0]
    assert "财务季度报表 PDF" in lines[1]
    assert "[match]" in lines[1]


def test_ops_group_parsing_and_runtime_execution_and_screenshot_auto(tmp_path: Path) -> None:
    cmd = parse_action_line('ops_group click 200 300 ; type "hello" ; press enter')
    assert cmd is not None
    assert cmd.verb == "ops_group"
    assert len(cmd.args["steps"]) == 3
    assert cmd.args["steps"][0]["verb"] == "click"
    assert cmd.args["steps"][1]["verb"] == "type"
    assert cmd.args["steps"][2]["verb"] == "press"

    async def _run() -> None:
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "runs")
        cfg.agent.dry_run = False
        cfg.agent.reflect_mode = "turbo"
        cfg.agent.screenshot_mode = "auto"
        cfg.agent.post_action_settle_ms = 0

        dense_ui = "\n".join(
            [
                "Active UI elements (app=Test, coords=0..1000, count=6):",
                '- button "A" @(100,100)',
                '- button "B" @(200,100)',
                '- button "C" @(300,100)',
                '- textfield "Input" @(400,100) [focused]',
                '- button "Submit" @(500,100)',
                '- link "Docs" @(600,100)',
            ]
        )
        llm = _ScriptedLLM(
            [
                'ops_group click 400 100 ; type "abc"',
                'done "filled"',
            ]
        )
        exec_rec = _RecordingExecutor()
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,  # type: ignore[arg-type]
            executor=exec_rec,  # type: ignore[arg-type]
            frame_provider=lambda seq: _make_frame(seq),
            ui_tree_provider=lambda _fr: dense_ui,
        )
        res = await rt.submit_text("填写表单", wait=True)
        assert res["status"] == "completed"
        assert [c.verb for c in exec_rec.executed[:2]] == ["click", "type"]
        # Step 2 should omit screenshot under screenshot_mode="auto" because dense AX/UIA elements exist
        assert len(llm.fast_calls) >= 2
        step2_user = llm.fast_calls[1][-1]
        assert isinstance(step2_user["content"], str)
        assert "screenshot=auto" in step2_user["content"]
        await rt.aclose()

    asyncio.run(_run())


def test_minicpm_o55_catalog_and_gguf_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [m.id for m in LOCAL_OMNI_CATALOG]
    assert ids[0] == "minicpm-o-5.5"

    model_dir = tmp_path / "o55"
    (model_dir / "audio").mkdir(parents=True)
    (model_dir / "token2wav-gguf").mkdir(parents=True)
    main_f = model_dir / "MiniCPM-o-5_5-Q4_K_M.gguf"
    main_f.write_bytes(b"GGUF\x03\x00\x00\x00dummy-weights")
    (model_dir / "audio" / "MiniCPM-o-5.5-audio-F16.gguf").write_bytes(b"GGUF\x03\x00\x00\x00audio")
    (model_dir / "token2wav-gguf" / "encoder.gguf").write_bytes(b"GGUF\x03\x00\x00\x00t2w")

    arts = locate_gguf_artifacts(model_dir)
    assert arts["main"] == main_f
    assert arts["audio"] is not None
    assert arts["token2wav_dir"] is not None
    assert verify_gguf_header(main_f) is True

    expected = hashlib.sha256(main_f.read_bytes()).hexdigest()
    assert verify_file_sha256(main_f, expected) is True
    assert verify_file_sha256(main_f, "0" * 64) is False

    monkeypatch.setenv("CPM_O55_MODELS", str(model_dir))
    assert discover_local_o55_dir() == model_dir


def test_tool_bridge_and_diagnostics_api_endpoints(tmp_path: Path) -> None:
    bridge = ExternalToolBridge(config_path=tmp_path / "mcp.json")
    saved = bridge.upsert_mcp_server(McpServerConfig(name="demo", command="python3", args=["-V"], description="test"))
    assert saved["name"] == "demo"
    assert len(bridge.list_mcp_servers()) == 1
    assert bridge.delete_mcp_server("demo") is True
    assert len(bridge.scan_coding_agents()) >= 5

    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "api_runs")
    cfg.agent.dry_run = True
    app = create_app(cfg)
    with TestClient(app) as client:
        r_m = client.post("/v1/diagnostics/metrics", json={"provider": "minicpm_o_5_5", "uplinkRms": 0.12, "ttfaMs": 280})
        assert r_m.status_code == 200
        snap = client.get("/v1/diagnostics/metrics").json()
        assert snap["foreground"]["provider"] == "minicpm_o_5_5"
        assert snap["foreground"]["ttfaMs"] == 280.0

        r_bus = client.get("/v1/diagnostics/bus")
        assert r_bus.status_code == 200
        assert "topology" in r_bus.json()

        r_turn = client.post("/v1/memory/turn", json={"role": "user", "text": "打开下载目录并查看简历"})
        assert r_turn.status_code == 200
        r_search = client.get("/v1/memory/search", params={"q": "简历"})
        assert r_search.status_code == 200
        assert len(r_search.json()["results"]) >= 1

        r_ho = client.get("/v1/memory/handoff")
        assert r_ho.status_code == 200
        assert "handoffPrompt" in r_ho.json()

        r_tb = client.get("/v1/tools/bridge")
        assert r_tb.status_code == 200
        assert "codingAgents" in r_tb.json()

        r_gr = client.get("/v1/safety/grants")
        assert r_gr.status_code == 200
        assert r_gr.json()["grants"] == []
