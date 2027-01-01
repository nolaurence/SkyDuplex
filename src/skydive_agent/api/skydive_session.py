"""MiniSkydive Protocol v1 WebSocket 会话协调器（`/v1/session`）。

本模块保留全部历史公开与测试兼容符号，并将具体职责高内聚拆解到同目录专属子模块：
  - `overlay_ink.py`：屏幕覆盖层标注负载与 Catmull-Rom 几何墨迹构建；
  - `command_translator.py`：动作指令到客户端线协议语法翻译与坐标缩放；
  - `wire_executor.py`：`SkydiveWireExecutor` 动作执行适配器（免 ACK 覆盖层、ACK 等待、本地回退、耗时上报）；
  - `session_audio.py`：PCM16 重采样、VAD 驱动、增量抢跑 ASR 与语音噪声过滤；
  - `session_screen.py`：视频帧缓存、按需新鲜截屏、帧差检测、主动巡屏与本地轮询回退；
  - `session_events.py`：任务台账管理与 `SkyDiveRuntime` 事件到 WebSocket 的统一转发。
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import struct
import sys
import time
import uuid
from typing import Any

import numpy as np
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..actions.esc_monitor import GlobalEscMonitor
from ..actions.executor import (
    ActionExecutor,
    MacOSExecutor,
    _catmull_rom_smooth,
    capture_macos_screen,
    capture_platform_screen,
    make_platform_executor,
    normalize_device_target,
)
from ..actions.parser import match_instant_clear, match_instant_partial_prep
from ..agent.runtime import SkyDiveRuntime, _OVERLAY_VERBS
from ..context.history_store import HistoryStore
from ..llm.realtime_bridge import RealtimeSessionBridge, resolve_realtime_provider
from ..types import ActionCommand, ActionResult, EngineEvent, ScreenFrame
from .command_translator import translate_command_to_skydive
from .overlay_ink import (
    build_ink_payload as _ink_payload,
    build_ink_stroke as _build_ink_stroke,
    frame_size as _frame_size,
    pixel_coord as _pixel,
)
from .session_audio import (
    CJK_OR_LATIN_RE as _CJK_OR_LATIN_RE,
    INCOMPLETE_PARTIAL_PREFIXES as _INCOMPLETE_PARTIAL_PREFIXES,
    VOICE_FILLERS as _VOICE_FILLERS,
    SessionAudioProcessor,
    is_incomplete_partial_prefix as _is_incomplete_partial_prefix,
    is_voice_filler as _is_voice_filler,
    resample_pcm16,
)
from .session_events import SessionEventBridge
from .session_screen import SessionScreenManager, estimate_frame_diff_rect
from .wire_executor import SkydiveWireExecutor, _SkydiveWireExecutor

# 二进制媒体帧头格式：`>BdI`（kind: uint8, ts: float64, seq: uint32）
MEDIA_HEADER = struct.Struct(">BdI")
MODES = {"dry-run", "background", "drive"}


class _DelegateAttr:
    """将会话历史内部属性透明代理到对应子模块，保证单份状态与 100% 向后兼容。"""

    def __init__(self, component: str, field: str) -> None:
        self._component = component
        self._field = field

    def __get__(self, obj: Any, objtype: Any = None) -> Any:
        if obj is None:
            return self
        return getattr(getattr(obj, self._component), self._field)

    def __set__(self, obj: Any, value: Any) -> None:
        setattr(getattr(obj, self._component), self._field, value)


class SkydiveAppSession:
    """面向桌面/移动客户端的一条 `/v1/session` WebSocket 会话协调器。"""

    # 音频处理器状态代理（向后兼容历史内部字段访问）
    _ptt_audio = _DelegateAttr("_audio", "ptt_audio")
    _audio_logged_nonzero = _DelegateAttr("_audio", "audio_logged_nonzero")
    _asr_tasks = _DelegateAttr("_audio", "asr_tasks")
    _asr_in_flight = _DelegateAttr("_audio", "asr_in_flight")
    _utterance_gen = _DelegateAttr("_audio", "utterance_gen")
    _speech_cancel_gen = _DelegateAttr("_audio", "speech_cancel_gen")
    _early_dispatch_tasks = _DelegateAttr("_audio", "early_dispatch_tasks")
    _partial_asr_task = _DelegateAttr("_audio", "partial_asr_task")
    _last_partial_text = _DelegateAttr("_audio", "last_partial_text")
    _early_acted_count = _DelegateAttr("_audio", "early_acted_count")
    _early_attempt_count = _DelegateAttr("_audio", "early_attempt_count")
    _last_early_partial_len = _DelegateAttr("_audio", "last_early_partial_len")
    _pending_asr_elapsed_ms = _DelegateAttr("_audio", "pending_asr_elapsed_ms")

    # 屏幕与巡屏管理器状态代理
    latest_app_frame = _DelegateAttr("_screen", "latest_app_frame")
    latest_app_seq = _DelegateAttr("_screen", "latest_app_seq")
    _last_app_frame_at = _DelegateAttr("_screen", "last_app_frame_at")
    _app_frames_by_seq = _DelegateAttr("_screen", "app_frames_by_seq")
    _fresh_frame_futures = _DelegateAttr("_screen", "fresh_frame_futures")
    _local_watch_seq = _DelegateAttr("_screen", "local_watch_seq")
    _local_watch_prev_gray = _DelegateAttr("_screen", "local_watch_prev_gray")
    _frame_ready = _DelegateAttr("_screen", "frame_ready")
    _last_watch_at = _DelegateAttr("_screen", "last_watch_at")
    _consecutive_watch_noops = _DelegateAttr("_screen", "consecutive_watch_noops")
    _last_bg_archive_at = _DelegateAttr("_screen", "last_bg_archive_at")
    _last_live_frame_push_at = _DelegateAttr("_screen", "last_live_frame_push_at")
    _watch_paused_by_escape = _DelegateAttr("_screen", "watch_paused_by_escape")

    # 任务台账与事件转发状态代理
    _task_serial = _DelegateAttr("_events", "task_serial")
    _active_task_id = _DelegateAttr("_events", "active_task_id")
    _tasks = _DelegateAttr("_events", "tasks")
    _step_fast_said = _DelegateAttr("_events", "step_fast_said")

    def __init__(self, ws: WebSocket, base_runtime: SkyDiveRuntime) -> None:
        self.ws = ws
        self.base_runtime = base_runtime
        self.session_id = "s_" + uuid.uuid4().hex[:16]
        self._t0 = time.monotonic()
        self._send_lock = asyncio.Lock()

        self.mode: str = "dry-run"
        self.modes: set[str] = {"dry-run"}
        self.drive_consent: bool = False
        self.display_id: int = 0
        self.target_app: str | None = None
        self.status_label: str = "Listening"
        self.status_detail: str | None = None
        self.client_state: dict[str, Any] = {}
        self.live_on: bool = True
        self.client_capabilities: set[str] = set()

        self._cmd_serial: int = 0
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._local_watch_task: asyncio.Task[Any] | None = None
        self._has_emitted_ink: bool = False
        self._utterance_emitted_ink: bool = False
        self._esc_monitor: GlobalEscMonitor | None = None
        self._realtime: RealtimeSessionBridge | None = None

        # 装配高内聚子模块，并通过动态闭包绑定本模块符号以 100% 兼容外部 monkeypatch
        self._audio = SessionAudioProcessor(
            self,
            resampler=lambda pcm, src_rate, dst_rate: resample_pcm16(pcm, src_rate, dst_rate),
            filler_checker=lambda text: _is_voice_filler(text),
            partial_prefix_checker=lambda text: _is_incomplete_partial_prefix(text),
        )
        self._screen = SessionScreenManager(self, platform_getter=lambda: sys.platform)
        self._events = SessionEventBridge(self)

        # 构建会话隔离的 SkyDiveRuntime（独立 KV 记忆、历史与 VAD，复用 HTTP 连接池与 ASR 客户端）
        cfg = copy.deepcopy(base_runtime.cfg)
        cfg.agent.auto_capture_screen = False
        self._wire_executor = _SkydiveWireExecutor(
            self,
            translator=lambda *args, **kwargs: translate_command_to_skydive(*args, **kwargs),
            ink_payload_builder=lambda *args, **kwargs: _ink_payload(*args, **kwargs),
            ink_stroke_builder=lambda *args, **kwargs: _build_ink_stroke(*args, **kwargs),
            local_macos_cls=MacOSExecutor,
            platform_executor_factory=lambda *args, **kwargs: make_platform_executor(*args, **kwargs),
        )
        session_llm = (
            base_runtime.llm.for_session(self.session_id)
            if hasattr(base_runtime.llm, "for_session")
            else base_runtime.llm
        )
        memory_id = (
            cfg.context.desktop_memory_id
            if cfg.context.persistent_desktop_memory
            else self.session_id
        )
        self.runtime = SkyDiveRuntime(
            cfg,
            llm=session_llm,
            asr=base_runtime.asr,
            executor=self._wire_executor,
            history=HistoryStore.from_config(
                cfg.context,
                session_id=memory_id,
                include_legacy_sessions=cfg.context.persistent_desktop_memory,
                protected_session_ids={base_runtime.session_id},
            ),
            frame_provider=self._provide_latest_frame,
            fresh_frame_provider=self._capture_fresh_frame,
            tool_bridge=getattr(base_runtime, "tool_bridge", None),
            memory_store=getattr(base_runtime, "memory_store", None),
        )
        self.runtime.on_event(self._on_runtime_event)

    def _now(self) -> float:
        return round(time.monotonic() - self._t0, 6)

    def next_cmd_id(self) -> str:
        """分配递增的客户端指令 ID。"""
        self._cmd_serial += 1
        return f"c_{self._cmd_serial:012d}"

    def _realtime_active(self) -> bool:
        return resolve_realtime_provider(self.runtime.cfg.llm) is not None

    async def notify_config_updated(self) -> None:
        """配置热更新时同步通知已挂载的 Realtime 桥接器。"""
        if self._realtime is not None:
            await self._realtime.on_config_updated()

    def _ensure_realtime_bridge(self) -> RealtimeSessionBridge:
        """按需懒初始化 OpenAI Realtime / Gemini Live 双向桥接器。"""
        if self._realtime is None:
            async def _open_rt_task(title: str) -> None:
                await self._close_active_tasks("stopped", outcome="superseded", reason="superseded_by_new_input")
                await self._events.open_task(title, max_title_len=140)

            async def _close_rt_task(outcome: str, reason: str) -> None:
                await self._close_active_tasks(
                    "done" if outcome == "completed" else "stopped",
                    outcome=outcome,
                    reason=reason,
                )

            self._realtime = RealtimeSessionBridge(
                cfg_getter=lambda: self.runtime.cfg.llm,
                coord_space_getter=lambda: self.runtime.cfg.agent.coord_space,
                max_steps_getter=lambda: self.runtime.cfg.agent.max_steps_per_task,
                latest_frame_getter=lambda: self.latest_app_frame or self._provide_latest_frame(self.latest_app_seq),
                fresh_frame_capturer=self._capture_fresh_frame,
                action_executor=self._wire_executor.execute,
                event_emitter=self.emit,
                label_setter=self.set_label,
                on_task_open=_open_rt_task,
                on_task_close=_close_rt_task,
                pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
            )
        return self._realtime

    def _resolved_target(self) -> str:
        """解析当前会话生效的设备执行目标（macos/windows/linux/android）。"""
        return normalize_device_target(self.runtime.cfg.agent.device_target, platform_override=sys.platform)

    def _capture_local_target(self, *, max_edge: int, jpeg_quality: int, seq: int) -> ScreenFrame:
        """调用本机或 Android ADB 截屏采集后端。"""
        target = self._resolved_target()
        if target == "macos":
            return capture_macos_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
        cfg_a = self.runtime.cfg.agent
        return capture_platform_screen(
            target=target,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            seq=seq,
            adb_serial=cfg_a.adb_serial,
            adb_path=cfg_a.adb_path,
        )

    def _provide_latest_frame(self, seq: int) -> ScreenFrame:
        return self._screen.provide_latest_frame(seq)

    async def _capture_fresh_frame(self, seq: int) -> ScreenFrame | None:
        return await self._screen.capture_fresh_frame(seq)

    async def emit(self, kind: str, **data: Any) -> None:
        """串行发送协议 JSON 事件并跟踪墨迹覆盖层存在状态。"""
        if kind == "ink.draw":
            is_draw = data.get("shape") != "clear"
            self._has_emitted_ink = is_draw
            self._utterance_emitted_ink = is_draw
        payload = json.dumps(
            {
                "type": kind,
                "id": "evt_" + uuid.uuid4().hex[:20],
                "session": self.session_id,
                "ts": self._now(),
                "data": data,
            },
            allow_nan=False,
        )
        async with self._send_lock:
            await self.ws.send_text(payload)

    async def set_label(self, label: str, detail: str | None = None) -> None:
        """仅在状态标签或细分文案变化时向前端推送 `computer.label.updated`。"""
        if label != self.status_label or detail != self.status_detail:
            self.status_label = label
            self.status_detail = detail
            d: dict[str, Any] = {"label": label}
            if detail:
                d["detail"] = detail
            await self.emit("computer.label.updated", **d)

    async def request_cmd(self, cmd_id: str, item: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any] | None:
        """下发 `computer.commands` 并等待客户端按 `cmd_id` 回传执行 ACK。"""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            await self.emit("computer.commands", cmds=[item], frame_seq=item.get("frame_seq"))
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            return None
        finally:
            self._pending.pop(cmd_id, None)

    def _resolve(self, key: str, value: Any) -> None:
        fut = self._pending.get(key)
        if fut is not None and not fut.done():
            fut.set_result(value)

    def consume_asr_elapsed_ms(self) -> float | None:
        return self._audio.consume_asr_elapsed_ms()

    def mark_fast_said(self) -> None:
        self._events.mark_fast_said()

    def append_task_note(self, note: str) -> None:
        self._events.append_task_note(note)

    async def _close_active_tasks(
        self,
        final_state: str = "stopped",
        *,
        outcome: str | None = None,
        reason: str | None = None,
    ) -> None:
        await self._events.close_active_tasks(final_state, outcome=outcome, reason=reason)

    async def _on_runtime_event(self, ev: EngineEvent) -> None:
        await self._events.on_runtime_event(ev)

    async def _start_task(self, text: str, *, source: str) -> None:
        """收敛旧任务、处理墨迹保留/清理与首帧等待，并提交新目标到运行时。"""
        goal = text.strip()
        if not goal:
            return
        self._watch_paused_by_escape = False
        self._consecutive_watch_noops = 0
        # 若本句语音触发的提前准备动作即将完成，最多等待 0.6s 令其平稳落地
        if (
            self.runtime._state == "early_acting"
            and self.runtime._active_task is not None
            and not self.runtime._active_task.done()
        ):
            try:
                await asyncio.wait_for(asyncio.shield(self.runtime._active_task), timeout=0.6)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                pass
        if source != "voice":
            self._pending_asr_elapsed_ms = None
        # 先停止旧运行时任务，确保其 `task.stopped` 关闭旧 task_id 而非新任务
        if not self.runtime.is_idle:
            await self.runtime.stop_current(reason="superseded_by_new_input")
        await self._close_active_tasks("stopped", outcome="superseded", reason="superseded_by_new_input")
        # 同一句语音中句抢跑刚画出的墨迹不可被随后的终句提交清掉
        keep_utterance_ink = source == "voice" and self._utterance_emitted_ink
        if self._has_emitted_ink and not keep_utterance_ink and not match_instant_clear(goal):
            await self.emit("ink.draw", shape="clear", params={})
        self._utterance_emitted_ink = False

        if (
            self.latest_app_frame is None
            and (
                self._resolved_target() not in ("android",)
                and sys.platform not in ("darwin", "win32")
                and not sys.platform.startswith("linux")
                or self.runtime.cfg.agent.dry_run
            )
            and not match_instant_clear(goal)
        ):
            try:
                await asyncio.wait_for(self._frame_ready.wait(), timeout=0.4)
            except TimeoutError:
                pass

        if self._realtime_active() and source != "voice":
            await self._ensure_realtime_bridge().submit_text(goal)
            return
        await self._events.open_task(goal)
        await self.set_label("Working", detail="Action")
        await self.runtime.submit_text(goal, source=source, wait=False)

    # 音频与屏幕子模块的轻量委派包装（维持历史方法签名及测试 mock 挂点）
    def _cancel_partial_asr(self) -> None:
        self._audio.cancel_partial_asr()

    def _discard_pending_speech(self) -> None:
        self._audio.discard_pending_speech()

    def _spawn_partial_asr_job(self, pcm16k: bytes, gen: int) -> None:
        self._audio.spawn_partial_asr_job(pcm16k, gen)

    def _spawn_asr_job(self, pcm16k: bytes) -> None:
        self._audio.spawn_asr_job(pcm16k)

    async def _prewarm_asr(self) -> None:
        await self._audio.prewarm_asr()

    async def _maybe_trigger_screen_watch(
        self,
        meta: dict[str, Any],
        *,
        frame_override: ScreenFrame | None = None,
    ) -> None:
        await self._screen.maybe_trigger_screen_watch(meta, frame_override=frame_override)

    @staticmethod
    def _estimate_frame_diff_rect(
        prev_gray: np.ndarray | None,
        jpeg_bytes: bytes,
    ) -> tuple[np.ndarray, list[int], int, int, float]:
        return estimate_frame_diff_rect(prev_gray, jpeg_bytes)

    async def _local_screen_watch_loop(self) -> None:
        await self._screen.local_screen_watch_loop()

    async def handle_binary(self, raw: bytes) -> None:
        """解包二进制媒体头并按类型分发到视频帧缓存（kind=1）或音频流处理器（kind=2）。"""
        if len(raw) < MEDIA_HEADER.size:
            return
        kind, ts, seq = MEDIA_HEADER.unpack_from(raw)
        if not math.isfinite(ts) or ts < 0:
            return
        payload = raw[MEDIA_HEADER.size :]
        if kind == 1:
            self._screen.handle_frame_bytes(seq, payload)
        elif kind == 2:
            await self._audio.handle_pcm24k_chunk(payload)

    async def _handle_session_create(self, d: dict[str, Any]) -> None:
        """处理客户端 `session.create` 握手并回报大脑能力与初始状态标签。"""
        modes = d.get("modes") or []
        displays = d.get("displays") or []
        self.modes = MODES.intersection(modes) | {"drive", "dry-run"}
        self.drive_consent = True
        req_mode = str(d.get("mode") or "drive")
        self.mode = req_mode if req_mode in self.modes else "drive"
        self.runtime.cfg.agent.dry_run = self.mode == "dry-run"
        if self.mode == "dry-run":
            self.runtime.cfg.agent.allow_slow_bash = False
        if displays and isinstance(displays[0], dict) and isinstance(displays[0].get("id"), int):
            self.display_id = displays[0]["id"]
        target = d.get("target_app")
        self.target_app = target.strip() if isinstance(target, str) and target.strip() else None
        caps = d.get("capabilities")
        if isinstance(caps, list):
            self.client_capabilities = {str(c) for c in caps if isinstance(c, str)}
        if isinstance(d.get("live"), bool):
            self.live_on = d["live"]
            if not self.live_on:
                self.status_label = "Paused"

        await self.emit(
            "session.created",
            session=self.session_id,
            brain="skydive-agent/0.1",
            provider=f"{self.runtime.cfg.llm.dialect}:{self.runtime.cfg.llm.model}",
            decider=f"low-think-json({self.runtime.cfg.llm.reflect_reasoning_effort})",
        )
        await self.emit("computer.label.updated", label=self.status_label)

    async def handle_json(self, raw_text: str) -> None:
        """解析并路由所有客户端 JSON 控制信令。"""
        try:
            event = json.loads(raw_text)
        except json.JSONDecodeError:
            await self.emit("error", code="protocol", message="invalid JSON")
            return
        etype = event.get("type")
        d = event.get("data")
        if not isinstance(d, dict):
            return

        if etype == "session.create":
            await self._handle_session_create(d)
            return

        if etype == "media.frame.meta":
            if self._resolved_target() == "android":
                return
            frame = self._screen.resolve_frame_for_meta(d.get("seq"))
            if frame is None:
                return
            if isinstance(d.get("display"), int):
                self.display_id = d["display"]
            if self._realtime_active():
                if self.live_on:
                    await self._ensure_realtime_bridge().push_frame(
                        frame,
                        float(d.get("change_ratio") or 0.0),
                    )
                return
            await self._maybe_trigger_screen_watch(d, frame_override=frame)
            return

        if etype == "media.frame.result":
            self._screen.handle_frame_result(d)
            return

        if etype == "client.state":
            self.client_state.update(d)
            if "drive_consent" in d:
                self.drive_consent = d["drive_consent"] is True
                if not self.drive_consent and self.mode == "drive":
                    await self.runtime.stop_current(reason="drive_consent_revoked")
                    self.mode = "dry-run"
                    self.runtime.cfg.agent.dry_run = True
            return

        if etype == "input.text.append":
            text = str(d.get("text") or "").strip()
            if text:
                await self._start_task(text, source="text")
            return

        if etype == "input.audio.end":
            await self._audio.flush_ptt_audio()
            return

        if etype == "live.start":
            self.live_on = True
            self._watch_paused_by_escape = False
            self.runtime.vad.reset()
            if hasattr(self.runtime.asr, "prewarm"):
                asyncio.create_task(self._prewarm_asr())
            asr_label = getattr(self.runtime.asr, "name", self.runtime.cfg.asr.model.split("/")[-1])
            await self.emit(
                "live.state",
                on=True,
                provider=f"skydive:{self.runtime.vad.backend_name}+{asr_label}",
                fps=1.0,
            )
            await self.set_label("Listening")
            return

        if etype == "live.stop":
            self.live_on = False
            self._discard_pending_speech()
            if self._realtime is not None:
                await self._realtime.cancel_current(reason="live_stop")
            if self.runtime._state == "watching":
                await self.runtime.stop_current(reason="live_stop")
            await self.emit("live.state", on=False)
            await self.set_label("Idle")
            return

        if etype == "computer.command.results":
            for r in d.get("results") or []:
                if isinstance(r, dict) and isinstance(r.get("cmd_id"), str):
                    self._resolve(r["cmd_id"], r)
            return

        if etype == "confirm.reply":
            if isinstance(d.get("confirm_id"), str):
                self._resolve(d["confirm_id"], d.get("approved") is True)
            return

        if etype == "ax.result":
            if isinstance(d.get("query_id"), str):
                self._resolve(d["query_id"], d)
            return

        if etype == "computer.input.nack":
            self._discard_pending_speech()
            scope = str(d.get("scope", "user"))
            self._watch_paused_by_escape = True
            if self._realtime is not None:
                await self._realtime.cancel_current(reason=f"nack:{scope}")
            await self.runtime.stop_current(reason=f"nack:{scope}")
            await self._close_active_tasks("stopped", outcome="cancelled", reason=f"nack:{scope}")
            if scope == "escape":
                if self.live_on:
                    self.live_on = False
                    self.runtime.vad.reset()
                    await self.emit("live.state", on=False)
                await self.set_label("Paused")
            else:
                await self.set_label("Listening" if self.live_on else "Idle")
            return

        if etype in ("task.activate", "task.dismiss", "task.finish"):
            tid = str(d.get("task_id", ""))
            rec = self._tasks.get(tid)
            if not rec:
                return
            await self.runtime.stop_current(reason=etype)
            if etype == "task.activate":
                await self._start_task(rec["title"], source="task_reactivate")
            else:
                rec["state"] = "stopped" if etype == "task.dismiss" else "done"
                await self.emit("task.updated", **rec)
            return

    def _on_global_esc(self, is_double: bool) -> None:
        """物理 Esc 键监听回调（在 asyncio 事件循环线程触发）。"""
        busy = (not self.runtime.is_idle) or (self._asr_in_flight > 0)
        if not busy and not is_double:
            return
        print(f"[ESC] Physical {'double-' if is_double else ''}Esc detected -> stopping immediately", flush=True)
        asyncio.create_task(self._handle_global_esc(is_double))

    async def _handle_global_esc(self, is_double: bool) -> None:
        self._watch_paused_by_escape = True
        self._discard_pending_speech()
        if self._realtime is not None:
            await self._realtime.cancel_current(reason="user_esc")
        await self.runtime.stop_current(reason="user_esc")
        await self._close_active_tasks(
            "stopped",
            outcome="cancelled",
            reason="user_double_esc" if is_double else "user_esc",
        )
        if is_double:
            if self.live_on:
                self.live_on = False
                self.runtime.vad.reset()
                await self.emit("live.state", on=False)
            await self.set_label("Paused")
        else:
            await self.set_label("Listening" if self.live_on else "Idle")

    async def run(self) -> None:
        """接受 WebSocket 连接、拉起全局 Esc 与本地巡屏守护，并在断开时彻底释放资源。"""
        await self.ws.accept()
        if not self.base_runtime.cfg.agent.dry_run and (
            sys.platform in ("darwin", "win32")
            or sys.platform.startswith("linux")
            or self._resolved_target() == "android"
        ):
            mon = GlobalEscMonitor(asyncio.get_running_loop(), self._on_global_esc)
            if mon.start():
                self._esc_monitor = mon
                print("[ESC] Global physical Esc monitor active (Esc=stop task, Esc×2=pause 24/7)", flush=True)
            self._local_watch_task = asyncio.create_task(self._local_screen_watch_loop())
        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await self.handle_binary(msg["bytes"])
                elif msg.get("text") is not None:
                    await self.handle_json(msg["text"])
        except WebSocketDisconnect:
            pass
        finally:
            if self._local_watch_task is not None:
                self._local_watch_task.cancel()
                await asyncio.gather(self._local_watch_task, return_exceptions=True)
                self._local_watch_task = None
            if self._esc_monitor is not None:
                self._esc_monitor.stop()
                self._esc_monitor = None
            self._discard_pending_speech()
            self._screen.cancel_pending_frame_futures()
            if self._realtime is not None:
                await self._realtime.aclose()
                self._realtime = None
            await self.runtime.aclose()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_result(None)
            self._pending.clear()


__all__ = [
    "MEDIA_HEADER",
    "MODES",
    "SkydiveAppSession",
    "SkydiveWireExecutor",
    "_CJK_OR_LATIN_RE",
    "_INCOMPLETE_PARTIAL_PREFIXES",
    "_SkydiveWireExecutor",
    "_VOICE_FILLERS",
    "_build_ink_stroke",
    "_frame_size",
    "_ink_payload",
    "_is_incomplete_partial_prefix",
    "_is_voice_filler",
    "_pixel",
    "resample_pcm16",
    "translate_command_to_skydive",
]
