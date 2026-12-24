"""Unit tests for low-latency optimizations, Windows process cleanup, and VRAM loading progress."""
from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import httpx
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions import windows_executor as win_mod
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, LLMConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM
from skydive_agent.models.local_models import LocalModelManager, parse_llama_load_progress
from skydive_agent.models.omni_bridge import LocalOmniDuplexBridge
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def _sample_jpeg(color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    im = Image.new("RGB", (640, 360), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def test_parse_llama_load_progress_monotonic_and_error():
    p0, s0, ll, lt, err = parse_llama_load_progress("ggml_cuda_init: found 1 CUDA devices:")
    assert p0 >= 0.18 and "GPU" in s0 and err is None

    p1, s1, ll, lt, err = parse_llama_load_progress(
        "llm_load_tensors: offloaded 18/36 layers to GPU",
        current_progress=p0,
        current_stage=s0,
    )
    assert 0.44 <= p1 <= 0.48 and ll == 18 and lt == 36 and "18/36" in s1 and err is None

    p2, s2, _, _, err = parse_llama_load_progress(
        "llama_new_context_with_model: KV self size = 1024 MiB",
        current_progress=p1,
        current_stage=s1,
    )
    assert p2 >= 0.75 and "KV Cache" in s2 and err is None

    p3, s3, _, _, err = parse_llama_load_progress(
        "omni_init: loading token2wav & vpm modules",
        current_progress=p2,
        current_stage=s2,
    )
    assert p3 >= 0.84 and "TTS" in s3 and err is None

    p4, s4, _, _, err = parse_llama_load_progress(
        "main: HTTP server is listening on http://127.0.0.1:8795",
        current_progress=p3,
        current_stage=s3,
    )
    assert p4 >= 0.94 and err is None

    _, _, _, _, oom_err = parse_llama_load_progress(
        "cudaMalloc failed: out of memory",
        current_progress=p1,
        current_stage=s1,
    )
    assert oom_err is not None and "out of memory" in oom_err.lower()


def test_shutdown_endpoint_stops_local_model_server(tmp_path: Path):
    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(dry_run=True),
    )
    cfg.context.runs_dir = str(tmp_path)
    app = create_app(cfg)
    stopped: list[str] = []
    hook_called: list[bool] = []

    async def _fake_stop_server() -> dict[str, Any]:
        stopped.append("stop_server")
        return {"ok": True, "stoppedModelId": "minicpm-o-4.5"}

    app.state.model_manager.stop_server = _fake_stop_server  # type: ignore[method-assign]
    app.state.shutdown_hook = lambda: hook_called.append(True)

    with TestClient(app) as client:
        resp = client.post("/v1/shutdown", json={"force": True})
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    assert "stop_server" in stopped
    assert hook_called == [True]


def test_llm_client_non_blocking_dedup_probe_and_decode_ms():
    async def _slow_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/_dedup_health"):
            await asyncio.sleep(0.35)
            return httpx.Response(200, json={"image_dedup": True})
        sse = (
            'data: {"choices":[{"delta":{"content":"click 100 200\\n"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"done"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})

    async def _run():
        cfg = LLMConfig(base_url="http://127.0.0.1:18888/v1", model="fast-moe")
        async with httpx.AsyncClient(transport=httpx.MockTransport(_slow_handler)) as client:
            llm = UnifiedDualModeLLM(cfg, http_client=client)
            t0 = time.perf_counter()
            chunks = [c async for c in llm.stream_fast_action([{"role": "user", "content": "click"}])]
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert "click 100 200" in "".join(chunks)
            # Must NOT wait 350ms for `/_dedup_health` on the first fast-action call!
            assert elapsed_ms < 250.0, f"First call blocked by dedup probe: {elapsed_ms:.1f}ms"
            assert llm.last_ttft_ms is not None
            assert llm.last_decode_ms is not None and llm.last_decode_ms >= 0.0
            await llm.aclose()

    asyncio.run(_run())


def test_runtime_turbo_reflect_adaptive_settle_and_step_latency_telemetry(tmp_path: Path):
    class _TurboMockLLM:
        def __init__(self) -> None:
            self.last_usage: dict[str, Any] = {}
            self.last_ttft_ms: float | None = 18.5
            self.last_decode_ms: float | None = 12.2
            self.reflect_calls = 0

        async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            yield 'click 120 80\ndone "ok"\n'

        async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
            self.reflect_calls += 1
            return LLMCallResult(
                content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}',
                elapsed_ms=5.0,
            )

        async def aclose(self) -> None:
            return None

    async def _run():
        llm = _TurboMockLLM()
        cfg = AppConfig(
            vad=VADConfig(backend="energy"),
            agent=AgentConfig(
                dry_run=True,
                reflect_mode="turbo",
                post_action_settle_ms=220,
                adaptive_settle_ms=True,
                annotate_pointer_marker=False,
            ),
        )
        rt = SkyDiveRuntime(
            cfg,
            llm=llm,
            asr=MockASR(),
            history=HistoryStore(tmp_path, session_id="turbo-telemetry"),
            frame_provider=lambda seq: ScreenFrame(jpeg_bytes=_sample_jpeg(), width=640, height=360, seq=seq),
        )
        completed_events: list[dict[str, Any]] = []
        rt.on_event(lambda ev: completed_events.append(ev.data) if ev.type == "task.completed" else None)

        # Verify adaptive settle caps atomic clicks to <=60ms while preserving open_app full settle
        click_res = [ActionResult(command=ActionCommand(verb="click", args={"x": 10, "y": 10}, raw="click 10 10"), ok=True)]
        open_res = [ActionResult(command=ActionCommand(verb="open_app", args={"text": "notepad"}, raw='open_app "notepad"'), ok=True)]
        assert rt._effective_settle_ms(click_res) == 60
        assert rt._effective_settle_ms(open_res) == 220

        res = await rt.submit_text("点击确认按钮", wait=True)
        assert res["status"] == "completed"
        # Turbo mode MUST skip slow reflection when fast executor cleanly finishes with `done`
        assert llm.reflect_calls == 0
        assert len(completed_events) == 1
        m = completed_events[0]["latency_ms"]
        assert m["ttft_ms"] == 18.5
        assert m["decode_ms"] == 12.2
        assert m["total_step_ms"] >= 0.0
        assert rt.status()["last_step_latency"] is not None
        assert res["steps"][0]["latency_ms"]["ttft_ms"] == 18.5

    asyncio.run(_run())


def test_omni_bridge_true_streaming_tool_dispatch_and_metrics(tmp_path: Path):
    """Verify `_step_chunk` streams SSE lines incrementally and dispatches `<tool>` before stream completion."""
    events_in_order: list[tuple[str, float]] = []

    class _ChunkedSSEStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                'data: {"is_listen": false, "end_of_turn": false, '
                '"text": "<tool>{\\"name\\": \\"run_cua\\", \\"arguments\\": {\\"intent\\": \\"滚动\\", \\"mode\\": \\"fast\\"}}</tool>"}\n\n'
            ).encode("utf-8")
            await asyncio.sleep(0.12)
            yield 'data: {"is_listen": false, "end_of_turn": true, "text": "好的，马上滚动"}\n\n'.encode("utf-8")
            yield b"data: [DONE]\n\n"

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/stream/prefill":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/stream/decode":
            return httpx.Response(200, stream=_ChunkedSSEStream(), headers={"Content-Type": "text/event-stream"})
        return httpx.Response(404)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            bridge = LocalOmniDuplexBridge(
                ws=None,  # type: ignore[arg-type]
                server_base_url="http://127.0.0.1:8795",
                model_dir=tmp_path,
                http_client=client,
            )
            bridge._use_tts = False
            t0 = time.perf_counter()

            async def _on_ev(ev: dict[str, Any]) -> None:
                events_in_order.append((str(ev.get("type")), (time.perf_counter() - t0) * 1000.0))

            emitted = await bridge._step_chunk(b"\x00\x01" * 16000, None, on_event=_on_ev)
            assert any(e["type"] == "tool_call" and e["name"] == "run_cua" for e in emitted)
            assert any(e["type"] == "response.done" and "好的" in e["text"] for e in emitted)
            tool_t = next(ts for kind, ts in events_in_order if kind == "tool_call")
            done_t = next(ts for kind, ts in events_in_order if kind == "response.done")
            # Tool call must fire BEFORE the 120ms trailing SSE chunk arrives!
            assert (done_t - tool_t) >= 70.0, f"Tool call was buffered instead of streamed: {events_in_order}"
            assert bridge.last_chunk_metrics["total_ms"] >= 100.0
            assert bridge.last_chunk_metrics["ttft_ms"] < bridge.last_chunk_metrics["decode_ms"]

    asyncio.run(_run())


