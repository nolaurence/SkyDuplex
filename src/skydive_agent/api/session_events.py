"""会话任务状态跟踪与运行时事件转发模块。

职责：
  - 维护会话内的任务台账（`task_id` 自增、活动任务笔记追加、批量结束并派发 `task.updated` / `task.outcome`）；
  - 将 `SkyDiveRuntime` 产出的 `EngineEvent` 映射为前端状态标签、日志摘要与终态收敛动作。
"""
from __future__ import annotations

from typing import Any

from ..types import EngineEvent

# `task.completed` 原始状态到客户端 `task.outcome` 语义枚举的映射表
_COMPLETED_OUTCOME_MAP: dict[str, str] = {
    "completed": "completed",
    "max_steps": "max_steps",
    "paused": "paused",
    "error": "error",
    "stopped": "cancelled",
}

# 因新输入或中句抢跑而让位的停止原因集合
_SUPERSEDED_STOP_REASONS: frozenset[str] = frozenset(
    {
        "superseded_by_new_input",
        "superseded_by_partial_speech",
        "superseded_by_instant_partial",
    }
)


class SessionEventBridge:
    """管理单个会话的任务台账与 `EngineEvent` 到 WebSocket 协议事件的转发。"""

    def __init__(self, session: Any) -> None:
        self._session = session
        self.task_serial: int = 0
        self.active_task_id: str | None = None
        self.tasks: dict[str, dict[str, Any]] = {}
        self.step_fast_said: bool = False

    def mark_fast_said(self) -> None:
        """标记当前步骤已通过快速模式主动播报语音/气泡。"""
        self.step_fast_said = True

    def append_task_note(self, note: str) -> None:
        """向当前活动任务的笔记列表追加一条执行摘要。"""
        if self.active_task_id and self.active_task_id in self.tasks:
            self.tasks[self.active_task_id]["notes"].append(note)

    async def open_task(self, title: str, *, max_title_len: int | None = None) -> dict[str, Any]:
        """创建并广播一条新的活动任务记录。"""
        self.task_serial += 1
        tid = str(self.task_serial)
        self.active_task_id = tid
        clean_title = title[:max_title_len] if max_title_len is not None else title
        rec: dict[str, Any] = {"task_id": tid, "title": clean_title, "state": "active", "notes": []}
        self.tasks[tid] = rec
        await self._session.emit("task.updated", **rec)
        return rec

    async def close_active_tasks(
        self,
        final_state: str = "stopped",
        *,
        outcome: str | None = None,
        reason: str | None = None,
    ) -> None:
        """收敛并关闭所有仍处于 `active` 状态的任务，广播 `task.updated` 与 `task.outcome`。"""
        eff_outcome = outcome or ("completed" if final_state == "done" else "cancelled")
        closed_ids: list[str] = []

        async def _finalize_rec(tid: str, rec: dict[str, Any]) -> None:
            rec["state"] = final_state
            rec["outcome"] = eff_outcome
            if reason:
                rec["reason"] = reason
            await self._session.emit("task.updated", **rec)
            await self._session.emit(
                "task.outcome",
                task_id=tid,
                state=final_state,
                outcome=eff_outcome,
                reason=reason,
            )

        if self.active_task_id and self.active_task_id in self.tasks:
            rec = self.tasks[self.active_task_id]
            if rec.get("state") == "active":
                await _finalize_rec(self.active_task_id, rec)
                closed_ids.append(self.active_task_id)
        for tid, rec in list(self.tasks.items()):
            if tid not in closed_ids and rec.get("state") == "active":
                await _finalize_rec(tid, rec)
        self.active_task_id = None

    async def on_runtime_event(self, ev: EngineEvent) -> None:
        """消费 `SkyDiveRuntime` 发出的内部事件并同步更新前端标签与任务终态。"""
        try:
            if ev.type == "task.started":
                self.step_fast_said = False
                if ev.data.get("source") == "screen_watch":
                    await self.open_task(str(ev.data.get("goal") or "Proactive assist"))
                await self._session.set_label("Working", detail="Action")
            elif ev.type == "action.emit":
                verb = str(ev.data.get("verb") or "").lower()
                print(f"[FAST step={ev.data.get('step')}] {ev.data.get('raw')}", flush=True)
                if self._session.runtime._state == "watching":
                    if verb == "noop":
                        self._session._consecutive_watch_noops += 1
                    else:
                        self._session._consecutive_watch_noops = 0
                if verb != "noop":
                    await self._session.set_label("Working", detail="Action")
            elif ev.type == "reflection.started":
                await self._session.set_label("Working", detail="Planning")
            elif ev.type == "history.recalling":
                await self._session.set_label("Working", detail="Search")
            elif ev.type == "history.recalled":
                print(
                    f"[RECALL step={ev.data.get('step')}] range={ev.data.get('range')} "
                    f"lines={ev.data.get('matched_lines')} frames={ev.data.get('attached_frames')}",
                    flush=True,
                )
                self.append_task_note(
                    f"Memory recall ({ev.data.get('range')}, {ev.data.get('attached_frames')} frames)"
                )
                await self._session.set_label("Working", detail="Planning")
            elif ev.type == "bash.started":
                await self._session.set_label("Working", detail="Tool")
            elif ev.type == "bash.result":
                cmd_head = str(ev.data.get("command") or "").strip().splitlines()[0][:60]
                print(
                    f"[BASH step={ev.data.get('step')}] rc={ev.data.get('exit_code')} "
                    f"{ev.data.get('elapsed_ms')}ms cmd={cmd_head!r}",
                    flush=True,
                )
                self.append_task_note(f"Bash (rc={ev.data.get('exit_code')}): {cmd_head}")
                await self._session.set_label("Working", detail="Planning")
            elif ev.type == "reflection.json":
                dec = ev.data.get("decision") or {}
                plan = str(dec.get("next_action_plan") or "").strip()
                print(
                    f"[REFLECT step={ev.data.get('step')}] {ev.data.get('elapsed_ms')}ms "
                    f"done={dec.get('task_completed')} cont={dec.get('should_continue')} "
                    f"plan={plan[:100]!r}",
                    flush=True,
                )
                if plan:
                    self.append_task_note(plan)
                self.step_fast_said = False
                if dec.get("should_continue") and not dec.get("task_completed"):
                    await self._session.set_label("Working", detail="Action")
            elif ev.type == "task.completed":
                status = str(ev.data.get("status", "completed"))
                if status in ("early_acted", "early_noop"):
                    if self._session.runtime._state != "running" and self._session._asr_in_flight == 0:
                        await self._session.set_label("Listening" if self._session.live_on else "Idle")
                    return
                mapped_outcome = _COMPLETED_OUTCOME_MAP.get(status, status)
                await self._session._close_active_tasks(
                    "done" if status == "completed" else "stopped",
                    outcome=mapped_outcome,
                    reason=status,
                )
                await self._session.set_label("Listening" if self._session.live_on else "Idle")
            elif ev.type == "task.stopped":
                stop_reason = str(ev.data.get("reason") or "user_stop")
                stop_outcome = "superseded" if stop_reason in _SUPERSEDED_STOP_REASONS else "cancelled"
                await self._session._close_active_tasks("stopped", outcome=stop_outcome, reason=stop_reason)
                if stop_reason not in ("superseded_by_new_input", "superseded_by_partial_speech"):
                    await self._session.set_label("Listening" if self._session.live_on else "Paused")
            elif ev.type == "error":
                stage = str(ev.data.get("stage", "runtime"))
                msg = str(ev.data.get("message") or "Unknown error")[:200]
                print(f"[ERROR] {stage}: {msg}", flush=True)
                await self._session.emit("error", code=stage, message=msg)
                if ev.data.get("goal") is not None or self._session.runtime.is_idle:
                    await self._session._close_active_tasks(
                        "stopped",
                        outcome="error",
                        reason=f"{stage}:{msg[:80]}",
                    )
                    await self._session.set_label("Listening" if self._session.live_on else "Idle")
        except Exception:
            pass


__all__ = ["SessionEventBridge"]
