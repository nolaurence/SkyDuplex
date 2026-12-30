"""Phase 1 & 2 verification tests: Sidecar WS protocol, steer/abort preemption,
high-risk safety approval gate, Antigravity SDK/Login provider, and Local Omni model manager."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.actions.windows_executor import (
    get_windows_active_window_context,
    map_windows_coords,
    normalize_to_win32_absolute,
    set_windows_dpi_mode,
)
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.config import AppConfig
from skydive_agent.llm.antigravity_provider import (
    AgyAcpManager,
    DEFAULT_ACP_APP_DATA_DIR,
    SwitchableDualModeLLM,
    _build_acp_prompt_blocks,
    _extract_acp_update_delta,
    _extract_messages_parts,
    _parse_acp_models,
    _sanitize_relative_app_data_dir,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.models.local_models import LOCAL_OMNI_CATALOG, LocalModelManager
from skydive_agent.sidecar.fast_path import match_fast_path_commands
from skydive_agent.sidecar.safety import ApprovalGate, assess_action_risk, assess_intent_risk
from skydive_agent.types import ActionCommand, ScreenFrame


def _make_dummy_frame(w: int = 1280, h: int = 720, seq: int = 1) -> ScreenFrame:
    im = Image.new("RGB", (w, h), (20, 40, 80))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=60)
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=w, height=h, seq=seq)


class _ScriptedSlowLLM:
    """Fake DualModeLLM that supports slow streaming so tests can fire mid-flight steer/abort."""

    def __init__(self, *, step_delay_s: float = 0.0) -> None:
        self.step_delay_s = step_delay_s
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 5.0
        self.seen_prompts: list[str] = []
        self.call_count = 0

    def for_session(self, _sid: str) -> "_ScriptedSlowLLM":
        return self

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.call_count += 1
        last_user = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                c = m.get("content")
                last_user = c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if isinstance(p, dict))
                break
        self.seen_prompts.append(last_user)
        if self.step_delay_s > 0:
            await asyncio.sleep(self.step_delay_s)
        if "点左边" in last_user or "纠偏" in last_user:
            yield 'click 120 300 left\n'
            yield 'done "clicked left after steer"\n'
        else:
            yield 'click 900 300 left\n'
            yield 'done "clicked default"\n'

    async def reflect_low_thinking(self, _messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(
            content=json.dumps(
                {"task_completed": True, "should_continue": False, "next_action_plan": ""}
            ),
            elapsed_ms=5.0,
        )

    async def aclose(self) -> None:
        return None


def _make_test_app(tmp_path: Path, *, llm: Any | None = None, dry_run: bool = True) -> Any:
    cfg = AppConfig()
    cfg.asr.mode = "mock"
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = dry_run
    cfg.agent.post_action_settle_ms = 0
    cfg.agent.auto_capture_screen = False
    cfg.agent.safety_confirm_enabled = True
    cfg.agent.safety_confirm_timeout_s = 2.0
    ex = DryRunExecutor()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm or _ScriptedSlowLLM(),
        executor=ex,
        frame_provider=lambda seq: _make_dummy_frame(seq=seq),
    )
    app = create_app(cfg, runtime=rt)
    app.state.test_executor = ex
    return app


def test_fast_path_atomic_commands():
    frame = _make_dummy_frame(1920, 1080)
    cmds_down = match_fast_path_commands("往下滚动", frame=frame, platform="win32")
    assert cmds_down is not None and cmds_down[0].verb == "scroll" and cmds_down[0].args["dy"] > 0

    cmds_undo = match_fast_path_commands("撤回", frame=frame, platform="win32")
    assert cmds_undo is not None and cmds_undo[0].args["keys"] == ["ctrl", "z"]

    cmds_enter = match_fast_path_commands("回车", frame=frame, platform="win32")
    assert cmds_enter is not None and cmds_enter[0].args["keys"] == ["enter"]

    cmds_switch = match_fast_path_commands("切窗口", frame=frame, platform="win32")
    assert cmds_switch is not None and cmds_switch[0].args["keys"] == ["alt", "tab"]

    # macOS native modifier & app alias support
    cmds_undo_mac = match_fast_path_commands("撤回", frame=frame, platform="darwin")
    assert cmds_undo_mac is not None and cmds_undo_mac[0].args["keys"] == ["cmd", "z"]

    cmds_switch_mac = match_fast_path_commands("切窗口", frame=frame, platform="darwin")
    assert cmds_switch_mac is not None and cmds_switch_mac[0].args["keys"] == ["cmd", "tab"]

    cmds_chrome_mac = match_fast_path_commands("打开 Chrome 浏览器", frame=frame, platform="darwin")
    assert cmds_chrome_mac is not None and cmds_chrome_mac[0].verb == "open_app"
    assert cmds_chrome_mac[0].args["text"] == "Google Chrome"

    assert match_fast_path_commands("帮我打开浏览器搜索今天的天气", frame=frame) is None


def test_safety_risk_classification():
    r_pay = assess_intent_risk("帮我点击确认付款 99 元")
    assert r_pay.requires_confirm and r_pay.level == "critical"

    r_del = assess_intent_risk("删除桌面的报告文件")
    assert r_del.requires_confirm and r_del.level == "high"

    r_safe = assess_intent_risk("往下滚动一点")
    assert not r_safe.requires_confirm

    cmd_shift_del = ActionCommand(verb="hotkey", args={"keys": ["shift", "delete"]}, raw="hotkey shift+delete")
    r_hk = assess_action_risk(cmd_shift_del, active_app="explorer.exe")
    assert r_hk.requires_confirm and r_hk.level == "critical"


def test_windows_dpi_and_multimonitor_alignment():
    # Primary 4K 150% DPI mapped onto dual-monitor virtual desktop with left secondary display (-1920, 0)
    frame = _make_dummy_frame(1280, 720)
    px, py = map_windows_coords(640, 360, frame=frame, primary_bounds=(0, 0, 3840, 2160), coord_space="pixel")
    assert 1918 <= px <= 1922 and 1078 <= py <= 1082

    ax, ay = normalize_to_win32_absolute(px, py, (-1920, 0, 5760, 2160))
    assert 0 <= ax <= 65535 and 0 <= ay <= 65535
    # Verify non-zero virtual desktop offset maps past left monitor
    assert ax > 40000

    assert set_windows_dpi_mode("per_monitor_v2") == "per_monitor_v2"
    ctx = get_windows_active_window_context()
    assert "primaryBounds" in ctx and "virtualBounds" in ctx and "dpiScale" in ctx


def test_sidecar_ws_fast_path_and_cursor_target(tmp_path: Path):
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/sidecar") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "status" and hello["state"] == "idle"

            ws.send_json({"type": "user_intent", "id": "t_fast_1", "text": "往下滚动", "mode": "fast", "timestamp": 1})
            events = []
            for _ in range(12):
                msg = ws.receive_json()
                events.append(msg)
                if msg.get("type") == "status" and msg.get("state") == "idle" and any(
                    e.get("type") == "task_event" and e.get("event") == "completed" for e in events
                ):
                    break

            assert any(e.get("type") == "cursor_target" and e.get("action") == "scroll" for e in events)
            assert any(
                e.get("type") == "task_event" and e.get("taskId") == "t_fast_1" and e.get("event") == "completed"
                for e in events
            )


def test_sidecar_ws_steer_mid_flight_replan(tmp_path: Path):
    llm = _ScriptedSlowLLM(step_delay_s=0.35)
    app = _make_test_app(tmp_path, llm=llm)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/sidecar") as ws:
            _ = ws.receive_json()  # initial idle status
            ws.send_json({"type": "user_intent", "id": "t_steer_1", "text": "帮我点那个按钮", "mode": "auto", "timestamp": 1})

            # Wait for started event, then immediately fire mid-flight steer
            started = False
            for _ in range(6):
                m = ws.receive_json()
                if m.get("type") == "task_event" and m.get("event") == "started":
                    started = True
                    break
            assert started

            ws.send_json({"type": "steer", "taskId": "t_steer_1", "feedback": "不对，点左边那个", "timestamp": 2})

            events = []
            for _ in range(25):
                m = ws.receive_json()
                events.append(m)
                if m.get("type") == "task_event" and m.get("event") == "completed":
                    break

            assert any("点左边" in p for p in llm.seen_prompts)
            assert any(
                e.get("type") == "cursor_target" and e.get("nx", 1.0) < 0.25 for e in events
            )


def test_sidecar_ws_high_risk_confirm_approve_reject_and_timeout(tmp_path: Path):
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/sidecar") as ws:
            _ = ws.receive_json()

            # 1. Reject high-risk delete intent
            ws.send_json({"type": "user_intent", "id": "t_risk_rej", "text": "删除桌面的重要合同", "mode": "auto"})
            cfm_req = None
            for _ in range(8):
                m = ws.receive_json()
                if m.get("type") == "confirm_request":
                    cfm_req = m
                    break
            assert cfm_req is not None and cfm_req["riskLevel"] in ("high", "critical")
            ws.send_json({"type": "confirm_response", "confirmId": cfm_req["confirmId"], "approved": False})

            aborted = False
            for _ in range(8):
                m = ws.receive_json()
                if m.get("type") == "task_event" and m.get("taskId") == "t_risk_rej" and m.get("event") == "aborted":
                    aborted = True
                    break
            assert aborted

            # 2. Timeout high-risk payment intent
            ws.send_json({"type": "session_config", "safetyConfirmTimeoutS": 0.2})
            ws.send_json({"type": "user_intent", "id": "t_risk_to", "text": "确认支付订单", "mode": "auto"})
            saw_timeout_abort = False
            for _ in range(12):
                m = ws.receive_json()
                if (
                    m.get("type") == "task_event"
                    and m.get("taskId") == "t_risk_to"
                    and m.get("event") == "aborted"
                    and "confirm_timeout" in m.get("message", "")
                ):
                    saw_timeout_abort = True
                    break
            assert saw_timeout_abort


def test_sidecar_ws_abort_cancels_pending_confirm(tmp_path: Path):
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/sidecar") as ws:
            _ = ws.receive_json()
            ws.send_json({"type": "user_intent", "id": "t_abort_1", "text": "确认支付 100 元", "mode": "auto"})
            got_confirm = False
            for _ in range(8):
                m = ws.receive_json()
                if m.get("type") == "confirm_request":
                    got_confirm = True
                    break
            assert got_confirm

            ws.send_json({"type": "abort", "taskId": "t_abort_1", "reason": "hotkey_emergency_stop"})
            saw_abort = False
            for _ in range(10):
                m = ws.receive_json()
                if m.get("type") == "task_event" and m.get("event") == "aborted":
                    saw_abort = True
                    break
            assert saw_abort


def test_antigravity_helpers_and_auth_endpoint(tmp_path: Path):
    frame = _make_dummy_frame(320, 200)
    msgs = [
        {"role": "system", "content": "SYS_PROMPT"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Click settings"},
                {"type": "image_url", "image_url": {"url": frame.data_url()}},
            ],
        },
    ]
    sys_p, conv, imgs = _extract_messages_parts(msgs)
    assert sys_p == "SYS_PROMPT"
    assert "Click settings" in conv
    assert len(imgs) == 1 and imgs[0][1] == "image/jpeg"

    blocks = _build_acp_prompt_blocks(sys_p, conv, imgs)
    assert blocks[0]["type"] == "image" and blocks[0]["mimeType"] == "image/jpeg"
    assert blocks[1]["type"] == "text" and "Click settings" in blocks[1]["text"]

    txt, th = _extract_acp_update_delta(
        {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "click 10 20 left\n"}}}
    )
    assert txt == "click 10 20 left\n" and th == ""

    models = _parse_acp_models({"models": {"availableModels": [{"modelId": "gemini-4-neon", "name": "Gemini 4 Neon"}]}})
    assert models == [{"id": "gemini-4-neon", "label": "Gemini 4 Neon"}]

    # Never allow harvesting default antigravity-cli profile
    assert _sanitize_relative_app_data_dir("antigravity-cli") == DEFAULT_ACP_APP_DATA_DIR
    assert _sanitize_relative_app_data_dir("") == DEFAULT_ACP_APP_DATA_DIR

    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/v1/auth/antigravity/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["protocol"] == "agy-acp"
        assert data["isolatedLogin"] is True
        assert data["appDataDir"] == DEFAULT_ACP_APP_DATA_DIR
        assert "cliInstalled" in data and "models" in data and "authMethods" in data


def test_local_omni_models_catalog_and_api(tmp_path: Path):
    mgr = LocalModelManager(models_root=tmp_path / "models")
    listing = mgr.list_models()
    ids = {m["id"] for m in listing["models"]}
    assert ids == {"minicpm-o-5.5", "qwen3-omni", "minicpm-o-4.5", "baichuan-omni-1.5"}
    assert len(LOCAL_OMNI_CATALOG) == 4

    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        r = client.get("/v1/models/local")
        assert r.status_code == 200
        body = r.json()
        assert {m["id"] for m in body["models"]} == {"minicpm-o-5.5", "qwen3-omni", "minicpm-o-4.5", "baichuan-omni-1.5"}
        assert "hardware" in body and "totalVramGb" in body["hardware"]

        # Test dynamic models storage directory change (without mutating real user config)
        custom_dir = tmp_path / "custom_models_store"
        updated = mgr.set_models_root(custom_dir, persist=False)
        assert Path(updated["modelsRoot"]) == custom_dir.resolve()
        assert custom_dir.is_dir()
        assert all(str(custom_dir.resolve()) in m["localDir"] for m in updated["models"])


def test_llama_omni_cpp_runner_and_gguf_catalog(tmp_path: Path, monkeypatch):
    import sys
    import httpx
    from skydive_agent.models.llama_omni_runner import (
        LlamaOmniRuntimeManager,
        _verify_cuda_dlls_if_needed,
        build_cpp_server_command,
        locate_gguf_artifacts,
    )
    from skydive_agent.models.omni_bridge import write_pcm16_wav

    # 1. Verify catalog roles & Baichuan 404 removal
    by_id = {m.id: m for m in LOCAL_OMNI_CATALOG}
    assert by_id["minicpm-o-4.5"].modelscope_repo == "OpenBMB/MiniCPM-o-4_5-gguf"
    assert by_id["minicpm-o-4.5"].huggingface_repo == "openbmb/MiniCPM-o-4_5-gguf"
    assert by_id["minicpm-o-4.5"].role == "full_duplex_voice"
    assert by_id["qwen3-omni"].role == "local_vlm"
    assert "GGUF" in by_id["qwen3-omni"].modelscope_repo.upper()
    assert by_id["baichuan-omni-1.5"].role == "local_vlm"
    assert by_id["baichuan-omni-1.5"].custom_repo_required is True
    assert by_id["baichuan-omni-1.5"].modelscope_repo == ""
    assert by_id["baichuan-omni-1.5"].huggingface_repo == ""

    # 2. Verify CUDA DLL verification & premature-ready suppression during download
    # Isolate from real host Comni install in %LOCALAPPDATA%\Comni during unit test
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated_localapp"))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "isolated_progfiles"))
    monkeypatch.delenv("SKYDIVE_LLAMA_OMNI_BIN", raising=False)
    monkeypatch.delenv("SKYDIVE_LLAMA_SERVER_BIN", raising=False)
    rt_dir = tmp_path / "rt"
    llama_dir = rt_dir / "llama-cpp"
    llama_dir.mkdir(parents=True)
    llama_exe = llama_dir / ("llama-server.exe" if sys.platform == "win32" else "llama-server")
    llama_exe.write_bytes(b"MZ")
    if sys.platform == "win32":
        (llama_dir / "ggml-cuda.dll").write_bytes(b"MZ")
        # Clear PATH so system CUDA does not mask missing local cudart DLL
        monkeypatch.setenv("PATH", "")
        assert _verify_cuda_dlls_if_needed(llama_exe) is False
        (llama_dir / "cudart64_12.dll").write_bytes(b"MZ")
        (llama_dir / "cublas64_12.dll").write_bytes(b"MZ")
        assert _verify_cuda_dlls_if_needed(llama_exe) is True

    # Simulate an active in-progress download task -> MUST NOT report installed=True!
    class _FakeActiveTask:
        def done(self) -> bool:
            return False

    rt_mgr = LlamaOmniRuntimeManager(runtime_root=rt_dir)
    rt_mgr._task = _FakeActiveTask()  # type: ignore[assignment]
    rt_mgr._state["status"] = "downloading"
    rt_mgr._state["target"] = "llama_cpp"
    st_during = rt_mgr.status()
    assert st_during["downloading"] is True
    assert st_during["status"] == "downloading"
    assert st_during["installed"] is False
    assert st_during["hasLlamaServer"] is False
    rt_mgr._task = None
    rt_mgr._state["status"] = "installed"
    st_after = rt_mgr.status()
    assert st_after["installed"] is True and st_after["hasLlamaServer"] is True

    # 3. Verify MiniCPM-o 4.5 requires `llama-omni-server` (rejects plain `llama-server`)
    mdir = tmp_path / "minicpm-o-4.5-gguf"
    (mdir / "vision").mkdir(parents=True)
    (mdir / "audio").mkdir(parents=True)
    (mdir / "tts").mkdir(parents=True)
    (mdir / "MiniCPM-o-4_5-Q4_K_M.gguf").write_bytes(b"GGUF")
    (mdir / "vision" / "MiniCPM-o-4_5-vision-F16.gguf").write_bytes(b"GGUF")
    (mdir / "audio" / "MiniCPM-o-4_5-audio-F16.gguf").write_bytes(b"GGUF")
    (mdir / "tts" / "MiniCPM-o-4_5-tts-F16.gguf").write_bytes(b"GGUF")
    (mdir / "tts" / "MiniCPM-o-4_5-projector-F16.gguf").write_bytes(b"GGUF")

    arts = locate_gguf_artifacts(mdir)
    assert arts["main"] is not None and arts["main"].name == "MiniCPM-o-4_5-Q4_K_M.gguf"
    assert arts["vision"] is not None and arts["audio"] is not None and arts["tts"] is not None and arts["projector"] is not None

    cmd_missing, eng_missing, err_missing = build_cpp_server_command("minicpm-o-4.5", mdir, port=8795, runtime_root=rt_dir)
    assert cmd_missing is None and eng_missing == "none" and err_missing and "llama-omni-server" in err_missing

    omni_dir = rt_dir / "omni"
    omni_dir.mkdir(parents=True)
    omni_exe = omni_dir / ("llama-omni-server.exe" if sys.platform == "win32" else "llama-omni-server")
    omni_exe.write_bytes(b"MZ")

    cmd, engine, err = build_cpp_server_command("minicpm-o-4.5", mdir, port=8795, runtime_root=rt_dir)
    assert err is None and engine == "llama.cpp-omni" and cmd is not None
    assert str(omni_exe) == cmd[0] and "--model" in cmd and "--ctx-size" in cmd and "--n-gpu-layers" in cmd

    # Qwen3-Omni uses standard `llama-server` with `--mmproj`
    qdir = tmp_path / "qwen3-omni-gguf"
    qdir.mkdir(parents=True)
    (qdir / "Qwen3-Omni-30B-A3B-Instruct-Q4_K_M.gguf").write_bytes(b"GGUF")
    (qdir / "mmproj-Qwen3-Omni-Q8_0.gguf").write_bytes(b"GGUF")
    q_cmd, q_eng, q_err = build_cpp_server_command("qwen3-omni", qdir, port=8795, runtime_root=rt_dir)
    assert q_err is None and q_eng == "llama.cpp" and q_cmd is not None
    assert str(llama_exe) == q_cmd[0] and "--mmproj" in q_cmd

    # 4. Test Baichuan empty-repo 400 rejection + local `.gguf` import API + `/v1/local-omni/ws` bridge
    app = _make_test_app(tmp_path)
    app.state.model_manager.set_models_root(tmp_path / "models_api", persist=False)
    sample_gguf = tmp_path / "baichuan-custom-q4.gguf"
    sample_gguf.write_bytes(b"GGUF_LOCAL_WEIGHT")

    with TestClient(app) as client:
        r_rt = client.get("/v1/models/runtime")
        assert r_rt.status_code == 200
        body = r_rt.json()
        assert "runtimeDir" in body and "installed" in body and "downloading" in body and "omniReleasesUrl" in body

        # Baichuan without custom_repo must fail cleanly with 400 (never 404 remote download)
        r_bc = client.post("/v1/models/local/baichuan-omni-1.5/download", json={"source": "modelscope"})
        assert r_bc.status_code == 400 and r_bc.json()["ok"] is False

        # Importing local `.gguf` succeeds and marks Baichuan installed
        r_imp = client.post(
            "/v1/models/local/baichuan-omni-1.5/import",
            json={"file_paths": [str(sample_gguf)]},
        )
        assert r_imp.status_code == 200 and r_imp.json()["ok"] is True
        listing = client.get("/v1/models/local").json()
        bc_entry = next(m for m in listing["models"] if m["id"] == "baichuan-omni-1.5")
        assert bc_entry["installed"] is True and bc_entry["role"] == "local_vlm"

        # `/v1/local-omni/ws` reports clear error when llama-omni-server is not started
        with client.websocket_connect("/v1/local-omni/ws") as ws_err:
            err_msg = ws_err.receive_json()
            assert err_msg["type"] == "error" and "llama-omni-server" in err_msg["message"]

        # End-to-end `/v1/local-omni/ws` <-> mocked `llama-omni-server` HTTP SSE + 24kHz TTS WAV + break
        seen_paths: list[str] = []
        captured_output_dir: dict[str, Path] = {}

        def _mock_handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            payload = json.loads(request.content.decode("utf-8") or "{}")
            if request.url.path == "/v1/stream/omni_init":
                captured_output_dir["dir"] = Path(payload["output_dir"])
                return httpx.Response(200, json={"status": "ok"})
            if request.url.path == "/v1/stream/prefill":
                assert Path(payload["audio_path_prefix"]).is_file()
                return httpx.Response(200, json={"status": "ok"})
            if request.url.path == "/v1/stream/decode":
                # Emit a synthetic 24kHz TTS WAV file into output_dir/tts_wav/
                tts_wav = captured_output_dir["dir"] / "tts_wav" / "wav_0001.wav"
                write_pcm16_wav(tts_wav, b"\x01\x02" * 2400, sample_rate=24000)
                sse = (
                    'data: {"is_listen": false, "end_of_turn": false, "text": "好的，马上打开"}\n\n'
                    'data: {"is_listen": false, "end_of_turn": true, "text": "<tool>{\\"name\\": \\"run_cua\\", \\"arguments\\": {\\"intent\\": \\"打开记事本\\", \\"mode\\": \\"auto\\"}}</tool>"}\n\n'
                    "data: [DONE]\n\n"
                )
                return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})
            if request.url.path == "/v1/stream/break":
                return httpx.Response(200, json={"status": "broken"})
            return httpx.Response(404)

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
        app.state.omni_bridge_override = ("http://127.0.0.1:8795", mdir, "minicpm-o-4.5")
        app.state.omni_http_client = mock_client

        with client.websocket_connect("/v1/local-omni/ws") as ws_omni:
            ws_omni.send_json({"type": "session.init", "payload": {"use_tts": True, "system_prompt": "Test"}})
            created = ws_omni.receive_json()
            assert created["type"] == "session.created" and created["sampleRateOut"] == 24000

            # Push 1.0s of 16kHz PCM16 audio (32000 bytes)
            pcm_1s = base64.b64encode(b"\x00\x01" * 16000).decode("ascii")
            ws_omni.send_json({"type": "input_audio_buffer.append", "audio": pcm_1s, "sample_rate": 16000})

            ev1 = ws_omni.receive_json()
            ev2 = ws_omni.receive_json()
            assert ev1["type"] == "tool_call" and ev1["name"] == "run_cua"
            assert ev2["type"] == "response.done" and "好的" in ev2["text"] and bool(ev2["audio"])

            # Push barge-in cancel -> triggers `/v1/stream/break`
            ws_omni.send_json({"type": "response.cancel"})

        assert "/v1/stream/omni_init" in seen_paths
        assert "/v1/stream/prefill" in seen_paths
        assert "/v1/stream/decode" in seen_paths
        assert "/v1/stream/break" in seen_paths


def test_trusted_origin_cors_headers_and_preflight(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_ALLOWED_ORIGINS", "http://127.0.0.1:5173")
    app = _make_test_app(tmp_path)
    with TestClient(app) as client:
        # Allowed Electron origin receives CORS headers on GET and 204 on OPTIONS preflight
        r_get = client.get("/v1/models/local", headers={"Origin": "http://127.0.0.1:5173"})
        assert r_get.status_code == 200
        assert r_get.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

        r_opt = client.options(
            "/v1/config",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert r_opt.status_code == 204
        assert r_opt.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

        # Untrusted cross-site origin is still strictly blocked with 403 and gets NO CORS header
        r_bad = client.get("/v1/models/local", headers={"Origin": "https://evil.example"})
        assert r_bad.status_code == 403
        assert "access-control-allow-origin" not in r_bad.headers


def test_github_mirror_chain_magic_and_fallback(tmp_path: Path):
    from skydive_agent.models.llama_omni_runner import (
        GITHUB_MIRROR_CHAIN,
        build_github_mirror_candidates,
        download_with_mirror_fallback,
        normalize_mirror_mode,
        validate_download_magic,
    )

    gh_url = "https://github.com/tc-mb/llama.cpp-omni/releases/download/v1.0.22/Comni-Setup-1.0.22-win64.exe"

    # 1. URL assembly for auto, direct, and custom mirror prefix
    auto_cands = build_github_mirror_candidates(gh_url, "auto")
    assert len(auto_cands) == len(GITHUB_MIRROR_CHAIN)
    assert auto_cands[0] == ("cdn.gh-proxy.com", f"https://cdn.gh-proxy.com/{gh_url}")
    assert auto_cands[1] == ("cdn.gh-proxy.org", f"https://cdn.gh-proxy.org/{gh_url}")
    assert auto_cands[2] == ("hk.gh-proxy.org", f"https://hk.gh-proxy.org/{gh_url}")
    assert auto_cands[3] == ("edgeone.gh-proxy.org", f"https://edgeone.gh-proxy.org/{gh_url}")
    assert auto_cands[4] == ("github.com 直连", gh_url)

    direct_cands = build_github_mirror_candidates(gh_url, "direct")
    assert direct_cands == [("github.com 直连", gh_url)]

    custom_cands = build_github_mirror_candidates(gh_url, "https://my-mirror.example")
    assert custom_cands[0] == ("my-mirror.example", f"https://my-mirror.example/{gh_url}")
    assert custom_cands[-1] == ("github.com 直连", gh_url)
    assert normalize_mirror_mode("cdn.gh-proxy.com") == "https://cdn.gh-proxy.com/"

    # 2. Magic header & HTML page rejection
    assert validate_download_magic("Comni-Setup.exe", b"MZ\x90\x00test", "application/octet-stream") is None
    assert validate_download_magic("llama.zip", b"PK\x03\x04test", "application/zip") is None
    assert validate_download_magic("Comni-Setup.exe", b"<!DOCTYPE html><html>404</html>", "text/html") is not None
    assert validate_download_magic("Comni-Setup.exe", b"<html>bad proxy</html>", "application/octet-stream") is not None
    assert validate_download_magic("Comni-Setup.exe", b"NOT_MZ_DATA", "application/octet-stream") is not None
    assert validate_download_magic("llama.zip", b"MZ_NOT_ZIP", "application/octet-stream") is not None

    # 3. Auto-fallback when node 1 returns HTML error page, node 2 times out, node 3 serves valid EXE with HTTP 206 resume
    class _FakeResp:
        def __init__(self, payload: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
            self._buf = io.BytesIO(payload)
            self.status = status
            self.headers = headers or {"Content-Length": str(len(payload))}

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    attempted_urls: list[str] = []
    seen_ranges: list[str | None] = []
    full_exe = b"MZ\x90\x00" + (b"X" * 2048)

    def _fake_urlopen(req: Any, timeout: float = 45.0) -> _FakeResp:
        u = req.full_url
        attempted_urls.append(u)
        rng = req.get_header("Range")
        seen_ranges.append(rng)
        if "cdn.gh-proxy.com" in u:
            return _FakeResp(b"<!DOCTYPE html><html>502 Bad Gateway</html>", headers={"Content-Type": "text/html"})
        if "cdn.gh-proxy.org" in u:
            raise TimeoutError("timed out")
        if "hk.gh-proxy.org" in u:
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=")[1].split("-")[0])
                tail = full_exe[start:]
                return _FakeResp(
                    tail,
                    status=206,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(tail)),
                        "Content-Range": f"bytes {start}-{len(full_exe) - 1}/{len(full_exe)}",
                    },
                )
            return _FakeResp(full_exe, headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(full_exe))})
        raise AssertionError(f"Unexpected fallback url: {u}")

    # Pre-seed a valid partial file (first 512 bytes) to verify HTTP 206 Range resume on hk.gh-proxy.org
    dest_file = tmp_path / "Comni-Setup-1.0.22-win64.exe.part"
    dest_file.write_bytes(full_exe[:512])

    # Because node 1 returns status 200 HTML -> rejected without corrupting partial file; node 2 times out; node 3 resumes via 206!
    progress_mirrors: list[str] = []
    used_mirror = download_with_mirror_fallback(
        gh_url,
        dest_file,
        filename="Comni-Setup-1.0.22-win64.exe",
        mirror_mode="auto",
        on_progress=lambda m, _d, _t, _s: progress_mirrors.append(m),
        urlopen_fn=_fake_urlopen,
    )
    assert used_mirror == "hk.gh-proxy.org"
    assert dest_file.read_bytes() == full_exe
    assert len(attempted_urls) == 3
    assert any(r == "bytes=512-" for r in seen_ranges)
    assert "hk.gh-proxy.org" in progress_mirrors

    # 4. Verify `/v1/models/local/config` accepts & persists github_mirror in runtime status
    app = _make_test_app(tmp_path)
    app.state.model_manager.set_models_root(tmp_path / "m_mirror", persist=False)
    with TestClient(app) as client:
        r_cfg = client.post("/v1/models/local/config", json={"github_mirror": "https://hk.gh-proxy.org/"})
        assert r_cfg.status_code == 200
        body = r_cfg.json()
        assert body["ok"] is True
        assert body["runtime"]["githubMirror"] == "https://hk.gh-proxy.org/"
        # Reset back to auto so host user config stays at default auto
        r_reset = client.post("/v1/models/local/config", json={"github_mirror": "auto"})
        assert r_reset.status_code == 200 and r_reset.json()["runtime"]["githubMirror"] == "auto"


def test_comni_omni_dll_detection_and_plain_llama_exclusion(tmp_path: Path, monkeypatch):
    import sys
    from skydive_agent.models.llama_omni_runner import (
        LlamaOmniRuntimeManager,
        find_llama_omni_server,
        find_llama_server,
    )

    # Isolate from real host Comni / PATH / env vars
    fake_local_app = tmp_path / "localappdata"
    fake_prog_files = tmp_path / "progfiles"
    fake_local_app.mkdir()
    fake_prog_files.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local_app))
    monkeypatch.setenv("PROGRAMFILES", str(fake_prog_files))
    monkeypatch.delenv("SKYDIVE_LLAMA_OMNI_BIN", raising=False)
    monkeypatch.delenv("SKYDIVE_LLAMA_SERVER_BIN", raising=False)
    monkeypatch.setenv("PATH", "")

    rt_root = tmp_path / "rt_empty"
    rt_root.mkdir()

    # 1. Plain `llama-server.exe` WITHOUT `omni.dll` must NOT be misclassified as full-duplex omni
    plain_dir = rt_root / "llama-cpp"
    plain_dir.mkdir()
    srv_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    plain_exe = plain_dir / srv_name
    plain_exe.write_bytes(b"MZ")
    if sys.platform == "win32":
        (plain_dir / "ggml-cuda.dll").write_bytes(b"MZ")
        (plain_dir / "cudart64_12.dll").write_bytes(b"MZ")
        (plain_dir / "cublas64_12.dll").write_bytes(b"MZ")

    assert find_llama_omni_server(rt_root) is None
    assert find_llama_server(rt_root) == plain_exe

    # 2. Official Comni layout (`%LOCALAPPDATA%\Comni\_internal\resources\build\bin\Release\llama-server.exe` + `omni.dll`)
    rt_comni_only = tmp_path / "rt_comni_only"
    rt_comni_only.mkdir()
    comni_bin_dir = (
        (fake_local_app / "Comni" if sys.platform == "win32" else rt_comni_only / "omni")
        / "_internal"
        / "resources"
        / "build"
        / "bin"
        / "Release"
    )
    comni_bin_dir.mkdir(parents=True)
    comni_exe = comni_bin_dir / srv_name
    comni_exe.write_bytes(b"MZ")
    if sys.platform == "win32":
        (comni_bin_dir / "omni.dll").write_bytes(b"MZ")
        (comni_bin_dir / "llama.dll").write_bytes(b"MZ")
        (comni_bin_dir / "ggml-cuda.dll").write_bytes(b"MZ")
        # Missing CUDA DLLs -> must NOT pass yet
        assert find_llama_omni_server(rt_comni_only) is None
        (comni_bin_dir / "cudart64_12.dll").write_bytes(b"MZ")
        (comni_bin_dir / "cublas64_12.dll").write_bytes(b"MZ")
        (comni_bin_dir / "cublasLt64_12.dll").write_bytes(b"MZ")
    else:
        (comni_bin_dir / "libomni.so").write_bytes(b"ELF")

    detected_omni = find_llama_omni_server(rt_comni_only)
    assert detected_omni == comni_exe
    # Comni's omni-patched llama-server also satisfies find_llama_server fallback when no separate llama-cpp is installed
    assert find_llama_server(rt_comni_only) == comni_exe

    st = LlamaOmniRuntimeManager(runtime_root=rt_comni_only).status()
    assert st["hasFullDuplexOmni"] is True
    assert st["hasLlamaServer"] is True
    assert st["installed"] is True
    assert st["omniServerPath"] == str(comni_exe)


def test_voice_cua_intent_router_and_fast_open_app():
    from skydive_agent.models.omni_bridge import classify_voice_cua_intent

    # Single-step app launch hits fast path -> open_app chrome (Windows) / Google Chrome (macOS)
    cmds = match_fast_path_commands("帮我打开谷歌浏览器", platform="win32")
    assert cmds is not None and cmds[0].verb == "open_app" and cmds[0].args["text"] == "chrome"

    cmds_ch = match_fast_path_commands("打开Chrome", platform="win32")
    assert cmds_ch is not None and cmds_ch[0].verb == "open_app" and cmds_ch[0].args["text"] == "chrome"

    cmds_mac = match_fast_path_commands("帮我打开谷歌浏览器", platform="darwin")
    assert cmds_mac is not None and cmds_mac[0].verb == "open_app" and cmds_mac[0].args["text"] == "Google Chrome"

    # Voice side-channel intent routing
    assert classify_voice_cua_intent("你好") is None
    assert classify_voice_cua_intent("你现在看到我打开的是什么") is None
    assert classify_voice_cua_intent("你断句太快了放慢一点") is None

    r_open = classify_voice_cua_intent("帮我打开 Chrome")
    assert r_open is not None and r_open["name"] == "run_cua" and r_open["arguments"]["mode"] == "fast"

    r_search = classify_voice_cua_intent("帮我打开浏览器搜索今天的天气")
    assert r_search is not None and r_search["name"] == "run_cua" and r_search["arguments"]["mode"] == "auto"

    r_steer = classify_voice_cua_intent("不对，点左边那个")
    assert r_steer is not None and r_steer["name"] == "steer_cua"

    r_stop = classify_voice_cua_intent("停一下")
    assert r_stop is not None and r_stop["name"] == "stop_cua"

    r_cfm = classify_voice_cua_intent("确认执行")
    assert r_cfm is not None and r_cfm["name"] == "confirm_cua" and r_cfm["arguments"]["approved"] is True

    # Dictation payloads containing greeting/question words must NOT be dropped by _QUESTION_ONLY_RE
    for utter in (
        "输入你好",
        "帮我输入谢谢",
        "输入一下这是什么",
        "点那个输入框",
        "写个测试",
        "然后把第三行的那个窗口",
        "把那个窗口关了",
        "选第二个标签页",
        "暂停播放",
        "放大一点",
    ):
        routed = classify_voice_cua_intent(utter)
        assert routed is not None and routed["name"] == "run_cua", f"Expected run_cua for {utter!r}, got {routed!r}"

    # Assistant TTS echo guard
    from skydive_agent.models.omni_bridge import is_assistant_tts_echo

    recent = [("你好呀有什么可以帮您的吗", 100.0)]
    assert is_assistant_tts_echo("好呀，有什么可以帮你。", recent, now=102.0) is True
    assert is_assistant_tts_echo("然后把第三行的那个窗口关了", recent, now=102.0) is False
    assert is_assistant_tts_echo("好呀，有什么可以帮你。", recent, now=115.0) is False


def test_direct_type_fast_path_and_ui_focus_tag():
    from skydive_agent.actions.ui_tree import UIElementNode, format_ui_elements_summary
    from skydive_agent.sidecar.fast_path import is_follow_up_input_intent, match_direct_type_commands

    c1 = match_direct_type_commands("输入你好。")
    assert c1 is not None and len(c1) == 1 and c1[0].verb == "type" and c1[0].args["text"] == "你好"

    c2 = match_direct_type_commands('输入"你好。"')
    assert c2 is not None and len(c2) == 1 and c2[0].args["text"] == "你好。"

    c3 = match_direct_type_commands("帮我输入 hello world 并回车")
    assert c3 is not None and len(c3) == 2
    assert c3[0].verb == "type" and c3[0].args["text"] == "hello world"
    assert c3[1].verb == "press" and c3[1].args["keys"] == ["enter"]

    # Compound intents naming a UI target must stay on System 2 VLM
    assert match_direct_type_commands("在搜索框输入天气") is None
    assert match_direct_type_commands("点击输入框并输入你好") is None
    assert match_direct_type_commands("打开记事本输入你好") is None
    assert match_direct_type_commands("输入天气然后搜索") is None

    assert is_follow_up_input_intent("输入测试文本") is True
    assert is_follow_up_input_intent("按回车") is True
    assert is_follow_up_input_intent("打开浏览器") is False

    # UI tree marks focused input box explicitly for VLM grounding
    summary = format_ui_elements_summary(
        [
            UIElementNode(role="textfield", label="搜索", cx=500, cy=120, focused=True),
            UIElementNode(role="button", label="提交", cx=620, cy=120, focused=False),
        ],
        display_bounds=(0.0, 0.0, 1000.0, 1000.0),
        coord_space="1000",
    )
    assert '- @e1 textfield "搜索" @(500,120) [focused]' in summary
    assert '- @e2 button "提交" @(620,120)\n' in summary or summary.endswith('- @e2 button "提交" @(620,120)\n')


def test_sidecar_full_duplex_click_then_type_chaining_and_fast_fallback(tmp_path: Path):
    llm = _ScriptedSlowLLM(step_delay_s=0.25)
    app = _make_test_app(tmp_path, llm=llm)
    with TestClient(app) as client:
        with client.websocket_connect("/v1/sidecar") as ws:
            _ = ws.receive_json()  # initial idle

            # 1. mode="fast" on a visual click command must gracefully fall back to System 2 VLM instead of failing
            ws.send_json({"type": "user_intent", "id": "t_click_1", "text": "点一下这个输入框", "mode": "fast"})
            # Wait until Turn 1 starts, then IMMEDIATELY fire Turn 2 "输入你好世界" mid-flight (full-duplex!)
            for _ in range(8):
                m = ws.receive_json()
                if m.get("type") == "task_event" and m.get("taskId") == "t_click_1" and m.get("event") == "started":
                    break

            ws.send_json({"type": "user_intent", "id": "t_type_2", "text": "输入你好世界。", "mode": "auto"})

            events = []
            for _ in range(40):
                m = ws.receive_json()
                events.append(m)
                if any(
                    e.get("type") == "task_event" and e.get("taskId") == "t_type_2" and e.get("event") == "completed"
                    for e in events
                ):
                    break

            # Turn 1 must have COMPLETED (NOT aborted!) and clicked; Turn 2 must have typed "你好世界" via fast path
            assert any(
                e.get("type") == "task_event" and e.get("taskId") == "t_click_1" and e.get("event") == "completed"
                for e in events
            ), f"Turn 1 click was unexpectedly aborted or failed: {events}"
            assert not any(
                e.get("type") == "task_event" and e.get("taskId") == "t_click_1" and e.get("event") == "aborted"
                for e in events
            )
            assert any(
                e.get("type") == "task_event" and e.get("taskId") == "t_type_2" and e.get("event") == "completed"
                for e in events
            )
            verbs = [(cmd.verb, cmd.args) for cmd in app.state.test_executor.executed]
            assert any(v == "click" for v, _ in verbs)
            assert any(v == "type" and a.get("text") == "你好世界" for v, a in verbs)
            # Turn 2 used System 1 direct-type fast path (no extra VLM confusion call needed!)
            assert llm.call_count == 1


def test_sidecar_preserves_say_reply_on_completed_and_broad_stop_intents(tmp_path: Path):
    from skydive_agent.models.omni_bridge import classify_voice_cua_intent

    # Natural stop phrases caught by stop_cua, while dictation "输入停止" stays run_cua
    for stop_utt in ("但是不需要你干啥了，直接停掉了", "action也停掉", "别等了停下来"):
        r = classify_voice_cua_intent(stop_utt)
        assert r is not None and r["name"] == "stop_cua", f"Expected stop_cua for {stop_utt!r}, got {r!r}"
    r_type_stop = classify_voice_cua_intent("输入停止")
    assert r_type_stop is not None and r_type_stop["name"] == "run_cua"

    class _SayOnlyLLM:
        last_usage: dict[str, Any] = {}
        last_ttft_ms: float | None = 5.0

        def for_session(self, _sid: str) -> "_SayOnlyLLM":
            return self

        async def stream_fast_action(self, _messages: list[dict[str, Any]]) -> AsyncIterator[str]:
            yield 'say "今天你共用了 17,035,626 Tokens，消费 ¥2.91。"\n'
            yield 'done "已告知今日用量"\n'

        async def reflect_low_thinking(self, _messages: list[dict[str, Any]]) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({"task_completed": True, "should_continue": False, "next_action_plan": ""}),
                elapsed_ms=2.0,
            )

        async def aclose(self) -> None:
            return None

    app = _make_test_app(tmp_path, llm=_SayOnlyLLM())
    with TestClient(app) as client:
        with client.websocket_connect("/v1/sidecar") as ws:
            _ = ws.receive_json()
            ws.send_json({"type": "user_intent", "id": "t_say_1", "text": "帮我看一下今天用了多少token", "mode": "auto"})
            completed_ev = None
            for _ in range(15):
                m = ws.receive_json()
                if m.get("type") == "task_event" and m.get("taskId") == "t_say_1" and m.get("event") == "completed":
                    completed_ev = m
                    break
            assert completed_ev is not None
            assert "17,035,626 Tokens" in completed_ev["message"]
            assert completed_ev.get("reply") == "今天你共用了 17,035,626 Tokens，消费 ¥2.91。"



