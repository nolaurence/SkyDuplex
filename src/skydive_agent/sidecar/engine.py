"""Sidecar Local WebSocket Engine (`/v1/sidecar`) implementing the Electron <-> Python protocol.

Strictly enforces single-ownership of OS perception and input injection inside Python:
  - Electron -> Python:
      `user_intent`      : { id, text, mode?: "fast" | "auto", timestamp }
      `steer`            : { taskId, feedback, timestamp }
      `abort`            : { taskId?, reason }
      `confirm_response` : { confirmId, approved: boolean }
      `session_config`   : { vlmEndpoint?, model?, apiKey?, provider?, dpiMode?, ... }
      `ping`             : { timestamp? }
  - Python -> Electron:
      `status`           : { state, summary, activeApp?, taskId?, timestamp }
      `cursor_target`    : { x, y, nx, ny, action, label?, timestamp }
      `confirm_request`  : { confirmId, taskId?, action, description, riskLevel, target?, timestamp }
      `task_event`       : { taskId, event: "started"|"step_done"|"completed"|"aborted"|"failed", message, timestamp }
      `screen_frame`     : { seq, width, height, mimeType, data, changeRatio, activeApp?, timestamp }
      `model_download_progress` : forwarded live from LocalModelManager
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import sys
import time
import uuid
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from ..actions.executor import (
    ActionExecutor,
    DryRunExecutor,
    capture_platform_screen,
    check_macos_permissions,
    get_macos_active_app_name,
    get_macos_logical_bounds,
    is_likely_blank_screen_frame,
    make_platform_executor,
    normalize_device_target,
)
from ..actions.windows_executor import (
    get_windows_active_window_context,
    get_windows_primary_bounds,
    has_windows_focused_text_input,
    set_windows_dpi_mode,
)
from ..agent.runtime import SkyDiveRuntime
from ..config import sanitize_ascii_field
from ..context.history_store import HistoryStore
from ..context.sqlite_memory import ForegroundMemoryStore
from ..types import ActionCommand, ActionResult, EngineEvent, ScreenFrame
from .bus import AgentBus, TaskLedger
from .fast_path import is_follow_up_input_intent, match_direct_type_commands, match_fast_path_commands
from .safety import (
    ApprovalGate,
    SpeechPreferenceState,
    assess_action_risk,
    assess_intent_risk,
    parse_speech_preference,
)
from .telemetry import LatencyTracker
from .tool_bridge import ExternalToolBridge


def _now_ms() -> int:
    return int(time.time() * 1000)


def _cursor_action_kind(verb: str) -> str:
    v = verb.lower()
    if v in ("click", "double_click", "right_click", "drag", "mouse_down", "mouse_up"):
        return "click"
    if v == "scroll":
        return "scroll"
    if v in ("type", "press", "hotkey"):
        return "type"
    return "move"


class _SidecarGuardedExecutor:
    """Wraps the platform OS executor with safety approval gating and virtual cursor telemetry."""

    def __init__(self, session: "SidecarSession", inner: ActionExecutor) -> None:
        self._session = session
        self.inner = inner

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        verb = cmd.verb.lower()
        goal = self._session.current_goal or ""
        active_app = self._session.active_app

        # 1. Safety guardrail check
        if self._session.runtime.cfg.agent.safety_confirm_enabled:
            risk = assess_action_risk(cmd, goal=goal, active_app=active_app)
            if risk.requires_confirm and not self._session.is_task_preapproved(self._session.current_task_id):
                await self._session.push_status(
                    "waiting_confirm",
                    f"等待用户确认高危操作：{risk.description}",
                )
                approved, reason = await self._session.approval_gate.request_approval(
                    action=risk.action,
                    description=risk.description,
                    risk_level=risk.level,
                    target=risk.target,
                    task_id=self._session.current_task_id,
                    category=risk.category,
                    emit_request=self._session.send_json,
                    timeout_s=self._session.runtime.cfg.agent.safety_confirm_timeout_s,
                )
                if not approved:
                    await self._session.push_status(
                        "idle" if reason == "aborted" else "planning",
                        f"高危操作未获批准（{reason}）",
                    )
                    return ActionResult(
                        command=cmd,
                        ok=False,
                        error=f"safety_denied:{reason}",
                        elapsed_ms=0.0,
                        simulated=True,
                    )
                await self._session.push_status("acting", f"已确认，正在执行：{cmd.raw}")

        # 2. Virtual cursor target notification (rendered by Electron transparent overlay)
        await self._session.emit_cursor_for_command(cmd, frame)

        # 3. Execute on OS via Python's sole-owner executor
        res = await self.inner.execute(cmd, frame)
        if res.ok and verb in ("click", "double_click"):
            self._session.record_recent_click(cmd, frame)
        return res


class SidecarSession:
    """Manages one connected Electron frontend over `/v1/sidecar`."""

    def __init__(
        self,
        ws: WebSocket,
        base_runtime: SkyDiveRuntime,
        *,
        executor: ActionExecutor | None = None,
        frame_capturer: Any | None = None,
        model_manager: Any | None = None,
        bus: AgentBus | None = None,
        memory_store: ForegroundMemoryStore | None = None,
        telemetry: LatencyTracker | None = None,
        tool_bridge: ExternalToolBridge | None = None,
        approval_gate: ApprovalGate | None = None,
    ) -> None:
        self.ws = ws
        self.base_runtime = base_runtime
        self.session_id = "sc_" + uuid.uuid4().hex[:14]
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._model_manager = model_manager
        self.bus = bus or AgentBus()
        self.memory_store = memory_store
        self.telemetry = telemetry or LatencyTracker()
        self.tool_bridge = tool_bridge or ExternalToolBridge()
        self.task_ledger = TaskLedger()
        self.speech_pref = SpeechPreferenceState()

        cfg = copy.deepcopy(base_runtime.cfg)
        self.approval_gate = approval_gate or ApprovalGate(default_timeout_s=cfg.agent.safety_confirm_timeout_s)

        if executor is not None:
            inner_exec = executor
        elif base_runtime._custom_executor:
            inner_exec = base_runtime.executor
        elif cfg.agent.dry_run:
            inner_exec = DryRunExecutor()
        else:
            inner_exec = make_platform_executor(
                target=normalize_device_target(cfg.agent.device_target),
                dry_run=False,
                coord_space=cfg.agent.coord_space,
                adb_serial=cfg.agent.adb_serial,
                adb_path=cfg.agent.adb_path,
            )

        self._guarded_executor = _SidecarGuardedExecutor(self, inner_exec)
        self._frame_capturer = frame_capturer

        session_llm = (
            base_runtime.llm.for_session(self.session_id)
            if hasattr(base_runtime.llm, "for_session")
            else base_runtime.llm
        )
        self.runtime = SkyDiveRuntime(
            cfg,
            llm=session_llm,
            asr=base_runtime.asr,
            executor=self._guarded_executor,
            history=HistoryStore.from_config(
                cfg.context,
                session_id=self.session_id,
                protected_session_ids={base_runtime.session_id},
            ),
            frame_provider=self._provide_frame,
        )
        self.runtime.on_event(self._on_runtime_event)

        self.state: str = "idle"
        self.summary: str = "就绪，等待语音或文本指令"
        self.active_app: str = ""
        self.current_task_id: str | None = None
        self.current_trace_id: str | None = None
        self.current_goal: str | None = None
        self._last_task_reply: str | None = None
        self._last_planner_prewarm_at: float = 0.0
        self._preapproved_tasks: set[str] = set()
        self._pending_steers: list[str] = []
        self._queued_intents: list[tuple[str, str, str, str | None]] = []
        self._last_click_at: float = 0.0
        self._last_click_cmd: ActionCommand | None = None
        self._last_click_frame: ScreenFrame | None = None
        self._task_runner: asyncio.Task[Any] | None = None
        self._frame_stream_enabled: bool = False
        self._frame_fps: float = max(0.2, min(4.0, float(cfg.agent.sidecar_frame_fps)))
        self._frame_stream_task: asyncio.Task[Any] | None = None
        self._warmup_task: asyncio.Task[Any] | None = None
        self._last_pushed_frame_bytes: bytes | None = None
        self._blank_frame_warned: bool = False
        self._stream_seq: int = 0

    def is_task_preapproved(self, task_id: str | None) -> bool:
        return bool(task_id and task_id in self._preapproved_tasks)

    def record_recent_click(self, cmd: ActionCommand, frame: ScreenFrame | None) -> None:
        self._last_click_at = time.monotonic()
        self._last_click_cmd = cmd
        self._last_click_frame = frame

    def _has_recent_click(self, window_s: float = 30.0) -> bool:
        return self._last_click_at > 0.0 and (time.monotonic() - self._last_click_at) <= window_s

    def _macos_permission_error(self) -> str | None:
        if sys.platform != "darwin":
            return None
        if self.runtime.cfg.agent.dry_run or callable(self._frame_capturer):
            return None
        if normalize_device_target(self.runtime.cfg.agent.device_target) != "macos":
            return None
        perms = check_macos_permissions()
        if not perms.get("quartz_available"):
            return None
        missing: list[str] = []
        if not perms.get("screen_recording"):
            missing.append("屏幕录制（无法读取屏幕内容）")
        if not perms.get("accessibility"):
            missing.append("辅助功能（无法执行鼠标点击与键盘输入）")
        if not missing:
            return None
        return (
            f"缺少 macOS 系统权限：{'、'.join(missing)}。"
            "请打开设置页「系统权限」或在 系统设置 → 隐私与安全性 中勾选 SkyDuplex / 当前终端，然后完全重启应用。"
        )

    def _macos_screen_permission_error(self) -> str | None:
        return self._macos_permission_error()

    def _schedule_llm_warmup(self, *, force_prewarm: bool = False) -> None:
        """Pre-warm TLS connection pool, `/models` context-window probe, and optional 1-token planner warm-up."""
        llm = self.runtime.llm
        if not hasattr(llm, "detect_max_model_len") and not hasattr(llm, "prewarm_planner"):
            return
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()

        async def _do_warmup() -> None:
            try:
                t0 = time.perf_counter()
                srv_len = None
                if hasattr(llm, "detect_max_model_len"):
                    srv_len = await llm.detect_max_model_len()  # type: ignore[attr-defined]
                    self.runtime._server_len_checked = True
                    eff = self.runtime.memory.set_server_max_model_len(srv_len)
                else:
                    eff = self.runtime.memory.effective_max_tokens
                dt = (time.perf_counter() - t0) * 1000.0
                print(
                    f"[WARMUP] LLM endpoint ready in {dt:.0f}ms "
                    f"(server_max_model_len={srv_len}, effective_window={eff})",
                    flush=True,
                )
                now_m = time.monotonic()
                interval_s = max(5.0, float(self.runtime.cfg.agent.planner_prewarm_interval_s))
                if (
                    self.runtime.cfg.agent.planner_prewarm_enabled
                    and hasattr(llm, "prewarm_planner")
                    and (force_prewarm or (now_m - self._last_planner_prewarm_at) >= interval_s)
                    and self.runtime.is_idle
                ):
                    self._last_planner_prewarm_at = now_m
                    pw_ms = await llm.prewarm_planner(self.runtime.memory.system_prompt)  # type: ignore[attr-defined]
                    if pw_ms > 0:
                        print(f"[WARMUP] Planner 1-token prewarm completed in {pw_ms:.0f}ms", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        self._warmup_task = asyncio.create_task(_do_warmup())

    def _refresh_active_app(self) -> str:
        if sys.platform == "win32":
            ctx = get_windows_active_window_context(include_monitors=False)
            self.active_app = str(ctx.get("activeApp") or "")
        elif sys.platform == "darwin":
            self.active_app = get_macos_active_app_name()
        return self.active_app

    def _provide_frame(self, seq: int, *, max_edge: int | None = None, jpeg_quality: int | None = None) -> ScreenFrame:
        if callable(self._frame_capturer):
            return self._frame_capturer(seq)
        target = normalize_device_target(self.runtime.cfg.agent.device_target)
        return capture_platform_screen(
            target=target,
            max_edge=max_edge or self.runtime.cfg.agent.watch_max_edge,
            jpeg_quality=jpeg_quality or self.runtime.cfg.agent.jpeg_quality,
            seq=seq,
            adb_serial=self.runtime.cfg.agent.adb_serial,
            adb_path=self.runtime.cfg.agent.adb_path,
        )

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        raw = json.dumps(payload, ensure_ascii=False)
        async with self._send_lock:
            try:
                await self.ws.send_text(raw)
            except Exception:
                self._closed = True

    async def push_status(self, state: str, summary: str, *, task_id: str | None = None) -> None:
        self.state = state
        self.summary = summary[:280]
        app_name = self._refresh_active_app()
        await self.send_json(
            {
                "type": "status",
                "state": state,
                "summary": self.summary,
                "activeApp": app_name or None,
                "taskId": task_id if task_id is not None else self.current_task_id,
                "timestamp": _now_ms(),
            }
        )

    async def push_task_event(
        self,
        task_id: str,
        event_type: str,
        message: str,
        *,
        reply: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "task_event",
            "taskId": task_id,
            "event": event_type,
            "eventType": event_type,
            "message": message[:320],
            "timestamp": _now_ms(),
        }
        if reply:
            payload["reply"] = reply[:320]
        await self.send_json(payload)

    async def emit_cursor_for_command(self, cmd: ActionCommand, frame: ScreenFrame | None) -> None:
        verb = cmd.verb.lower()
        if verb in ("noop", "done", "say", "wait", "escalate", "open_app", "open_url"):
            return
        x: int | None = None
        y: int | None = None
        if "x" in cmd.args and "y" in cmd.args:
            x, y = int(cmd.args["x"]), int(cmd.args["y"])
        elif "x2" in cmd.args and "y2" in cmd.args:
            x, y = int(cmd.args["x2"]), int(cmd.args["y2"])
        elif "x1" in cmd.args and "y1" in cmd.args:
            x, y = int(cmd.args["x1"]), int(cmd.args["y1"])

        if sys.platform == "darwin":
            _, _, pw_f, ph_f = get_macos_logical_bounds()
            pw, ph = max(1, int(round(pw_f))), max(1, int(round(ph_f)))
        else:
            _, _, pw, ph = get_windows_primary_bounds()
        fw = frame.width if (frame and frame.width > 0) else pw
        fh = frame.height if (frame and frame.height > 0) else ph
        if x is None or y is None:
            nx, ny = 0.5, 0.5
            screen_x, screen_y = pw // 2, ph // 2
        elif self.runtime.cfg.agent.coord_space == "pixel":
            nx = max(0.0, min(1.0, x / max(1.0, float(fw - 1))))
            ny = max(0.0, min(1.0, y / max(1.0, float(fh - 1))))
            screen_x = int(round(nx * max(1, pw - 1)))
            screen_y = int(round(ny * max(1, ph - 1)))
        else:
            nx = max(0.0, min(1.0, x / 1000.0))
            ny = max(0.0, min(1.0, y / 1000.0))
            screen_x = int(round(nx * max(1, pw - 1)))
            screen_y = int(round(ny * max(1, ph - 1)))

        label = cmd.raw[:48]
        await self.send_json(
            {
                "type": "cursor_target",
                "x": screen_x,
                "y": screen_y,
                "nx": round(nx, 4),
                "ny": round(ny, 4),
                "action": _cursor_action_kind(verb),
                "label": label,
                "timestamp": _now_ms(),
            }
        )

    async def _on_runtime_event(self, ev: EngineEvent) -> None:
        tid = self.current_task_id
        tr_id = self.current_trace_id
        if ev.type == "action.emit":
            raw = str(ev.data.get("raw") or "")
            verb = str(ev.data.get("verb") or "")
            if verb and verb != "noop":
                await self.push_status("acting", f"正在执行：{raw}", task_id=tid)
                if tr_id and self.runtime.llm.last_ttft_ms is not None:
                    self.telemetry.record_stage(tr_id, "vlm_first_token_ms", float(self.runtime.llm.last_ttft_ms))
        elif ev.type == "action.result":
            raw = str(ev.data.get("raw") or "")
            ok = bool(ev.data.get("ok"))
            err = ev.data.get("error")
            elapsed = ev.data.get("elapsed_ms")
            if tr_id and isinstance(elapsed, (int, float)):
                self.telemetry.record_stage(tr_id, "action_exec_ms", float(elapsed))
            if tid:
                self.task_ledger.update(tid, inc_step=True, summary=f"步骤{'完成' if ok else '失败'}：{raw}")
                msg = f"步骤完成：{raw}" if ok else f"步骤失败：{raw} ({err})"
                await self.push_task_event(tid, "step_done", msg)
        elif ev.type == "reflection.started":
            await self.push_status("planning", "正在校验画面并规划下一步...", task_id=tid)
        elif ev.type == "assistant.reply":
            text = str(ev.data.get("text") or "").strip()
            if text and tid:
                self._last_task_reply = text
                if self.memory_store is not None:
                    self.memory_store.record_turn(self.session_id, "assistant", text, kind="reply", task_id=tid)
                await self.push_task_event(tid, "step_done", text, reply=text)
        elif ev.type == "error":
            msg = str(ev.data.get("message") or "执行发生异常")
            await self.push_status("error", msg, task_id=tid)

    async def _cancel_active_runner(self, reason: str, *, emit_aborted: bool = True) -> None:
        old_tid = self.current_task_id
        self.approval_gate.cancel_all(reason)
        await self.runtime.stop_current(reason=reason)
        runner = self._task_runner
        if runner is not None and not runner.done() and runner is not asyncio.current_task():
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        self._task_runner = None
        self._pending_steers.clear()
        self._queued_intents.clear()
        if old_tid and emit_aborted:
            await self.push_task_event(old_tid, "aborted", f"任务已中止：{reason}")
        self.current_task_id = None
        self.current_goal = None
        self._last_task_reply = None

    async def handle_user_intent(self, msg: dict[str, Any]) -> None:
        text = str(msg.get("text") or msg.get("message") or "").strip()
        if not text:
            return
        task_id = str(msg.get("id") or msg.get("taskId") or f"task_{uuid.uuid4().hex[:10]}")
        trace_id = str(msg.get("traceId") or f"tr_{uuid.uuid4().hex[:12]}")
        mode = str(msg.get("mode") or "auto").strip().lower()
        kind = str(msg.get("kind") or "cua").strip().lower()
        origin_call_id = str(msg.get("callId") or "") or None

        # Zero-LLM explicit speech preference control ("先别说话" / "完成时告诉我" / "恢复默认")
        if pref := parse_speech_preference(text):
            new_mode, dur_s = pref
            self.speech_pref.mode = new_mode
            self.speech_pref.expires_at = (time.monotonic() + dur_s) if dur_s is not None else None
            label = {"quiet": "已切换为静音模式", "announce_on_finish": "仅在任务完成时播报", "default": "已恢复默认语音播报"}[new_mode]
            await self.bus.publish(
                "speech.preference",
                {"mode": new_mode, "durationS": dur_s, "summary": label},
                source="sidecar",
                trace_id=trace_id,
            )
            await self.push_task_event(task_id, "completed", label, reply=label if new_mode != "quiet" else None)
            await self.push_status("idle", label, task_id=None)
            return

        if self.memory_store is not None:
            self.memory_store.record_turn(self.session_id, "user", text, kind=kind, task_id=task_id)

        self.task_ledger.create(text, task_id=task_id, kind=kind, trace_id=trace_id, origin_call_id=origin_call_id)
        self.telemetry.start_trace(trace_id=trace_id, task_id=task_id, intent=text, route=kind)
        await self.bus.publish(
            "task.delegated",
            {"taskId": task_id, "goal": text, "mode": mode, "kind": kind},
            source="foreground",
            trace_id=trace_id,
            task_id=task_id,
        )

        # Cancel any in-flight speculative planner warm-up as soon as real planning starts
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
            self._warmup_task = None

        # Direct coding-agent / MCP delegation via unified `delegate_task`
        if kind == "coding":
            agent_id = str(msg.get("agent") or "claude").strip().lower()
            workspace = str(msg.get("workspace") or "").strip() or None
            use_wt = bool(msg.get("useWorktree", False))
            asyncio.create_task(self._execute_coding_task(task_id, trace_id, agent_id, text, workspace, use_wt))
            return

        # Full-duplex sequential chaining: if the user says "点输入框" and immediately follows up with
        # "输入 xxx" / "回车" while the click task is still finishing, queue the follow-up instead of
        # aborting the in-flight click (which would otherwise lose the click target & input focus).
        if self._task_runner is not None and not self._task_runner.done():
            if is_follow_up_input_intent(text) and len(self._queued_intents) < 4:
                self._queued_intents.append((task_id, text, mode, trace_id))
                await self.push_task_event(task_id, "started", f"等待上一步点击完成后立即执行：{text}")
                return
            await self._cancel_active_runner("superseded_by_new_intent", emit_aborted=True)

        self._start_intent_task(task_id, text, mode, trace_id=trace_id)

    async def _execute_coding_task(
        self,
        task_id: str,
        trace_id: str,
        agent_id: str,
        prompt: str,
        workspace: str | None,
        use_worktree: bool,
    ) -> None:
        self.task_ledger.update(task_id, status="running", summary=f"正在运行本地 Coding Agent ({agent_id})...")
        await self.push_task_event(task_id, "started", f"正在交由 {agent_id} 处理：{prompt}")
        try:
            res = await self.tool_bridge.run_coding_agent(
                agent_id,
                prompt,
                workspace=workspace,
                use_worktree=use_worktree,
                run_id=task_id,
            )
            ok = bool(res.get("ok"))
            reply_text = (res.get("stdout") or res.get("stderr") or ("执行完成" if ok else "执行失败"))[:300]
            outcome = "completed" if ok else "failed"
            self.task_ledger.update(task_id, status=outcome, summary=reply_text, reply=reply_text)
            self.telemetry.finish_trace(trace_id, status=outcome, route="coding")
            if self.memory_store is not None:
                self.memory_store.record_receipt(self.session_id, task_id, prompt, outcome, reply_text)
            await self.bus.publish(
                "task.finished",
                {"taskId": task_id, "outcome": outcome, "summary": reply_text},
                source="coding_bridge",
                trace_id=trace_id,
                task_id=task_id,
            )
            await self.push_task_event(task_id, outcome, reply_text, reply=reply_text)
        except Exception as exc:
            err = f"Coding Agent 执行异常：{exc}"
            self.task_ledger.update(task_id, status="failed", summary=err)
            self.telemetry.finish_trace(trace_id, status="failed", route="coding")
            await self.push_task_event(task_id, "failed", err)

    def _start_intent_task(self, task_id: str, text: str, mode: str, *, trace_id: str | None = None) -> None:
        self.current_task_id = task_id
        self.current_trace_id = trace_id
        self.current_goal = text
        self._last_task_reply = None
        self._pending_steers.clear()
        self.task_ledger.update(task_id, status="running", summary=f"开始执行：{text}")
        self._task_runner = asyncio.create_task(self._execute_intent(task_id, text, mode, trace_id=trace_id))

    async def _execute_intent(self, task_id: str, text: str, mode: str, *, trace_id: str | None = None) -> None:
        completed_ok = False
        try:
            await self.push_task_event(task_id, "started", f"开始执行：{text}")

            # Check intent-level safety guardrail up front for explicit high-risk commands
            if self.runtime.cfg.agent.safety_confirm_enabled:
                intent_risk = assess_intent_risk(text, active_app=self._refresh_active_app())
                if intent_risk.requires_confirm:
                    await self.push_status("waiting_confirm", f"等待确认：{intent_risk.description}", task_id=task_id)
                    approved, reason = await self.approval_gate.request_approval(
                        action=intent_risk.action,
                        description=intent_risk.description,
                        risk_level=intent_risk.level,
                        target=intent_risk.target,
                        task_id=task_id,
                        category=intent_risk.category,
                        emit_request=self.send_json,
                        timeout_s=self.runtime.cfg.agent.safety_confirm_timeout_s,
                    )
                    if not approved:
                        self.task_ledger.update(task_id, status="aborted", summary=f"高危任务已取消（{reason}）")
                        self.telemetry.finish_trace(trace_id, status="aborted")
                        await self.push_task_event(task_id, "aborted", f"高危任务已取消（{reason}）")
                        await self.push_status("idle", "已取消高危操作", task_id=None)
                        return
                    self._preapproved_tasks.add(task_id)

            # System 1 Fast Path: sub-100ms atomic execution without VLM latency
            t_intent0 = time.perf_counter()
            fast_cmds = match_fast_path_commands(text, frame=self.runtime.latest_frame)
            if fast_cmds is None:
                direct_type_cmds = match_direct_type_commands(text)
                if direct_type_cmds is not None:
                    recent_click = self._has_recent_click(window_s=30.0)
                    os_focused = False
                    if not recent_click and mode != "fast":
                        os_focused = await asyncio.to_thread(has_windows_focused_text_input)
                    if mode == "fast" or recent_click or os_focused:
                        # If a click happened moments ago, ensure brief focus settle before typing
                        if recent_click:
                            since_click_s = time.monotonic() - self._last_click_at
                            if 0.0 <= since_click_s < 0.14:
                                await asyncio.sleep(0.14 - since_click_s)
                        fast_cmds = direct_type_cmds

            if fast_cmds is not None and mode in ("fast", "auto"):
                await self.push_status("acting", f"快路径执行：{text}", task_id=task_id)
                for cmd in fast_cmds:
                    res = await self._guarded_executor.execute(cmd, self.runtime.latest_frame)
                    if not res.ok:
                        await self.push_task_event(task_id, "failed", f"执行失败：{res.error or cmd.raw}")
                        await self.push_status("error", f"快路径失败：{res.error}", task_id=task_id)
                        return
                    await self.push_task_event(task_id, "step_done", f"已完成：{cmd.raw}")
                dt_fast = (time.perf_counter() - t_intent0) * 1000.0
                print(
                    f"[FAST_PATH] {text!r} -> {', '.join(c.raw for c in fast_cmds)} in {dt_fast:.1f}ms",
                    flush=True,
                )
                self.telemetry.record_stage(trace_id, "action_exec_ms", dt_fast)
                self.telemetry.finish_trace(trace_id, status="completed", route="fast_path")
                self.task_ledger.update(task_id, status="completed", summary=f"已完成：{text}")
                if self.memory_store is not None:
                    self.memory_store.record_receipt(self.session_id, task_id, text, "completed", f"快路径已完成：{text}")
                await self.bus.publish(
                    "task.finished",
                    {"taskId": task_id, "outcome": "completed", "route": "fast_path", "summary": f"已完成：{text}"},
                    source="sidecar",
                    trace_id=trace_id,
                    task_id=task_id,
                )
                await self.push_task_event(task_id, "completed", f"已完成：{text}")
                await self.push_status("idle", f"已完成：{text}", task_id=None)
                completed_ok = True
                return

            if mode == "fast":
                # Gracefully fall back to System 2 VLM instead of hard-failing when the voice model
                # misclassifies a visual click/type request as `mode="fast"`.
                print(
                    f"[FAST_PATH] miss for mode=fast ({text!r}), escalating to System 2 VLM",
                    flush=True,
                )

            # Fail fast on macOS when Screen Recording or Accessibility permission is missing
            # (avoids blank-screen VLM loops and 12-round reflection loops on click failure)
            perm_err = self._macos_permission_error()
            if perm_err:
                print(f"[PERMISSION] {perm_err}", flush=True)
                await self.push_task_event(task_id, "failed", perm_err)
                await self.push_status("error", perm_err, task_id=None)
                return

            # System 2 Slow VLM Planning & Execution Loop (with single-step steer re-plan loop)
            current_prompt = text
            while True:
                await self.push_status("planning", f"正在规划：{current_prompt}", task_id=task_id)
                try:
                    result = await self.runtime.submit_text(current_prompt, source="sidecar", wait=True)
                    status = str(result.get("status") or "completed")
                except asyncio.CancelledError:
                    if self._pending_steers and not self._closed:
                        result = {"status": "stopped"}
                        status = "stopped"
                    else:
                        raise

                # If user sent mid-flight `steer` feedback while running, immediately replan on next beat!
                if self._pending_steers:
                    feedback = "；".join(self._pending_steers)
                    self._pending_steers.clear()
                    current_prompt = (
                        f"原任务：{text}\n"
                        f"【用户中途实时纠偏】：{feedback}\n"
                        "请立刻根据最新屏幕截图与上述纠偏指令调整下一步操作。"
                    )
                    self.current_goal = f"{text}（纠偏：{feedback}）"
                    await self.push_task_event(task_id, "step_done", f"已采纳纠偏并重新规划：{feedback}")
                    continue

                if status == "completed":
                    final_reply = self._last_task_reply
                    done_msg = final_reply if final_reply else f"任务完成：{text}"
                    self.task_ledger.update(task_id, status="completed", summary=done_msg, reply=final_reply)
                    self.telemetry.finish_trace(trace_id, status="completed", route="vlm")
                    if self.memory_store is not None:
                        self.memory_store.record_receipt(self.session_id, task_id, text, "completed", done_msg)
                    await self.bus.publish(
                        "task.finished",
                        {"taskId": task_id, "outcome": "completed", "route": "vlm", "summary": done_msg},
                        source="sidecar",
                        trace_id=trace_id,
                        task_id=task_id,
                    )
                    await self.push_task_event(task_id, "completed", done_msg, reply=final_reply)
                    await self.push_status("idle", final_reply or f"已完成：{text}", task_id=None)
                    completed_ok = True
                elif status == "stopped":
                    self.task_ledger.update(task_id, status="aborted", summary="任务已中止")
                    self.telemetry.finish_trace(trace_id, status="aborted", route="vlm")
                    await self.push_task_event(task_id, "aborted", "任务已中止")
                    await self.push_status("idle", "已中止当前任务", task_id=None)
                else:
                    err_msg = str(result.get("error") or status)
                    self.task_ledger.update(task_id, status="failed", summary=f"任务未完成：{err_msg}")
                    self.telemetry.finish_trace(trace_id, status="failed", route="vlm")
                    if self.memory_store is not None:
                        self.memory_store.record_receipt(self.session_id, task_id, text, "failed", err_msg)
                    await self.push_task_event(task_id, "failed", f"任务未完成：{err_msg}")
                    await self.push_status("error", f"执行异常：{err_msg}", task_id=task_id)
                break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.task_ledger.update(task_id, status="failed", summary=f"执行异常：{exc}")
            self.telemetry.finish_trace(trace_id, status="failed")
            await self.push_task_event(task_id, "failed", f"执行异常：{exc}")
            await self.push_status("error", f"执行异常：{exc}", task_id=task_id)
        finally:
            self._preapproved_tasks.discard(task_id)
            if self.current_task_id == task_id:
                self.current_task_id = None
                self.current_trace_id = None
                self.current_goal = None
            if completed_ok and not self._closed and self._queued_intents:
                next_tid, next_text, next_mode, next_tr = self._queued_intents.pop(0)
                self._start_intent_task(next_tid, next_text, next_mode, trace_id=next_tr)
            elif not completed_ok and self._queued_intents:
                self._queued_intents.clear()

    async def handle_steer(self, msg: dict[str, Any]) -> None:
        feedback = str(msg.get("feedback") or "").strip()
        if not feedback:
            return
        task_id = str(msg.get("taskId") or self.current_task_id or "")
        if not self.current_task_id or self._task_runner is None or self._task_runner.done():
            # No running task -> treat steer directly as a new intent
            await self.handle_user_intent({"id": task_id or None, "text": feedback, "mode": "auto"})
            return

        # Queue steering feedback and immediately interrupt the current step so replanning happens in 1 step!
        self._pending_steers.append(feedback)
        self.runtime.push_live_stream_update(speech=feedback)
        await self.push_status("planning", f"收到纠偏，正在即时重规划：{feedback}", task_id=self.current_task_id)
        await self.runtime.stop_current(reason="steer_replan")

    async def handle_abort(self, msg: dict[str, Any]) -> None:
        reason = str(msg.get("reason") or "user_abort")
        await self._cancel_active_runner(reason, emit_aborted=True)
        await self.push_status("idle", f"已急停（{reason}）", task_id=None)

    async def handle_confirm_response(self, msg: dict[str, Any]) -> None:
        confirm_id = str(msg.get("confirmId") or "")
        approved = bool(msg.get("approved", False))
        decision = msg.get("decision")
        if confirm_id:
            self.approval_gate.resolve(
                confirm_id,
                approved,
                decision=str(decision) if isinstance(decision, str) else None,
            )

    async def handle_session_config(self, msg: dict[str, Any]) -> None:
        cfg_llm = self.runtime.cfg.llm
        cfg_agent = self.runtime.cfg.agent
        if isinstance(msg.get("provider"), str) and msg["provider"].strip():
            cfg_llm.provider = msg["provider"].strip().lower()
            self.base_runtime.cfg.llm.provider = cfg_llm.provider
        if isinstance(msg.get("vlmEndpoint"), str) and sanitize_ascii_field(msg["vlmEndpoint"]):
            new_base = sanitize_ascii_field(msg["vlmEndpoint"]).rstrip("/")
            endpoint_changed = new_base != cfg_llm.base_url
            cfg_llm.base_url = new_base
            self.base_runtime.cfg.llm.base_url = cfg_llm.base_url
            if endpoint_changed:
                self.runtime._server_len_checked = False
                self._schedule_llm_warmup()
        if isinstance(msg.get("model"), str) and sanitize_ascii_field(msg["model"]):
            cfg_llm.model = sanitize_ascii_field(msg["model"])
            self.base_runtime.cfg.llm.model = cfg_llm.model
        if isinstance(msg.get("antigravityModel"), str) and msg["antigravityModel"].strip():
            cfg_llm.antigravity_model = msg["antigravityModel"].strip()
            self.base_runtime.cfg.llm.antigravity_model = cfg_llm.antigravity_model
        if isinstance(msg.get("apiKey"), str):
            key = sanitize_ascii_field(msg["apiKey"])
            cfg_llm.api_key_value = key
            cfg_llm.api_key_cleared = key == ""
            self.base_runtime.cfg.llm.api_key_value = key
            self.base_runtime.cfg.llm.api_key_cleared = key == ""
        if isinstance(msg.get("dpiMode"), str) and msg["dpiMode"].strip():
            cfg_agent.dpi_mode = set_windows_dpi_mode(msg["dpiMode"].strip())
            self.base_runtime.cfg.agent.dpi_mode = cfg_agent.dpi_mode
        if isinstance(msg.get("safetyConfirmEnabled"), bool):
            cfg_agent.safety_confirm_enabled = msg["safetyConfirmEnabled"]
        if isinstance(msg.get("safetyConfirmTimeoutS"), (int, float)):
            cfg_agent.safety_confirm_timeout_s = max(1.0, float(msg["safetyConfirmTimeoutS"]))
            self.approval_gate.default_timeout_s = cfg_agent.safety_confirm_timeout_s
        if isinstance(msg.get("dryRun"), bool):
            cfg_agent.dry_run = msg["dryRun"]
            if not self.base_runtime._custom_executor:
                self._guarded_executor.inner = (
                    DryRunExecutor()
                    if cfg_agent.dry_run
                    else make_platform_executor(
                        target=normalize_device_target(cfg_agent.device_target),
                        dry_run=False,
                        coord_space=cfg_agent.coord_space,
                        adb_serial=cfg_agent.adb_serial,
                        adb_path=cfg_agent.adb_path,
                    )
                )
        if isinstance(msg.get("coordSpace"), str) and msg["coordSpace"].strip():
            cs = msg["coordSpace"].strip().lower()
            if cs in ("pixel", "1000", "normalized"):
                cfg_agent.coord_space = cs
                self.base_runtime.cfg.agent.coord_space = cs
                if hasattr(self._guarded_executor.inner, "coord_space"):
                    self._guarded_executor.inner.coord_space = cs  # type: ignore[attr-defined]
                self.runtime.sync_target_prompt()
        if isinstance(msg.get("frameFps"), (int, float)):
            self._frame_fps = max(0.2, min(4.0, float(msg["frameFps"])))
        if isinstance(msg.get("frameStreamEnabled"), bool):
            self._set_frame_stream(msg["frameStreamEnabled"])
        if isinstance(msg.get("screenshotMode"), str):
            sm = msg["screenshotMode"].strip().lower()
            if sm in ("always", "auto", "off"):
                cfg_agent.screenshot_mode = sm
                self.base_runtime.cfg.agent.screenshot_mode = sm
        if isinstance(msg.get("opsGroupEnabled"), bool):
            cfg_agent.ops_group_enabled = msg["opsGroupEnabled"]
            self.base_runtime.cfg.agent.ops_group_enabled = msg["opsGroupEnabled"]
        if isinstance(msg.get("plannerPrewarmEnabled"), bool):
            cfg_agent.planner_prewarm_enabled = msg["plannerPrewarmEnabled"]
            self.base_runtime.cfg.agent.planner_prewarm_enabled = msg["plannerPrewarmEnabled"]

        await self.push_status(self.state, "配置已热更新", task_id=self.current_task_id)

    def _set_frame_stream(self, enabled: bool) -> None:
        self._frame_stream_enabled = enabled
        if enabled and (self._frame_stream_task is None or self._frame_stream_task.done()):
            self._frame_stream_task = asyncio.create_task(self._frame_stream_loop())
        elif not enabled and self._frame_stream_task is not None and not self._frame_stream_task.done():
            self._frame_stream_task.cancel()
            self._frame_stream_task = None

    async def _frame_stream_loop(self) -> None:
        """Forward low-FPS (~1 FPS or change-triggered) JPEG frames directly at 640px for Omni."""
        try:
            while not self._closed and self._frame_stream_enabled:
                interval = 1.0 / max(0.2, self._frame_fps)
                try:
                    self._stream_seq += 1
                    frame = await asyncio.to_thread(
                        self._provide_frame, self._stream_seq, max_edge=640, jpeg_quality=55
                    )
                    if (
                        not self._blank_frame_warned
                        and not callable(self._frame_capturer)
                        and await asyncio.to_thread(is_likely_blank_screen_frame, frame.jpeg_bytes)
                    ):
                        self._blank_frame_warned = True
                        print(
                            "[SCREEN] 检测到纯色空白截屏（大概率缺少屏幕录制权限），请检查系统隐私设置并重启终端。",
                            flush=True,
                        )
                    ratio = await asyncio.to_thread(
                        SkyDiveRuntime._visual_diff_ratio,
                        self._last_pushed_frame_bytes,
                        frame.jpeg_bytes,
                    )
                    if self._last_pushed_frame_bytes is None or ratio >= 0.035:
                        self._last_pushed_frame_bytes = frame.jpeg_bytes
                        compact = (
                            frame
                            if max(frame.width, frame.height) <= 640
                            else await asyncio.to_thread(
                                SkyDiveRuntime._downscale_frame, frame, 640, jpeg_quality=55
                            )
                        )
                        await self.send_json(
                            {
                                "type": "screen_frame",
                                "seq": frame.seq,
                                "width": compact.width,
                                "height": compact.height,
                                "mimeType": compact.mime_type,
                                "data": base64.b64encode(compact.jpeg_bytes).decode("ascii"),
                                "changeRatio": round(ratio, 4),
                                "activeApp": self._refresh_active_app() or None,
                                "timestamp": _now_ms(),
                            }
                        )
                except Exception:
                    pass
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise

    async def run(self) -> None:
        await self.ws.accept()
        unsub_models = None
        if self._model_manager is not None and hasattr(self._model_manager, "subscribe"):
            q = self._model_manager.subscribe()

            async def _pump_model_events() -> None:
                try:
                    while not self._closed:
                        ev = await q.get()
                        await self.send_json({"type": "model_download_progress", **ev})
                except asyncio.CancelledError:
                    raise

            model_task = asyncio.create_task(_pump_model_events())
            unsub_models = (q, model_task)

        try:
            perm_err = self._macos_permission_error()
            if perm_err:
                print(f"[PERMISSION] {perm_err}", flush=True)
                await self.push_status("error", perm_err, task_id=None)
            else:
                await self.push_status("idle", "Sidecar 已连接，等待指令", task_id=None)
            self._schedule_llm_warmup()
            while True:
                raw = await self.ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await self.push_status("error", "收到无效 JSON 消息")
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "").strip().lower()
                if mtype in ("user_intent", "delegate_task"):
                    await self.handle_user_intent(msg)
                elif mtype == "steer":
                    await self.handle_steer(msg)
                elif mtype == "abort":
                    await self.handle_abort(msg)
                elif mtype == "confirm_response":
                    await self.handle_confirm_response(msg)
                elif mtype == "session_config":
                    await self.handle_session_config(msg)
                elif mtype == "telemetry_report":
                    self.telemetry.ingest_foreground_report(msg)
                elif mtype == "prewarm":
                    self._schedule_llm_warmup(force_prewarm=True)
                elif mtype == "ping":
                    await self.send_json({"type": "pong", "timestamp": _now_ms()})
        except WebSocketDisconnect:
            pass
        finally:
            self._closed = True
            self._set_frame_stream(False)
            if self._warmup_task is not None and not self._warmup_task.done():
                wt = self._warmup_task
                self._warmup_task = None
                wt.cancel()
                await asyncio.gather(wt, return_exceptions=True)
            else:
                self._warmup_task = None
            await self._cancel_active_runner("ws_disconnect", emit_aborted=False)
            if unsub_models is not None:
                q, mtask = unsub_models
                mtask.cancel()
                await asyncio.gather(mtask, return_exceptions=True)
                self._model_manager.unsubscribe(q)
            await self.runtime.aclose()
