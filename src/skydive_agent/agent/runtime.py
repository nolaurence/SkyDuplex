"""7x24 常驻流式多模态 Agent 运行时主状态机（高内聚编排门面）。

模块职责划分：
- `runtime.py`（本文件）：`SkyDiveRuntime` 生命周期、事件总线、平台装配、并发任务调度与对外兼容接口；
- `frame_capture.py`：屏幕截帧采集、实时帧流去重缓冲、首帧复用与动作后新鲜帧确认/标注；
- `turn_context.py`：任务循环状态、单步多帧上下文组装、共享 KV-cache 记忆维护、WAN 裁剪与 rollover 预热；
- `fast_executor.py`：无 CoT 流式 fast-action 解析与行级并发执行、`@eN` 拦截、可打断 wait 与 fast 闭环控制；
- `reflect_runner.py`：反思策略裁决、`recall_history`/`run_bash` 工具循环、思考期录屏与主动播报状态清理；
- `voice_watch.py`：流式语音 VAD/ASR 摄入、partial speech 快路径与主动屏幕监听收尾编排；
- `frame_utils.py` / `perception.py` / `prompts.py` / `reflector.py`：既有纯函数与反思器核心组件。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from ..actions.executor import (
    ActionExecutor,
    DryRunExecutor,
    MacOSExecutor,
    capture_macos_screen,
    capture_platform_screen,
    check_macos_permissions,
    check_platform_permissions,
    make_platform_executor,
    normalize_device_target,
)
from ..actions.parser import match_instant_clear
from ..actions.ui_tree import ResolvedUIElement, UIElementsSnapshot
from ..audio.asr import FastASR, make_asr
from ..audio.vad import StreamingVAD, make_vad
from ..config import AppConfig
from ..context.history_store import HistoryStore
from ..context.memory import SharedKVCacheMemory32K
from ..llm.antigravity_provider import SwitchableDualModeLLM
from ..llm.client import DualModeLLM
from ..types import ActionCommand, ActionResult, EngineEvent, ReflectionDecision, ScreenFrame
from . import (
    fast_executor as _fast_exec,
    frame_capture as _frame_cap,
    reflect_runner as _reflect,
    turn_context as _turn_ctx,
    voice_watch as _voice_watch,
)
from .fast_executor import (
    EARLY_PARTIAL_SAFE_VERBS as _EARLY_PARTIAL_SAFE_VERBS,
    FAST_ATOMIC_VERBS as _FAST_ATOMIC_VERBS,
    OVERLAY_VERBS as _OVERLAY_VERBS,
)
from .frame_utils import (
    annotate_coord_ruler,
    annotate_pointer_marker,
    downscale_frame,
    draw_coord_ruler_on_image,
    sample_motion_frames,
    visual_diff_ratio,
)
from .perception import (
    FAST_OUTPUT_DIRECTIVE as _FAST_OUTPUT,
    capture_ui_tree_note_and_refs,
    capture_ui_tree_observation,
    capture_ui_tree_snapshot,
    resolve_element_refs,
)
from .prompts import build_system_prompt
from .reflector import PostActionReflector, ReflectionReport

EventCallback = Callable[[EngineEvent], Awaitable[None] | None]


class SkyDiveRuntime:
    """7x24 流式双系统 Agent 运行时（快执行 + 慢反思 + 共享 KV-cache 记忆）。"""

    # 兼容静态视觉工具方法（外部会话与单测可直接通过类或实例调用）
    _draw_coord_ruler_on_image = staticmethod(draw_coord_ruler_on_image)
    _annotate_coord_ruler = staticmethod(annotate_coord_ruler)
    _annotate_pointer_marker = staticmethod(annotate_pointer_marker)
    _downscale_frame = staticmethod(downscale_frame)
    _sample_motion_frames = staticmethod(sample_motion_frames)
    _visual_diff_ratio = staticmethod(visual_diff_ratio)

    def __init__(
        self,
        cfg: AppConfig | None = None,
        *,
        llm: DualModeLLM | None = None,
        asr: FastASR | None = None,
        executor: ActionExecutor | None = None,
        history: HistoryStore | None = None,
        frame_provider: Callable[[int], ScreenFrame] | None = None,
        fresh_frame_provider: Callable[[int], ScreenFrame | Awaitable[ScreenFrame] | None] | None = None,
        ui_tree_provider: Callable[[ScreenFrame | None], str] | None = None,
        tool_bridge: Any | None = None,
        memory_store: Any | None = None,
    ):
        self.cfg = cfg or AppConfig()
        if history is not None:
            self.history: HistoryStore = history
        elif self.cfg.context.persistent_desktop_memory:
            self.history = HistoryStore.from_config(
                self.cfg.context,
                session_id=self.cfg.context.desktop_memory_id,
                include_legacy_sessions=True,
            )
        else:
            self.history = HistoryStore.from_config(self.cfg.context)

        self._owns_llm = llm is None
        self._owns_asr = asr is None
        self.llm: DualModeLLM = llm or SwitchableDualModeLLM(self.cfg.llm, session_id=self.history.session_id)
        self.asr: FastASR = asr or make_asr(self.cfg.asr)
        self._custom_executor = executor is not None
        self.executor: ActionExecutor = executor or self._build_default_executor()
        self.vad: StreamingVAD = make_vad(self.cfg.vad)
        self.memory = SharedKVCacheMemory32K(
            build_system_prompt(self._resolved_target(), coord_space=self.cfg.agent.coord_space),
            self.cfg.context,
        )
        self.reflector = PostActionReflector(self.llm)
        self._frame_provider = frame_provider
        self._fresh_frame_provider = fresh_frame_provider
        self._ui_tree_provider = ui_tree_provider
        self.tool_bridge = tool_bridge
        self.memory_store = memory_store

        self._latest_frame: ScreenFrame | None = None
        self._initial_frame_recorded: bool = False
        self._frame_seq: int = getattr(self.history, "last_frame_seq", 0)
        _turn_ctx.restore_startup_memory_digest(
            self.history,
            self.memory,
            enabled=self.cfg.context.restore_recent_memory,
            memory_store=self.memory_store,
        )

        self._subscribers: set[asyncio.Queue[EngineEvent]] = set()
        self._callbacks: list[EventCallback] = []
        self._active_task: asyncio.Task[dict[str, Any]] | None = None
        self._prefill_task: asyncio.Task[None] | None = None
        self._server_len_checked: bool = False
        self._current_goal: str | None = None
        self._state: str = "idle"
        self._cancel_event = asyncio.Event()
        self._resume_event = asyncio.Event()
        self._resume_event.set()  # 已置位=正常运行；清除=用户插话软暂停
        self._last_reflection: ReflectionDecision | None = None
        self._last_step_latency: dict[str, Any] | None = None
        self._started_at = time.time()
        self._tasks_processed = 0
        self._user_request_count = 0
        self._active_watch_items: list[str] = []
        self.last_action_finished_at: float = 0.0
        self._pending_partial_text: str | None = None
        self._partial_requeue_task: asyncio.Task[Any] | None = None
        self._early_instant_history: set[str] = set()
        self._last_visual_seq_seen: int = -1
        self._live_stream_notes: list[str] = []
        self._live_stream_frames: list[ScreenFrame] = []
        self._live_stream_event = asyncio.Event()
        self._live_speech_event = asyncio.Event()
        self._active_ui_refs: dict[str, ResolvedUIElement] = {}

    # ------------------------------------------------------------ 基础属性与事件总线
    @property
    def session_id(self) -> str:
        return self.history.session_id

    @property
    def is_idle(self) -> bool:
        return self._state == "idle" and (self._active_task is None or self._active_task.done())

    @property
    def latest_frame(self) -> ScreenFrame | None:
        return self._latest_frame

    def _effective_settle_ms(self, step_results: list[ActionResult]) -> int:
        return _fast_exec.compute_effective_settle_ms(
            step_results,
            base_ms=self.cfg.agent.post_action_settle_ms,
            adaptive=self.cfg.agent.adaptive_settle_ms,
        )

    def subscribe(self) -> asyncio.Queue[EngineEvent]:
        q: asyncio.Queue[EngineEvent] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[EngineEvent]) -> None:
        self._subscribers.discard(q)

    def on_event(self, cb: EventCallback) -> None:
        self._callbacks.append(cb)

    async def _emit(self, kind: str, **data: Any) -> None:
        ev = EngineEvent(kind, data)  # type: ignore[arg-type]
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(ev)
        for cb in list(self._callbacks):
            r = cb(ev)
            if asyncio.iscoroutine(r):
                await r

    # ------------------------------------------------------------ 状态查询、平台感知与执行器装配
    def status(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "uptime_s": round(time.time() - self._started_at, 1),
            "session_id": self.history.session_id,
            "history_file": str(self.history.history_path),
            "current_goal": self._current_goal,
            "tasks_processed": self._tasks_processed,
            "has_frame": self._latest_frame is not None,
            "frame_seq": self._frame_seq,
            "dialect": self.cfg.llm.dialect,
            "model": self.cfg.llm.model,
            "llm_base_url": self.cfg.llm.base_url,
            "vad_backend": self.vad.backend_name,
            "asr_mode": self.cfg.asr.mode,
            "asr_endpoint": self.cfg.asr.endpoint,
            "asr_model": self.cfg.asr.model,
            "dry_run": self.cfg.agent.dry_run,
            "auto_capture_screen": self.cfg.agent.auto_capture_screen,
            "device_target": normalize_device_target(self.cfg.agent.device_target),
            "executor": type(self.executor).__name__,
            "permissions": self._check_permissions(),
            "context": self.memory.stats(),
            "last_reflection": self._last_reflection.model_dump() if self._last_reflection else None,
            "last_step_latency": dict(self._last_step_latency) if self._last_step_latency else None,
        }

    def _resolved_target(self) -> str:
        return normalize_device_target(self.cfg.agent.device_target)

    def sync_target_prompt(self) -> bool:
        """同步 Message 0 系统提示词，使其与当前目标设备及坐标空间一致。"""
        return self.memory.set_system_prompt(
            build_system_prompt(self._resolved_target(), coord_space=self.cfg.agent.coord_space)
        )

    async def _capture_ui_tree_snapshot(self) -> UIElementsSnapshot | None:
        """异步抓取原生 OS 控件树快照（可与截屏并行执行）。"""
        return await capture_ui_tree_snapshot(
            enabled=self.cfg.agent.ui_tree_enabled,
            has_custom_provider=self._ui_tree_provider is not None,
            dry_run=self.cfg.agent.dry_run,
            target=self._resolved_target(),
            max_nodes=self.cfg.agent.ui_tree_max_nodes,
            timeout_ms=self.cfg.agent.ui_tree_timeout_ms,
        )

    async def _capture_ui_tree_observation(
        self,
        frame: ScreenFrame | None,
        *,
        query: str = "",
        prefetched: UIElementsSnapshot | None = None,
    ) -> tuple[str, dict[str, ResolvedUIElement], bool]:
        """生成活动窗口控件树摘要（带查询词相关性排序）、`@eN` 引用映射与密度判定。"""
        allow_no_frame = (getattr(self.cfg.agent, "screenshot_mode", "always") or "always").strip().lower() != "always"
        return await capture_ui_tree_observation(
            frame,
            enabled=self.cfg.agent.ui_tree_enabled,
            custom_provider=self._ui_tree_provider,
            dry_run=self.cfg.agent.dry_run,
            target=self._resolved_target(),
            max_nodes=self.cfg.agent.ui_tree_max_nodes,
            timeout_ms=self.cfg.agent.ui_tree_timeout_ms,
            coord_space=self.cfg.agent.coord_space,
            prefetched=prefetched,
            query=query,
            allow_without_frame=allow_no_frame,
        )

    async def _capture_ui_tree_note_and_refs(
        self,
        frame: ScreenFrame | None,
        *,
        prefetched: UIElementsSnapshot | None = None,
        query: str = "",
    ) -> tuple[str, dict[str, ResolvedUIElement]]:
        """生成活动窗口控件树摘要及其 `@eN` 引用映射（异常时静默降级为空）。"""
        return await capture_ui_tree_note_and_refs(
            frame,
            enabled=self.cfg.agent.ui_tree_enabled,
            custom_provider=self._ui_tree_provider,
            dry_run=self.cfg.agent.dry_run,
            target=self._resolved_target(),
            max_nodes=self.cfg.agent.ui_tree_max_nodes,
            timeout_ms=self.cfg.agent.ui_tree_timeout_ms,
            coord_space=self.cfg.agent.coord_space,
            prefetched=prefetched,
            query=query,
        )

    async def _capture_ui_tree_note(
        self,
        frame: ScreenFrame | None,
        *,
        prefetched: UIElementsSnapshot | None = None,
        query: str = "",
    ) -> str:
        """仅返回活动窗口控件树摘要文本。"""
        txt, _, _ = await self._capture_ui_tree_observation(frame, query=query, prefetched=prefetched)
        return txt

    def _resolve_element_refs(self, cmd: ActionCommand) -> tuple[ActionCommand | None, str | None]:
        """解析命令中的 `@eN` 引用；若不在当前快照内则 fail-closed 返回 `STALE_REF`。"""
        return resolve_element_refs(cmd, self._active_ui_refs)

    def _build_default_executor(self) -> ActionExecutor:
        if self.cfg.agent.dry_run:
            return DryRunExecutor()
        target = self._resolved_target()
        if target == "macos":
            return MacOSExecutor(coord_space=self.cfg.agent.coord_space)
        return make_platform_executor(
            target=target,
            dry_run=False,
            coord_space=self.cfg.agent.coord_space,
            adb_serial=self.cfg.agent.adb_serial,
            adb_path=self.cfg.agent.adb_path,
        )

    def _check_permissions(self) -> dict[str, Any]:
        target = self._resolved_target()
        if target == "macos":
            return check_macos_permissions()
        return check_platform_permissions(
            target=target,
            adb_serial=self.cfg.agent.adb_serial,
            adb_path=self.cfg.agent.adb_path,
        )

    def _capture_native_screen(self, *, max_edge: int, jpeg_quality: int, seq: int) -> ScreenFrame:
        target = self._resolved_target()
        if target == "macos":
            return capture_macos_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
        return capture_platform_screen(
            target=target,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            seq=seq,
            adb_serial=self.cfg.agent.adb_serial,
            adb_path=self.cfg.agent.adb_path,
        )

    def set_mode(self, *, dry_run: bool | None = None, auto_capture_screen: bool | None = None) -> dict[str, Any]:
        if dry_run is not None:
            self.cfg.agent.dry_run = bool(dry_run)
            if not self._custom_executor:
                self.executor = self._build_default_executor()
        if auto_capture_screen is not None:
            self.cfg.agent.auto_capture_screen = bool(auto_capture_screen)
        return {
            "dry_run": self.cfg.agent.dry_run,
            "auto_capture_screen": self.cfg.agent.auto_capture_screen,
            "executor": type(self.executor).__name__,
        }

    # ------------------------------------------------------------ 帧采集与实时流委托
    def _notify_frame_sync(self, frame: ScreenFrame, label: str) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self._emit(
                    "frame.captured",
                    seq=frame.seq,
                    width=frame.width,
                    height=frame.height,
                    label=label,
                    saved_path=frame.saved_path,
                )
            )
        except RuntimeError:
            pass

    def capture_now(self, label: str = "manual_capture") -> ScreenFrame:
        return _frame_cap.capture_now_frame(self, label=label)

    def update_frame(
        self,
        jpeg_bytes: bytes,
        width: int,
        height: int,
        *,
        mime_type: str = "image/jpeg",
        label: str = "screen",
    ) -> ScreenFrame:
        return _frame_cap.update_pushed_frame(self, jpeg_bytes, width, height, mime_type=mime_type, label=label)

    def _capture_if_enabled(self, label: str) -> ScreenFrame | None:
        return _frame_cap.capture_if_enabled(self, label)

    def _store_captured_frame(self, frame: ScreenFrame, label: str) -> ScreenFrame:
        return _frame_cap.store_captured_frame(self, frame, label)

    async def _capture_post_action_frame(
        self,
        label: str,
        *,
        fresh_after: float,
    ) -> tuple[ScreenFrame | None, bool]:
        return await _frame_cap.capture_post_action_frame(self, label, fresh_after=fresh_after)

    def _ingest_live_frame(self, frame: ScreenFrame, *, label: str) -> ScreenFrame:
        return _frame_cap.ingest_live_frame(self, frame, label=label)

    def _drain_live_frames(self, *, label: str, min_ts: float | None = None) -> list[ScreenFrame]:
        return _frame_cap.drain_live_frames(self, label=label, min_ts=min_ts)

    def push_live_stream_update(
        self,
        *,
        speech: str | None = None,
        frame: ScreenFrame | None = None,
        change_ratio: float = 0.0,
    ) -> None:
        _frame_cap.push_live_stream_update(self, speech=speech, frame=frame, change_ratio=change_ratio)

    # ------------------------------------------------------------ 语音摄入、任务调度与生命周期控制
    async def feed_audio_pcm(self, pcm16: bytes, sample_rate: int | None = None) -> list[dict[str, Any]]:
        return await _voice_watch.feed_audio_pcm_stream(self, pcm16, sample_rate=sample_rate)

    async def flush_audio(self, sample_rate: int | None = None) -> list[dict[str, Any]]:
        return await _voice_watch.flush_audio_stream(self, sample_rate=sample_rate)

    def set_soft_pause(self, paused: bool) -> None:
        """用户开始插话（barge-in）时立即软暂停/恢复动作派发，保留 KV-cache 不丢失。"""
        if paused:
            self._resume_event.clear()
        else:
            self._resume_event.set()

    def _drop_queued_partial(self) -> None:
        """清空排队中的 partial 文本，并取消尚未启动运行的重提交协程。"""
        self._pending_partial_text = None
        task = self._partial_requeue_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _cancel_prefill_task(self) -> None:
        """取消并回收后台 KV-cache 预热任务，避免与新一轮模型请求争抢连接。"""
        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()
            await asyncio.gather(self._prefill_task, return_exceptions=True)
            self._prefill_task = None

    async def stop_current(self, reason: str = "user_stop") -> None:
        self._cancel_event.set()
        self._resume_event.set()  # 唤醒可能处于软暂停的 worker，确保取消即刻落地
        self._drop_queued_partial()
        task = self._active_task
        if task is not None and not task.done():
            self._state = "stopping"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._active_task = None
        self._current_goal = None
        if reason in ("user_esc", "user_stop") or reason.startswith("nack:"):
            self._active_watch_items.clear()
        self._state = "idle"
        self._cancel_event.clear()
        self._active_ui_refs.clear()
        self.last_action_finished_at = time.monotonic()
        _turn_ctx.record_user_cancellation(self.memory, reason)
        await self._emit("task.stopped", reason=reason)

    async def submit_text(
        self,
        text: str,
        *,
        source: str = "text",
        wait: bool = True,
    ) -> dict[str, Any]:
        goal = text.strip()
        if not goal:
            raise ValueError("empty input text")

        await self._cancel_prefill_task()
        if self._active_task is not None and not self._active_task.done():
            await self.stop_current(reason="superseded_by_new_input")

        self._cancel_event.clear()
        self._resume_event.set()
        self._drop_queued_partial()
        self._early_instant_history.clear()
        self._live_stream_notes.clear()
        self._live_stream_frames.clear()
        self._live_stream_event.clear()
        self._live_speech_event.clear()
        self._active_ui_refs.clear()
        self._current_goal = goal
        self._state = "running"
        self.history.log_user_input(goal, source=source)
        await self._emit("input.accepted", source=source, text=goal)
        self._active_task = asyncio.create_task(self._run_goal(goal, source=source))
        if wait:
            return await self._active_task
        return {"status": "started", "goal": goal, "source": source}

    async def submit_partial_speech(
        self,
        partial_text: str,
        *,
        wait: bool = False,
        allow_instant_match: bool = True,
    ) -> dict[str, Any]:
        """在用户仍在说话期间推测执行 1 步安全预备动作（支持零 LLM 瞬时快路径与队列续发）。"""
        text = partial_text.strip()
        if not self.cfg.agent.early_action_on_partial or not text:
            return {"status": "skipped", "reason": "disabled_or_empty"}

        instant_resp = await _voice_watch.try_instant_partial_action(
            self, text, allow_instant_match=allow_instant_match
        )
        if instant_resp is not None:
            return instant_resp

        if self._state == "early_acting" and self._active_task is not None and not self._active_task.done():
            self._pending_partial_text = text
            return {"status": "queued", "partial": text}

        await self._cancel_prefill_task()
        if self._active_task is not None and not self._active_task.done():
            await self.stop_current(reason="superseded_by_partial_speech")

        self._cancel_event.clear()
        self._resume_event.set()
        self._pending_partial_text = None
        self._active_ui_refs.clear()
        self._current_goal = f"[partial] {text}"
        self._state = "early_acting"
        self.history.log_user_input(text, source="voice_partial")
        self._active_task = asyncio.create_task(
            self._run_goal(text, source="voice_partial", early_partial=True)
        )
        if wait:
            return await self._active_task
        return {"status": "early_started", "partial": text}

    async def submit_screen_watch(
        self,
        frame: ScreenFrame,
        *,
        change_ratio: float = 0.0,
        wait: bool = False,
    ) -> dict[str, Any]:
        """仅在空闲且用户静音时，对显著屏幕视觉变化发起主动巡检。"""
        if not self.is_idle or self.vad.in_speech:
            return {"status": "skipped", "reason": "busy_or_speaking"}

        await self._cancel_prefill_task()
        self._cancel_event.clear()
        self._resume_event.set()
        self._active_ui_refs.clear()
        self._current_goal = "[proactive screen watch]"
        self._state = "watching"
        self._active_task = asyncio.create_task(
            self._run_goal(
                "Observe screen change and assist proactively only if needed",
                source="screen_watch",
                proactive_watch=True,
                watch_frame=frame,
                change_ratio=change_ratio,
            )
        )
        if wait:
            return await self._active_task
        return {"status": "watching", "change_ratio": round(change_ratio, 4)}

    def _schedule_background_prefill(self) -> None:
        _turn_ctx.schedule_background_prefill(self)

    async def _run_reflect_tool_loop(
        self,
        *,
        goal: str,
        step: int,
        report: ReflectionReport,
    ) -> ReflectionReport:
        return await _reflect.run_reflect_tool_loop(self, goal=goal, step=step, report=report)

    # ------------------------------------------------------------ 核心任务执行主循环编排
    async def _run_goal(
        self,
        goal: str,
        *,
        source: str,
        proactive_watch: bool = False,
        watch_frame: ScreenFrame | None = None,
        change_ratio: float = 0.0,
        early_partial: bool = False,
    ) -> dict[str, Any]:
        # 短语音可能未经 partial 直接到达最终 ASR，此处沿用零 LLM 清屏快路径
        instant_clear = None if proactive_watch or early_partial else match_instant_clear(goal)
        if not instant_clear:
            await _turn_ctx.ensure_server_max_model_len(self)

        if not proactive_watch and not early_partial:
            self._tasks_processed += 1
            self._user_request_count += 1
            await self._emit("task.started", goal=goal, source=source)

        initial_frame, prefetched_ui_snap = await _frame_cap.prepare_initial_frame_and_ui(
            self,
            source=source,
            instant_clear=instant_clear,
            proactive_watch=proactive_watch,
            watch_frame=watch_frame,
            early_partial=early_partial,
        )
        state = _turn_ctx.GoalLoopState(
            goal=goal,
            source=source,
            proactive_watch=proactive_watch,
            early_partial=early_partial,
            change_ratio=change_ratio,
            instant_clear=instant_clear,
            initial_frame=initial_frame,
            prefetched_ui_snap=prefetched_ui_snap,
            acted_any=(not proactive_watch) and (not early_partial),
        )

        try:
            while state.step < self.cfg.agent.max_steps_per_task:
                if self._cancel_event.is_set():
                    state.final_status = "stopped"
                    break
                state.step += 1
                state.burst_steps += 1

                # (a) 组装多帧上下文与消息，并流式并发执行 fast-action
                turn = await _turn_ctx.prepare_fast_turn(self, state)
                action_messages, commit_ephemeral_user = _turn_ctx.append_fast_turn_messages(
                    self, turn=turn, step=state.step
                )
                step_t0 = time.perf_counter()
                outcome = await _fast_exec.stream_and_execute_fast_step(
                    self,
                    step=state.step,
                    action_messages=action_messages,
                    instant_clear=state.instant_clear,
                    early_partial=state.early_partial,
                    ephemeral_probe=turn.ephemeral_probe,
                    commit_ephemeral_user=commit_ephemeral_user,
                    screenshot_omitted=turn.screenshot_omitted,
                )
                if outcome.cancelled:
                    state.final_status = "stopped"
                    break

                # partial speech 推测轮直接收尾退出，不触发慢思考反思
                if state.early_partial:
                    state.final_status, early_acted, early_rec = await _voice_watch.finalize_early_partial_step(
                        self, step=state.step, outcome=outcome, commit_ephemeral_user=commit_ephemeral_user
                    )
                    if early_acted:
                        state.acted_any = True
                    state.all_steps.append(early_rec)
                    break

                # 主动屏幕监听首轮 noop 零污染退出，否则提交回复并按需升级为正式任务
                watch_break, watch_rec, promoted = await _voice_watch.handle_proactive_watch_and_commit(
                    self,
                    step=state.step,
                    proactive_watch=state.proactive_watch,
                    ephemeral_probe=turn.ephemeral_probe,
                    outcome=outcome,
                    commit_ephemeral_user=commit_ephemeral_user,
                )
                if watch_break and watch_rec is not None:
                    state.final_status = "noop"
                    state.all_steps.append(watch_rec)
                    break
                if promoted:
                    state.acted_any = True

                # (b) 动作后新鲜抓帧、延迟遥测与 fast 闭环继续判定
                should_continue_fast, post_cap, loop_eval, step_latency = await _fast_exec.finish_fast_step(
                    self, state, turn=turn, outcome=outcome, step_t0=step_t0
                )
                if should_continue_fast:
                    continue

                # (c) 反思策略裁决、主动状态清理与低思考反思/工具循环
                if await _reflect.finish_burst_with_reflection(
                    self,
                    state,
                    outcome=outcome,
                    post_cap=post_cap,
                    loop_eval=loop_eval,
                    step_latency=step_latency,
                ):
                    break

            _turn_ctx.finalize_post_task_memory(
                self,
                final_status=state.final_status,
                early_partial=early_partial,
                proactive_watch=proactive_watch,
            )

            result = {
                "status": state.final_status,
                "goal": goal,
                "total_steps": state.step,
                "history_file": str(self.history.history_path),
                "steps": state.all_steps,
                "last_reflection": self._last_reflection.model_dump() if self._last_reflection else None,
                "context": self.memory.stats(),
            }
            if state.acted_any:
                await self._emit(
                    "task.completed",
                    status=state.final_status,
                    goal=goal,
                    total_steps=state.step,
                    latency_ms=dict(self._last_step_latency) if self._last_step_latency else None,
                )
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._emit("error", message=str(exc), goal=goal, step=state.step)
            if state.acted_any:
                await self._emit("task.completed", status="error", goal=goal, total_steps=state.step)
            return {
                "status": "error",
                "goal": goal,
                "total_steps": state.step,
                "error": str(exc),
                "history_file": str(self.history.history_path),
                "steps": state.all_steps,
                "context": self.memory.stats(),
            }
        finally:
            if state.acted_any:
                self.last_action_finished_at = time.monotonic()
            self._state = "idle"
            self._current_goal = None
            self._active_ui_refs.clear()
            queued = self._pending_partial_text
            if early_partial and queued and not self._cancel_event.is_set():
                self._pending_partial_text = None
                self._partial_requeue_task = asyncio.create_task(self.submit_partial_speech(queued, wait=False))

    async def aclose(self) -> None:
        await self._cancel_prefill_task()
        await self.stop_current(reason="shutdown")
        if self._owns_llm:
            if hasattr(self.llm, "aclose"):
                await self.llm.aclose()
        elif hasattr(self.llm, "release_remote_session"):
            await self.llm.release_remote_session()  # type: ignore[attr-defined]
        if self._owns_asr and hasattr(self.asr, "aclose"):
            await self.asr.aclose()  # type: ignore[attr-defined]
