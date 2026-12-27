"""`skydive_session` 拆分子模块的独立单元测试与向后兼容校验。

覆盖模块：
  - `overlay_ink.py`：坐标裁剪缩放、覆盖层负载构建、几何墨迹平滑与语义色板边界；
  - `command_translator.py`：动作线到客户端线协议翻译与边界校验；
  - `wire_executor.py`：overlay 免 ACK、ACK 超时/断连、权限缺失回退、dry-run、虚拟光标与 Android 涟漪；
  - `session_audio.py`：噪声/未完前缀过滤、PCM16 重采样、PTT 缓冲、取消代数与异常恢复；
  - `session_screen.py`：64 帧滑动缓存、精确 seq 绑定、按需新鲜截屏成功/超时/断连、活跃流与退避巡屏；
  - `session_events.py`：任务台账状态机与 `EngineEvent` 转发；
  - `skydive_session.py`：全部历史符号向后兼容导出与 monkeypatch 穿透链路。
"""
from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from PIL import Image

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api import (
    command_translator,
    overlay_ink,
    session_audio,
    session_events,
    session_screen,
    skydive_session,
    wire_executor,
)
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, VADConfig
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent, ScreenFrame


def _make_jpeg(w: int = 320, h: int = 180, color: tuple[int, int, int] = (30, 50, 70)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


class _FakeWireSession:
    """面向 `SkydiveWireExecutor` 的轻量测试会话桩对象。"""

    def __init__(
        self,
        *,
        mode: str = "drive",
        target: str = "macos",
        coord_space: str = "pixel",
        virtual_cursor: bool = False,
        capabilities: set[str] | None = None,
        latest_app_frame: ScreenFrame | None = None,
        reply: dict[str, Any] | None = None,
        ttft_ms: float | None = 12.3,
        asr_ms: float | None = 45.6,
    ) -> None:
        self.mode = mode
        self._target = target
        self.display_id = 2
        self.latest_app_frame = latest_app_frame
        self.latest_app_seq = latest_app_frame.seq if latest_app_frame else 0
        self.client_capabilities = set(capabilities or set())
        self._reply = reply
        self._asr_ms = asr_ms
        self._cmd_counter = 0
        self.emitted: list[tuple[str, dict[str, Any]]] = []
        self.labels: list[tuple[str, str | None]] = []
        self.requested: list[tuple[str, dict[str, Any], float]] = []
        self.notes: list[str] = []
        self.fast_said_count = 0
        self._realtime = None

        cfg = AppConfig(
            agent=AgentConfig(
                coord_space=coord_space,
                virtual_cursor=virtual_cursor,
                dry_run=(mode == "dry-run"),
            )
        )
        self.runtime = SimpleNamespace(
            cfg=cfg,
            llm=SimpleNamespace(last_ttft_ms=ttft_ms),
        )
        self.base_runtime = self.runtime

    def _resolved_target(self) -> str:
        return self._target

    def next_cmd_id(self) -> str:
        self._cmd_counter += 1
        return f"c_{self._cmd_counter:04d}"

    async def emit(self, kind: str, **data: Any) -> None:
        self.emitted.append((kind, data))

    async def set_label(self, label: str, detail: str | None = None) -> None:
        self.labels.append((label, detail))

    async def request_cmd(self, cmd_id: str, item: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any] | None:
        self.requested.append((cmd_id, item, timeout))
        return self._reply

    def consume_asr_elapsed_ms(self) -> float | None:
        val = self._asr_ms
        self._asr_ms = None
        return val

    def mark_fast_said(self) -> None:
        self.fast_said_count += 1

    def append_task_note(self, note: str) -> None:
        self.notes.append(note)


# ---------------------------------------------------------------------------
# 1. overlay_ink.py 单元测试
# ---------------------------------------------------------------------------


def test_overlay_ink_frame_size_and_coord_clamping() -> None:
    assert overlay_ink.frame_size(None) == (overlay_ink.DEFAULT_FRAME_WIDTH, overlay_ink.DEFAULT_FRAME_HEIGHT)
    assert overlay_ink.frame_size(ScreenFrame(jpeg_bytes=b"", width=0, height=-5)) == (1470, 956)
    assert overlay_ink.frame_size(ScreenFrame(jpeg_bytes=b"", width=1920, height=1080)) == (1920, 1080)

    # normalized 与 pixel 坐标裁剪边界
    assert overlay_ink.pixel_coord(-50, 800, "normalized") == 0
    assert overlay_ink.pixel_coord(1000, 800, "normalized") == 799
    assert overlay_ink.pixel_coord(1500, 800, "normalized") == 799
    assert overlay_ink.pixel_coord(-10, 800, "pixel") == 0
    assert overlay_ink.pixel_coord(9999, 800, "pixel") == 799

    # 模型缩放帧 -> 高分采集帧等比缩放
    assert overlay_ink.scale_axis_coord(320, 1280, 640, "pixel") == 640
    assert overlay_ink.scale_axis_coord(500, 1280, 640, "normalized") == 640

    # 归一化坐标夹紧到 [0.0, 1.0]
    assert overlay_ink.normalize_axis_coord(-20, 640, "pixel") == 0.0
    assert overlay_ink.normalize_axis_coord(1000, 640, "pixel") == 1.0
    assert overlay_ink.normalize_axis_coord(250, 640, "normalized") == pytest.approx(0.25)


def test_overlay_ink_payload_all_shapes_and_styles() -> None:
    app_frame = ScreenFrame(jpeg_bytes=b"", width=1600, height=1000)
    model_frame = ScreenFrame(jpeg_bytes=b"", width=800, height=500)

    # clear 与 caption 不附带帧宽高
    clear_p = overlay_ink.build_ink_payload(ActionCommand("clear", {}, "clear"), app_frame, "pixel")
    assert clear_p == {"shape": "clear", "params": {}}

    cap_p = overlay_ink.build_ink_payload(
        ActionCommand("caption", {"text": "正在高亮按钮", "ttl": 2500, "color": "sky"}, 'caption "正在高亮按钮"'),
        app_frame,
        "pixel",
    )
    assert cap_p == {
        "shape": "caption",
        "color": "sky",
        "ttl_ms": 2500,
        "params": {"text": "正在高亮按钮"},
    }

    # label：检查默认 bg=True、显式 bg=False 以及模型帧等比映射
    lbl_cmd = ActionCommand("label", {"x": 400, "y": 250, "text": "按钮", "color": "mint"}, "label 400 250 按钮")
    lbl_p = overlay_ink.build_ink_payload(lbl_cmd, app_frame, "pixel", model_frame=model_frame)
    assert lbl_p["color"] == "mint"
    assert lbl_p["params"] == {
        "text": "按钮",
        "frame_w": 1600,
        "frame_h": 1000,
        "x": 800,
        "y": 500,
        "nx": pytest.approx(0.5),
        "ny": pytest.approx(0.5),
        "bg": True,
    }

    # pen：省略 width 时不写入 width 字段，传入 width 时原样透传
    pen_no_w = ActionCommand("pen", {"points": [[0, 0], [800, 500]], "color": "#112233"}, "pen")
    p1 = overlay_ink.build_ink_payload(pen_no_w, app_frame, "pixel", model_frame=model_frame)
    assert "width" not in p1["params"]
    assert p1["params"]["points"] == [[0, 0], [1599, 999]]

    marker_w = ActionCommand("marker", {"points": [[500, 500], [1000, 1000]], "width": 12.5, "ttl": 900}, "marker")
    p2 = overlay_ink.build_ink_payload(marker_w, app_frame, "normalized")
    assert p2["ttl_ms"] == 900
    assert p2["params"]["width"] == 12.5
    assert p2["params"]["norm_points"] == [[0.5, 0.5], [1.0, 1.0]]


def test_overlay_ink_stroke_geometry_and_semantic_palette() -> None:
    frame = ScreenFrame(jpeg_bytes=b"", width=1000, height=1000)

    # circle：分段数下限 16 / 上限 72，半径下限 2.0，语义色 gold
    c_min = ActionCommand("circle", {"cx": 500, "cy": 500, "r": 0.1, "segments": 4}, "circle")
    pts_min, col_min, fw, fh = overlay_ink.build_ink_stroke(c_min, frame, "pixel")
    assert (fw, fh, col_min) == (1000, 1000, "gold")
    assert len(pts_min) == 17  # 16 segments + 闭合终点
    assert pts_min[0] == pts_min[-1]
    assert pts_min[0][0] == pytest.approx(502.0, abs=0.2)

    c_max = ActionCommand("circle", {"cx": 500, "cy": 500, "r": 50, "segments": 200}, "pixel")
    pts_max, _, _, _ = overlay_ink.build_ink_stroke(c_max, frame, "pixel")
    assert len(pts_max) == 73  # 夹紧到 72 段

    # ellipse：上半区花瓣为 rose，下半区小椭圆叶片为 emerald
    petal = ActionCommand("ellipse", {"cx": 500, "cy": 300, "rx": 40, "ry": 70, "angle": 45}, "ellipse")
    pts_petal, col_petal, _, _ = overlay_ink.build_ink_stroke(petal, frame, "pixel")
    assert col_petal == "rose" and len(pts_petal) == 37

    leaf = ActionCommand("ellipse", {"cx": 500, "cy": 720, "rx": 30, "ry": 50, "angle": -30}, "ellipse")
    _, col_leaf, _, _ = overlay_ink.build_ink_stroke(leaf, frame, "pixel")
    assert col_leaf == "emerald"

    # stroke：纵向向下延伸为 emerald，横向或单点为 sky；未知动词返回空集
    stem = ActionCommand("stroke", {"points": [[500, 400], [505, 550], [510, 700]]}, "stroke")
    pts_stem, col_stem, _, _ = overlay_ink.build_ink_stroke(stem, frame, "pixel")
    assert col_stem == "emerald" and len(pts_stem) > 3

    horiz = ActionCommand("stroke", {"points": [[100, 300], [600, 310]]}, "stroke")
    _, col_horiz, _, _ = overlay_ink.build_ink_stroke(horiz, frame, "pixel")
    assert col_horiz == "sky"

    single = ActionCommand("stroke", {"points": [[100, 200]]}, "stroke")
    _, col_single, _, _ = overlay_ink.build_ink_stroke(single, frame, "pixel")
    assert col_single == "sky"

    unknown = ActionCommand("click", {"x": 10, "y": 20}, "click 10 20")
    assert overlay_ink.build_ink_stroke(unknown, frame, "pixel") == ([], "sky", 1000, 1000)

    # normalized 模式越界坐标应夹紧在画布内
    norm_s = ActionCommand("stroke", {"points": [[-50, 0], [1200, 1000]]}, "stroke")
    pts_norm, _, _, _ = overlay_ink.build_ink_stroke(norm_s, frame, "normalized")
    assert pts_norm[0] == [0.0, 0.0] and pts_norm[-1] == [1000.0, 1000.0]


# ---------------------------------------------------------------------------
# 2. command_translator.py 单元测试
# ---------------------------------------------------------------------------


def test_translate_pointer_and_keyboard_commands_boundaries() -> None:
    app_frame = ScreenFrame(jpeg_bytes=b"", width=1280, height=800)
    model_frame = ScreenFrame(jpeg_bytes=b"", width=640, height=400)

    line, tgt = command_translator.translate_command_to_skydive(
        ActionCommand("move", {"x": 320, "y": 200}, "move 320 200"),
        app_frame,
        display_id=3,
        coord_space="pixel",
        model_frame=model_frame,
    )
    assert line == "move 640 400" and tgt == {"x": 640, "y": 400, "display": 3}

    line_mid, tgt_mid = command_translator.translate_command_to_skydive(
        ActionCommand("click", {"x": 100, "y": 50, "button": "middle"}, "click 100 50 middle"),
        app_frame,
        display_id=1,
        coord_space="pixel",
    )
    assert line_mid == "click 100 50 middle" and tgt_mid == {"x": 100, "y": 50, "display": 1}

    line_drag, tgt_drag = command_translator.translate_command_to_skydive(
        ActionCommand("drag", {"x1": 0, "y1": 0, "x2": 1000, "y2": 1000}, "drag"),
        app_frame,
        display_id=2,
        coord_space="normalized",
    )
    assert line_drag == "drag 0 0 1279 799" and tgt_drag == {"x": 0, "y": 0, "display": 2}

    line_scroll, tgt_scroll = command_translator.translate_command_to_skydive(
        ActionCommand("scroll", {"x": 500, "y": 500, "dx": -10, "dy": 240}, "scroll"),
        app_frame,
        coord_space="normalized",
    )
    assert line_scroll == "scroll 640 400 -10 240" and tgt_scroll == {"x": 640, "y": 400, "display": 0}

    # type / press / hotkey / wait / done 边界
    assert command_translator.translate_command_to_skydive(ActionCommand("type", {"text": ""}, "type"), app_frame) == (None, None)
    assert command_translator.translate_command_to_skydive(
        ActionCommand("type", {"text": '你好 "世界"'}, "type"), app_frame
    ) == ('type "你好 \\"世界\\""', None)

    assert command_translator.translate_command_to_skydive(ActionCommand("press", {"keys": ["  "]}, "press"), app_frame) == (None, None)
    assert command_translator.translate_command_to_skydive(
        ActionCommand("hotkey", {"keys": [" Ctrl ", "Shift", "P"]}, "hotkey"), app_frame
    ) == ("press ctrl+shift+p", None)

    assert command_translator.translate_command_to_skydive(ActionCommand("wait", {"ms": -50}, "wait"), app_frame) == ("wait 0", None)
    assert command_translator.translate_command_to_skydive(ActionCommand("wait", {"ms": 99999}, "wait"), app_frame) == ("wait 10000", None)
    assert command_translator.translate_command_to_skydive(ActionCommand("done", {"text": "完成"}, "done"), app_frame) == ('done "完成"', None)


def test_translate_overlay_and_brain_local_verbs() -> None:
    frame = ScreenFrame(jpeg_bytes=b"", width=1000, height=500)
    lbl = ActionCommand("label", {"x": 200, "y": 100, "text": "注释", "color": "amber", "bg": False, "ttl": 1500}, "label")
    wire, tgt = command_translator.translate_command_to_skydive(lbl, frame, coord_space="pixel")
    assert wire == 'label 200 100 "注释" color=amber bg=off ttl=1500' and tgt is None

    for local_verb in ("open_app", "open_url", "say", "noop", "escalate", "totally_unknown"):
        assert command_translator.translate_command_to_skydive(
            ActionCommand(local_verb, {"text": "x"}, local_verb), frame
        ) == (None, None)


# ---------------------------------------------------------------------------
# 3. wire_executor.py 单元测试
# ---------------------------------------------------------------------------


def test_wire_executor_overlay_streams_without_ack_even_in_dry_run_and_no_frame() -> None:
    sess = _FakeWireSession(mode="dry-run", latest_app_frame=None)
    ex = wire_executor.SkydiveWireExecutor(sess)

    async def _run() -> None:
        r1 = await ex.execute(ActionCommand("pen", {"points": [[10, 20], [30, 40]], "color": "sky"}, "pen"), None)
        r2 = await ex.execute(ActionCommand("caption", {"text": "说明字幕"}, "caption"), None)
        r3 = await ex.execute(ActionCommand("clear", {}, "clear"), None)
        assert r1.ok and not r1.simulated
        assert r2.ok and not r2.simulated
        assert r3.ok and not r3.simulated

    asyncio.run(_run())
    assert sess.requested == []  # 覆盖层永不走 ACK 通道
    assert [k for k, _ in sess.emitted] == ["ink.draw", "ink.draw", "ink.draw"]
    assert [d["shape"] for _, d in sess.emitted] == ["pen", "caption", "clear"]
    assert sess.notes == ["说明字幕"]


def test_wire_executor_timeout_or_disconnect_ack_reports_failure_and_clock() -> None:
    frame = ScreenFrame(jpeg_bytes=b"", width=1000, height=600, seq=9)
    # reply=None 模拟超时或客户端断连导致挂起 Future 返回 None
    sess = _FakeWireSession(mode="drive", latest_app_frame=frame, reply=None, ttft_ms=19.4, asr_ms=88.2)
    ex = wire_executor.SkydiveWireExecutor(sess, cmd_timeout_s=0.1)

    res = asyncio.run(ex.execute(ActionCommand("click", {"x": 200, "y": 150}, "click 200 150"), frame))
    assert not res.ok
    assert res.error == "no acknowledgement"
    assert len(sess.requested) == 1
    assert sess.requested[0][1]["line"] == "click 200 150"
    assert sess.requested[0][2] == 0.1

    event_kinds = [k for k, _ in sess.emitted]
    assert "computer.safety.started" in event_kinds
    assert "computer.safety.finished" in event_kinds
    clock = dict(sess.emitted)["clock.report"]
    assert clock["asr_ms"] == 88.2
    assert clock["inf"] == 19.4
    assert clock["app"] is None and clock["fb"] is None


@pytest.mark.parametrize("err_code", ["no_frame_mapping", "accessibility_not_granted"])
@pytest.mark.parametrize("mode", ["drive", "dry-run"])
def test_wire_executor_fallback_behavior_on_client_error(err_code: str, mode: str) -> None:
    frame = ScreenFrame(jpeg_bytes=b"", width=800, height=600, seq=5)
    sess = _FakeWireSession(
        mode=mode,
        target="windows",
        latest_app_frame=frame,
        reply={"ok": False, "error": err_code, "exec_ms": 4.2},
    )
    fake_local = SimpleNamespace(
        execute=AsyncMock(return_value=ActionResult(command=ActionCommand("click", {}, "click"), ok=True))
    )
    ex = wire_executor.SkydiveWireExecutor(sess, platform_executor_factory=lambda **_kw: fake_local)

    res = asyncio.run(ex.execute(ActionCommand("click", {"x": 100, "y": 100}, "click 100 100"), frame))
    clock = dict(sess.emitted)["clock.report"]
    if mode == "drive":
        assert res.ok is True and res.error is None
        fake_local.execute.assert_awaited_once()
        assert clock["fb"] is not None and clock["fb"] >= 0.0
    else:
        assert res.ok is False and res.error == err_code and res.simulated is True
        fake_local.execute.assert_not_awaited()
        assert clock["fb"] is None


def test_wire_executor_virtual_cursor_drawing_and_android_touch_ripple() -> None:
    frame = ScreenFrame(jpeg_bytes=b"", width=1000, height=500, seq=3)

    # 1. 桌面模式：circle 发送 cursor.move + ink.draw(path)，dry-run 跳过本地鼠标绘制
    desk_sess = _FakeWireSession(
        mode="dry-run",
        target="macos",
        virtual_cursor=True,
        capabilities={"virtual_cursor"},
        latest_app_frame=frame,
    )
    desk_ex = wire_executor.SkydiveWireExecutor(desk_sess)
    res_circle = asyncio.run(desk_ex.execute(ActionCommand("circle", {"cx": 400, "cy": 250, "r": 30}, "circle"), frame))
    assert res_circle.ok and res_circle.simulated
    assert [k for k, _ in desk_sess.emitted] == ["cursor.move", "ink.draw"]
    assert desk_sess.emitted[1][1]["shape"] == "path"
    assert desk_sess.emitted[1][1]["color"] == "gold"

    # 2. Android 模式：直接本地执行并发送 touch.ripple，不发 computer.commands
    android_sess = _FakeWireSession(mode="drive", target="android", latest_app_frame=None)
    adb_local = SimpleNamespace(
        execute=AsyncMock(return_value=ActionResult(command=ActionCommand("drag", {}, "drag"), ok=True))
    )
    android_ex = wire_executor.SkydiveWireExecutor(android_sess, platform_executor_factory=lambda **_kw: adb_local)
    res_drag = asyncio.run(
        android_ex.execute(ActionCommand("drag", {"x1": 100, "y1": 100, "x2": 500, "y2": 250}, "drag"), frame)
    )
    assert res_drag.ok
    assert android_sess.requested == []
    adb_local.execute.assert_awaited_once()
    assert android_sess.emitted == [("touch.ripple", {"nx": 0.5, "ny": 0.5})]


def test_wire_executor_say_open_and_noop_paths() -> None:
    sess = _FakeWireSession(mode="dry-run")
    ex = wire_executor.SkydiveWireExecutor(sess)

    async def _run() -> None:
        r_noop = await ex.execute(ActionCommand("noop", {}, "noop"), None)
        r_say = await ex.execute(ActionCommand("say", {"text": "任务已完成"}, 'say "任务已完成"'), None)
        r_app = await ex.execute(ActionCommand("open_app", {"text": "Safari"}, 'open_app "Safari"'), None)
        r_url = await ex.execute(ActionCommand("open_url", {"text": "https://example.com"}, "open_url"), None)
        assert r_noop.ok and r_noop.simulated and r_noop.elapsed_ms == 0.0
        assert r_say.ok and not r_say.simulated
        assert r_app.ok and r_app.simulated
        assert r_url.ok and r_url.simulated

    asyncio.run(_run())
    assert sess.fast_said_count == 1
    assert sess.notes == ["任务已完成"]
    assert [d["text"] for k, d in sess.emitted if k == "say"] == [
        "任务已完成",
        "Opening Safari",
        "Opening https://example.com",
    ]


# ---------------------------------------------------------------------------
# 4. session_audio.py 单元测试
# ---------------------------------------------------------------------------


def test_audio_filler_partial_prefix_and_resampler() -> None:
    assert session_audio.is_voice_filler("") is True
    assert session_audio.is_voice_filler("嗯...") is True
    assert session_audio.is_voice_filler("okay!") is True
    assert session_audio.is_voice_filler("สวัสดี") is True  # 短串非中日英拉丁字符幻觉
    assert session_audio.is_voice_filler("打开设置页面") is False
    assert session_audio.is_voice_filler("open chrome") is False

    assert session_audio.is_incomplete_partial_prefix("你好，帮我把") is True
    assert session_audio.is_incomplete_partial_prefix("你好帮我打开浏览器") is False

    # 重采样边界：等采样率、极短字节与 24k->16k
    raw_short = b"\x01\x02"
    assert session_audio.resample_pcm16(raw_short, 24000, 16000) == raw_short
    pcm = (np.sin(np.linspace(0, 6.28, 240)) * 10000).astype(np.int16).tobytes()
    assert session_audio.resample_pcm16(pcm, 16000, 16000) == pcm
    down = session_audio.resample_pcm16(pcm, 24000, 16000)
    assert len(down) == 160 * 2


def test_session_audio_processor_ptt_discard_and_error_recovery() -> None:
    async def _run() -> None:
        started: list[tuple[str, str]] = []
        emitted: list[tuple[str, dict[str, Any]]] = []
        labels: list[tuple[str, str | None]] = []
        soft_pauses: list[bool] = []
        vad_reset = Mock()

        class _StubASR:
            def __init__(self, mode: str) -> None:
                self.mode = mode

            async def transcribe(self, _pcm: bytes, _sr: int) -> Any:
                if self.mode == "error":
                    raise RuntimeError("asr backend down")
                if self.mode == "filler":
                    return SimpleNamespace(text="嗯。", elapsed_ms=15.0)
                return SimpleNamespace(text="帮我点击保存", elapsed_ms=33.3)

        stub_asr = _StubASR("ok")
        fake_session = SimpleNamespace(
            live_on=False,
            _utterance_emitted_ink=False,
            latest_app_frame=None,
            runtime=SimpleNamespace(
                cfg=AppConfig(vad=VADConfig(sample_rate=16000)),
                vad=SimpleNamespace(reset=vad_reset, in_speech=False, feed=lambda _b: []),
                asr=stub_asr,
                _state="idle",
                set_soft_pause=lambda flag: soft_pauses.append(flag),
            ),
            _realtime_active=lambda: False,
            _resolved_target=lambda: "windows",
            emit=AsyncMock(side_effect=lambda k, **d: emitted.append((k, d))),
            set_label=AsyncMock(side_effect=lambda l, detail=None: labels.append((l, detail))),
            _start_task=AsyncMock(side_effect=lambda t, source: started.append((t, source))),
        )
        proc = session_audio.SessionAudioProcessor(fake_session)
        fake_session._spawn_asr_job = proc.spawn_asr_job
        fake_session._spawn_partial_asr_job = proc.spawn_partial_asr_job

        # 奇数长度音频块被忽略；合法偶数长度写入 PTT 缓冲
        await proc.handle_pcm24k_chunk(b"\x01\x02\x03")
        assert len(proc.ptt_audio) == 0
        await proc.handle_pcm24k_chunk(b"\x00\x10" * 120)
        assert len(proc.ptt_audio) == 240

        # 1) flush_ptt_audio 正常提交并记录耗时
        await proc.flush_ptt_audio()
        assert len(proc.ptt_audio) == 0
        await asyncio.gather(*list(proc.asr_tasks))
        assert started == [("帮我点击保存", "voice")]
        assert proc.consume_asr_elapsed_ms() == 33.3
        assert proc.consume_asr_elapsed_ms() is None

        # 2) ASR 仅返回填充词时跳过任务启动并解除软暂停
        stub_asr.mode = "filler"
        proc.spawn_asr_job(b"\x00\x00" * 160)
        await asyncio.gather(*list(proc.asr_tasks))
        assert len(started) == 1
        assert soft_pauses[-1] is False

        # 3) ASR 报错时上报 audio 错误事件并恢复标签
        stub_asr.mode = "error"
        proc.spawn_asr_job(b"\x00\x00" * 160)
        await asyncio.gather(*list(proc.asr_tasks))
        assert any(k == "error" and d["code"] == "audio" for k, d in emitted)

        # 4) discard_pending_speech 递增代数、清空 PTT 并重置 VAD
        proc.ptt_audio.extend(b"1234")
        gen_before = proc.speech_cancel_gen
        proc.discard_pending_speech()
        assert proc.speech_cancel_gen == gen_before + 1
        assert len(proc.ptt_audio) == 0
        vad_reset.assert_called_once()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. session_screen.py 单元测试
# ---------------------------------------------------------------------------


def test_screen_manager_ring_eviction_meta_binding_and_fresh_frame() -> None:
    async def _run() -> None:
        emitted: list[tuple[str, dict[str, Any]]] = []
        fake_session = SimpleNamespace(
            live_on=True,
            mode="drive",
            client_capabilities={"fresh_frame"},
            _asr_in_flight=0,
            _resolved_target=lambda: "windows",
            runtime=SimpleNamespace(
                cfg=AppConfig(agent=AgentConfig(dry_run=False)),
                is_idle=True,
            ),
            emit=AsyncMock(side_effect=lambda k, **d: emitted.append((k, d))),
        )
        mgr = session_screen.SessionScreenManager(fake_session, fresh_frame_timeout_s=0.05)

        # 非法 JPEG 字节不抛错也不入队
        mgr.handle_frame_bytes(1, b"not-a-jpeg")
        assert mgr.latest_app_frame is None

        # 注入 70 帧，缓存上限维持 64 帧
        jpg = _make_jpeg(320, 180)
        for seq in range(1, 71):
            mgr.handle_frame_bytes(seq, jpg)
        assert len(mgr.app_frames_by_seq) == 64
        assert 1 not in mgr.app_frames_by_seq and 70 in mgr.app_frames_by_seq
        assert mgr.latest_app_seq == 70
        assert mgr.resolve_frame_for_meta(70) is not None
        assert mgr.resolve_frame_for_meta(999) is None
        assert mgr.resolve_frame_for_meta(None) is mgr.latest_app_frame
        assert mgr.resolve_frame_for_meta(True) is mgr.latest_app_frame  # bool 非纯 int

        # 按需新鲜截屏：成功路径
        async def _reply_soon() -> None:
            while not mgr.fresh_frame_futures:
                await asyncio.sleep(0.005)
            req_id = next(iter(mgr.fresh_frame_futures))
            mgr.handle_frame_bytes(71, _make_jpeg(320, 180, (200, 10, 10)))
            mgr.handle_frame_result({"request_id": req_id, "ok": True, "seq": 71})

        task = asyncio.create_task(_reply_soon())
        fresh = await mgr.capture_fresh_frame(71)
        await task
        assert fresh is not None and fresh.seq == 71
        assert any(k == "frame.confirmed" and d["ok"] is True and d["seq"] == 71 for k, d in emitted)

        # 按需新鲜截屏：超时路径
        timed_out = await mgr.capture_fresh_frame(72)
        assert timed_out is None
        assert any(k == "frame.confirmed" and d["ok"] is False and d["seq"] == 72 for k, d in emitted)
        assert not mgr.fresh_frame_futures

        # 挂起 future 断连清理
        fut: asyncio.Future[ScreenFrame | None] = asyncio.get_running_loop().create_future()
        mgr.fresh_frame_futures["fr_hang"] = fut
        mgr.cancel_pending_frame_futures()
        assert fut.done() and fut.result() is None and not mgr.fresh_frame_futures

    asyncio.run(_run())


def test_screen_manager_active_stream_and_idle_backoff_thresholds() -> None:
    async def _run() -> None:
        pushed: list[float] = []
        watch_calls: list[float] = []
        frame = ScreenFrame(jpeg_bytes=_make_jpeg(), width=800, height=500, seq=1)

        fake_rt = SimpleNamespace(
            cfg=AppConfig(
                agent=AgentConfig(
                    proactive_screen_watch=True,
                    active_stream_min_change_ratio=0.05,
                    active_stream_min_interval_s=0.0,
                    watch_min_change_ratio=0.04,
                    watch_min_interval_s=0.0,
                    watch_post_action_cooldown_s=0.0,
                )
            ),
            is_idle=False,
            vad=SimpleNamespace(in_speech=False),
            last_action_finished_at=0.0,
            push_live_stream_update=lambda *, frame, change_ratio: pushed.append(change_ratio),
            submit_screen_watch=AsyncMock(side_effect=lambda _f, change_ratio, wait: watch_calls.append(change_ratio)),
        )
        fake_session = SimpleNamespace(
            live_on=True,
            _asr_in_flight=0,
            runtime=fake_rt,
        )
        mgr = session_screen.SessionScreenManager(fake_session)
        mgr.latest_app_frame = frame

        # 活跃任务态：使用 changed_rect 计算变化比例，低于阈值忽略，达标则推送
        await mgr.maybe_trigger_screen_watch({"width": 800, "height": 500, "changed_rect": [0, 0, 10, 10]})
        assert pushed == []
        await mgr.maybe_trigger_screen_watch({"width": 800, "height": 500, "changed_rect": [0, 0, 400, 250]})
        assert pushed == [pytest.approx(0.25)]

        # 空闲态连续 3 次 noop 后，变化阈值自动抬高至 >= 0.15
        fake_rt.is_idle = True
        mgr.consecutive_watch_noops = 3
        mgr.last_watch_at = 0.0
        await mgr.maybe_trigger_screen_watch({"change_ratio": 0.10})
        assert watch_calls == []
        await mgr.maybe_trigger_screen_watch({"change_ratio": 0.22})
        assert watch_calls == [pytest.approx(0.22)]

    asyncio.run(_run())


def test_screen_estimate_frame_diff_rect_masks_clock_and_floating_bar() -> None:
    from PIL import ImageDraw

    base = Image.new("RGB", (640, 360), (20, 24, 32))
    b0 = BytesIO()
    base.save(b0, format="JPEG", quality=80)
    g0, r0, fw0, fh0, ratio0 = session_screen.estimate_frame_diff_rect(None, b0.getvalue())
    assert (fw0, fh0) == (640, 360) and r0 == [0, 0, 0, 0] and ratio0 == 0.0

    # 仅改变顶部菜单栏第 0 行与底部居中悬浮条区域，必须被完全屏蔽
    masked = base.copy()
    dm = ImageDraw.Draw(masked)
    dm.rectangle([0, 0, 639, 4], fill=(255, 255, 255))
    dm.rectangle([200, 290, 440, 355], fill=(250, 250, 250))
    bm = BytesIO()
    masked.save(bm, format="JPEG", quality=80)
    g1, r1, _, _, ratio1 = session_screen.estimate_frame_diff_rect(g0, bm.getvalue())
    assert r1 == [0, 0, 0, 0] and ratio1 == 0.0

    # 改变主工作区内容，必须检出非零外接矩形与显著变化比例
    changed = base.copy()
    ImageDraw.Draw(changed).rectangle([80, 70, 400, 230], fill=(220, 120, 40))
    bc = BytesIO()
    changed.save(bc, format="JPEG", quality=80)
    _, r2, _, _, ratio2 = session_screen.estimate_frame_diff_rect(g1, bc.getvalue())
    assert r2[2] >= 280 and r2[3] >= 140 and ratio2 > 0.15


# ---------------------------------------------------------------------------
# 6. session_events.py 单元测试
# ---------------------------------------------------------------------------


def test_session_event_bridge_task_tracker_and_runtime_events() -> None:
    async def _run() -> None:
        emitted: list[tuple[str, dict[str, Any]]] = []
        labels: list[tuple[str, str | None]] = []

        fake_session = SimpleNamespace(
            live_on=True,
            _asr_in_flight=0,
            _consecutive_watch_noops=0,
            runtime=SimpleNamespace(_state="watching", is_idle=True),
            emit=AsyncMock(side_effect=lambda k, **d: emitted.append((k, d))),
            set_label=AsyncMock(side_effect=lambda l, detail=None: labels.append((l, detail))),
        )
        bridge = session_events.SessionEventBridge(fake_session)
        fake_session._close_active_tasks = bridge.close_active_tasks

        # screen_watch 启动任务 -> noop 计数递增 -> 有效动作归零
        await bridge.on_runtime_event(EngineEvent("task.started", {"source": "screen_watch", "goal": "巡屏提示"}))
        assert bridge.active_task_id == "1"
        await bridge.on_runtime_event(EngineEvent("action.emit", {"step": 1, "verb": "noop", "raw": "noop"}))
        assert fake_session._consecutive_watch_noops == 1
        await bridge.on_runtime_event(EngineEvent("action.emit", {"step": 2, "verb": "click", "raw": "click 1 2"}))
        assert fake_session._consecutive_watch_noops == 0

        # 反思、记忆检索、bash 工具笔记记录
        await bridge.on_runtime_event(EngineEvent("history.recalling", {}))
        await bridge.on_runtime_event(EngineEvent("history.recalled", {"step": 2, "range": "5m", "matched_lines": 3, "attached_frames": 1}))
        await bridge.on_runtime_event(EngineEvent("bash.started", {}))
        await bridge.on_runtime_event(EngineEvent("bash.result", {"step": 2, "exit_code": 0, "elapsed_ms": 12, "command": "echo ok"}))
        await bridge.on_runtime_event(
            EngineEvent(
                "reflection.json",
                {"step": 2, "elapsed_ms": 9, "decision": {"task_completed": False, "should_continue": True, "next_action_plan": "继续点击"}},
            )
        )
        assert len(bridge.tasks["1"]["notes"]) == 3

        # task.completed(max_steps) 映射为 stopped + max_steps
        await bridge.on_runtime_event(EngineEvent("task.completed", {"status": "max_steps"}))
        assert bridge.active_task_id is None
        outcomes = [d for k, d in emitted if k == "task.outcome"]
        assert outcomes[-1] == {"task_id": "1", "state": "stopped", "outcome": "max_steps", "reason": "max_steps"}

        # task.stopped(superseded) 与 error 事件收敛
        await bridge.open_task("任务2")
        await bridge.on_runtime_event(EngineEvent("task.stopped", {"reason": "superseded_by_new_input"}))
        assert [d for k, d in emitted if k == "task.outcome"][-1]["outcome"] == "superseded"

        await bridge.open_task("任务3")
        await bridge.on_runtime_event(EngineEvent("error", {"stage": "llm", "message": "upstream 502", "goal": "任务3"}))
        assert any(k == "error" and d["code"] == "llm" for k, d in emitted)
        assert [d for k, d in emitted if k == "task.outcome"][-1]["outcome"] == "error"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. skydive_session.py 向后兼容导出与 monkeypatch 穿透验证
# ---------------------------------------------------------------------------


def test_skydive_session_backward_compatible_exports_and_monkeypatch(tmp_path, monkeypatch) -> None:
    # 1) 验证全部历史模块级符号保持导出并与子模块同源
    assert skydive_session._frame_size is overlay_ink.frame_size
    assert skydive_session._pixel is overlay_ink.pixel_coord
    assert skydive_session._ink_payload is overlay_ink.build_ink_payload
    assert skydive_session._build_ink_stroke is overlay_ink.build_ink_stroke
    assert skydive_session.translate_command_to_skydive is command_translator.translate_command_to_skydive
    assert skydive_session._SkydiveWireExecutor is wire_executor.SkydiveWireExecutor
    assert skydive_session.SkydiveWireExecutor is wire_executor.SkydiveWireExecutor
    assert skydive_session.resample_pcm16 is session_audio.resample_pcm16
    assert skydive_session._is_voice_filler is session_audio.is_voice_filler
    assert skydive_session._is_incomplete_partial_prefix is session_audio.is_incomplete_partial_prefix
    assert skydive_session._VOICE_FILLERS is session_audio.VOICE_FILLERS
    assert skydive_session._INCOMPLETE_PARTIAL_PREFIXES is session_audio.INCOMPLETE_PARTIAL_PREFIXES
    assert skydive_session._CJK_OR_LATIN_RE is session_audio.CJK_OR_LATIN_RE
    assert skydive_session.MEDIA_HEADER.format == ">BdI"
    assert skydive_session.MODES == {"dry-run", "background", "drive"}

    # 2) 验证对 skydive_session 上符号的 monkeypatch 可穿透到拆出子模块执行链
    cfg = AppConfig(vad=VADConfig(backend="energy"), agent=AgentConfig(dry_run=False, device_target="auto"))
    cfg.context.runs_dir = str(tmp_path)
    rt = SkyDiveRuntime(cfg, llm=SimpleNamespace(last_ttft_ms=5.0), asr=MockASR())
    sess = skydive_session.SkydiveAppSession(None, rt)  # type: ignore[arg-type]
    sess.mode = "drive"
    sess.emit = AsyncMock()
    sess.set_label = AsyncMock()
    sess.request_cmd = AsyncMock(return_value={"ok": True, "exec_ms": 2.0})
    frame = ScreenFrame(jpeg_bytes=_make_jpeg(), width=800, height=500, seq=1)
    sess.latest_app_frame = frame

    custom_translator = Mock(return_value=("click 11 22", {"x": 11, "y": 22, "display": 0}))
    custom_ink = Mock(return_value={"shape": "pen", "params": {"patched": True}})
    custom_resampler = Mock(return_value=b"\x00\x00" * 160)
    custom_macos_cap = Mock(return_value=ScreenFrame(jpeg_bytes=_make_jpeg(), width=900, height=600, seq=7))
    monkeypatch.setattr(skydive_session, "translate_command_to_skydive", custom_translator)
    monkeypatch.setattr(skydive_session, "_ink_payload", custom_ink)
    monkeypatch.setattr(skydive_session, "resample_pcm16", custom_resampler)
    monkeypatch.setattr(skydive_session, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(skydive_session, "capture_macos_screen", custom_macos_cap)

    async def _check() -> None:
        await sess._wire_executor.execute(ActionCommand("click", {"x": 1, "y": 2}, "click 1 2"), frame)
        await sess._wire_executor.execute(ActionCommand("pen", {"points": [[0, 0], [1, 1]]}, "pen"), frame)
        sess._ptt_audio.extend(b"\x00\x00" * 240)
        sess._spawn_asr_job = Mock()
        await sess._audio.flush_ptt_audio()

    asyncio.run(_check())
    custom_translator.assert_called_once()
    custom_ink.assert_called_once()
    custom_resampler.assert_called_once()
    sess._spawn_asr_job.assert_called_once()

    # 清空客户端推流帧后，验证 _provide_latest_frame 穿透调用 monkeypatch 后的 sys + capture_macos_screen
    sess.latest_app_frame = None
    captured = sess._provide_latest_frame(7)
    assert (captured.width, captured.height, captured.seq) == (900, 600, 7)
    custom_macos_cap.assert_called_once()


def test_skydive_session_disconnect_cleans_up_pending_futures(tmp_path) -> None:
    """WebSocket 断开时，必须释放所有未完成指令 ACK Future 与新鲜截屏 Future。"""

    class _DisconnectWS:
        async def accept(self) -> None:
            return None

        async def receive(self) -> dict[str, Any]:
            return {"type": "websocket.disconnect"}

        async def send_text(self, _text: str) -> None:
            return None

    async def _run() -> None:
        cfg = AppConfig(vad=VADConfig(backend="energy"), agent=AgentConfig(dry_run=True))
        cfg.context.runs_dir = str(tmp_path)
        rt = SkyDiveRuntime(cfg, llm=SimpleNamespace(aclose=AsyncMock()), asr=MockASR())
        sess = skydive_session.SkydiveAppSession(_DisconnectWS(), rt)  # type: ignore[arg-type]

        loop = asyncio.get_running_loop()
        cmd_fut: asyncio.Future[Any] = loop.create_future()
        frame_fut: asyncio.Future[Any] = loop.create_future()
        sess._pending["c_999"] = cmd_fut
        sess._fresh_frame_futures["fr_999"] = frame_fut

        await sess.run()
        assert cmd_fut.done() and cmd_fut.result() is None
        assert frame_fut.done() and frame_fut.result() is None
        assert not sess._pending and not sess._fresh_frame_futures

    asyncio.run(_run())