def test_windows_capture_reuses_thread_local_mss_handle(monkeypatch):
    created_count = 0

    class _FakeRaw:
        size = (320, 180)
        bgra = bytes([10, 20, 30, 255]) * (320 * 180)

    class _FakeMSS:
        def __init__(self) -> None:
            nonlocal created_count
            created_count += 1
            self.monitors = [
                {"left": 0, "top": 0, "width": 320, "height": 180},
                {"left": 0, "top": 0, "width": 320, "height": 180},
            ]

        def grab(self, _mon):
            return _FakeRaw()

        def close(self) -> None:
            return None

    fake_mss_mod = SimpleNamespace(mss=_FakeMSS)
    monkeypatch.setenv("MINISKYDIVE_ALLOW_MSS_SIM", "1")
    monkeypatch.setenv("SKYDIVE_WIN_CAPTURE_BACKEND", "mss")
    monkeypatch.setitem(sys.modules, "mss", fake_mss_mod)
    win_mod._TLS_CAPTURE.mss_sct = None
    win_mod._TLS_CAPTURE.mss_ctor_id = None

    f1 = win_mod.capture_windows_screen(max_edge=320, jpeg_quality=65, seq=1)
    f2 = win_mod.capture_windows_screen(max_edge=320, jpeg_quality=65, seq=2)
    assert f1.width == 320 and f2.width == 320
    assert created_count == 1, f"Expected thread-local mss reuse (1 ctor), got {created_count}"
