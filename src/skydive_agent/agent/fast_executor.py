"""流式 Fast-Action 解析、行级并发分派与闭环步进控制。

从 `runtime.py` 拆出，集中管理：
- 动词分类常量（overlay、原子 GUI 动作、early partial 安全动词）与自适应 settle 时长计算
- 流式 token -> `LineActionParser` -> 并发 `executor_worker` 管道（支持软暂停、取消、`early_partial` 门控、
  `@eN` 元素引用解析与 `STALE_REF` 拦截、overlay/GUI 即时下发、`say` 广播及异常无损中断提交）
- 事件驱动可打断 `wait`（语音 <1ms 立即唤醒；视觉动画多帧轨迹聚合）
- Fast 闭环步进、循环/振荡检测升级与指针落点红点反馈摘要拼装
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..actions.parser import LineActionParser
from ..types import ActionCommand, ActionResult
from .frame_capture import PostActionCaptureOutcome, settle_and_capture_post_action
from .perception import build_step_latency_record, detect_action_cycle, format_step_latency_log
from .turn_context import GoalLoopState, PreparedFastTurn

OVERLAY_VERBS = frozenset({"pen", "marker", "label", "caption", "clear"})
FAST_ATOMIC_VERBS = frozenset(
    {"click", "double_click", "right_click", "move", "scroll", "press", "hotkey", "type"}
)
EARLY_PARTIAL_SAFE_VERBS = OVERLAY_VERBS | frozenset(
    {"say", "open_app", "open_url", "move", "click", "double_click", "scroll", "wait", "noop"}
)


@dataclass
class FastStepOutcome:
    """单步 fast-action 流式生成与并发执行完成后的结构化结果。"""

    raw_action_text: str
    step_results: list[ActionResult]
    fast_usage: dict[str, Any]
    ttft_ms: float | None
    cancelled: bool
    has_real_action: bool
    had_gui_action: bool
    had_overlay: bool
    is_pure_wait: bool
    fast_escalated: bool
    fast_emitted_done: bool


@dataclass
class FastLoopStepEvaluation:
    """Fast 闭环在单步执行后的状态更新与是否退出进入反思阶段的判定结果。"""

    fast_stopped: bool
    consecutive_waits: int
    burst_steps: int
    cycle_len: int
    repeated_same_action: bool
    pending_fast_summary: str


def compute_effective_settle_ms(
    step_results: list[ActionResult],
    *,
    base_ms: int,
    adaptive: bool,
) -> int:
    """计算动作后 settle 休眠毫秒数：原子级 GUI 动作在自适应模式下收敛至 <=60ms。"""
    base = max(0, int(base_ms))
    if base <= 0 or not adaptive:
        return base
    gui_verbs = [
        r.command.verb.lower()
        for r in step_results
        if r.command.verb.lower() not in ("say", "done", "noop", "escalate", "wait", *OVERLAY_VERBS)
    ]
    if gui_verbs and all(v in FAST_ATOMIC_VERBS for v in gui_verbs):
        return min(base, 60)
    return base


async def execute_interruptible_wait(
    cmd: ActionCommand,
    *,
    cancel_event: asyncio.Event,
    live_speech_event: asyncio.Event,
    live_stream_event: asyncio.Event,
    live_stream_frames: list[Any],
    live_stream_notes: list[str],
) -> ActionResult:
    """事件驱动可打断 `wait`：
    - 实时语音到达时 <1ms 立即唤醒；
    - 视觉动画触发时聚合一小段多帧轨迹（最高 180ms），避免单帧过早打断；
    - 持续动画期间最多观测 `min(wait_ms, 550ms)`，同时仍支持语音瞬时打断。
    """
    t_w0 = time.perf_counter()
    wait_ms = max(50, min(int(cmd.args.get("ms", 500)), 2500))
    if not live_speech_event.is_set() and not cancel_event.is_set():
        if not live_stream_frames and not live_stream_notes:
            live_stream_event.clear()
            try:
                await asyncio.wait_for(live_stream_event.wait(), timeout=wait_ms / 1000.0)
            except TimeoutError:
                pass
            # 若因视觉变化（而非语音）被唤醒，额外合并最多 180ms 以捕获运动轨迹帧
            rem_s = (wait_ms / 1000.0) - (time.perf_counter() - t_w0)
            if not live_speech_event.is_set() and live_stream_frames and rem_s > 0.04:
                try:
                    await asyncio.wait_for(live_speech_event.wait(), timeout=min(0.18, rem_s))
                except TimeoutError:
                    pass
        elif live_stream_frames:
            # 持续动态画面中：最多观测 min(wait_ms, 550ms)，语音到达立刻唤醒
            try:
                await asyncio.wait_for(live_speech_event.wait(), timeout=min(wait_ms, 550) / 1000.0)
            except TimeoutError:
                pass
    return ActionResult(
        command=cmd,
        ok=True,
        elapsed_ms=(time.perf_counter() - t_w0) * 1000.0,
    )


async def stream_and_execute_fast_step(
    rt: Any,
    *,
    step: int,
    action_messages: list[dict[str, Any]],
    instant_clear: ActionCommand | None,
    early_partial: bool,
    ephemeral_probe: bool,
    commit_ephemeral_user: Callable[[], None],
    screenshot_omitted: bool = False,
) -> FastStepOutcome:
    """流式读取快模型输出并逐行并发分派执行，支持软暂停、ref 校验与无损中断落盘。"""
    parser = LineActionParser()
    raw_chunks: list[str] = []
    step_results: list[ActionResult] = []
    cmd_queue: asyncio.Queue[ActionCommand | None] = asyncio.Queue()

    async def _executor_worker() -> None:
        while True:
            cmd = await cmd_queue.get()
            if cmd is None:
                return
            if not rt._resume_event.is_set():
                try:
                    await asyncio.wait_for(rt._resume_event.wait(), timeout=6.0)
                except TimeoutError:
                    rt._resume_event.set()
            if rt._cancel_event.is_set():
                continue
            if early_partial and cmd.verb.lower() not in EARLY_PARTIAL_SAFE_VERBS:
                res = ActionResult(
                    command=cmd,
                    ok=True,
                    error="deferred_until_final_speech",
                    elapsed_ms=0.0,
                    simulated=True,
                )
                step_results.append(res)
                continue
            if cmd.verb == "ops_group" and getattr(rt.cfg.agent, "ops_group_enabled", True):
                raw_steps = cmd.args.get("steps") or []
                max_grp = max(1, min(16, int(getattr(rt.cfg.agent, "ops_group_max_steps", 16))))
                receipts: list[dict[str, Any]] = []
                for sub_idx, raw_sub in enumerate(raw_steps[:max_grp]):
                    if rt._cancel_event.is_set():
                        break
                    if not isinstance(raw_sub, dict) or not isinstance(raw_sub.get("verb"), str):
                        continue
                    sub_cmd = ActionCommand(
                        verb=str(raw_sub["verb"]).strip().lower(),
                        args=dict(raw_sub.get("args") or {}),
                        raw=str(raw_sub.get("raw") or raw_sub["verb"]),
                    )
                    resolved_sub, sub_ref_err = rt._resolve_element_refs(sub_cmd)
                    if sub_ref_err is not None or resolved_sub is None:
                        await rt._emit(
                            "action.emit",
                            step=step,
                            group_index=sub_idx,
                            raw=sub_cmd.raw,
                            verb=sub_cmd.verb,
                            args=sub_cmd.args,
                        )
                        sub_res = ActionResult(
                            command=sub_cmd,
                            ok=False,
                            error=sub_ref_err or "STALE_REF",
                            elapsed_ms=0.0,
                        )
                        step_results.append(sub_res)
                        receipts.append(
                            {
                                "index": sub_idx,
                                "raw": sub_cmd.raw,
                                "ok": False,
                                "elapsed_ms": 0.0,
                                "error": sub_res.error,
                            }
                        )
                        await rt._emit("action.result", step=step, group_index=sub_idx, **sub_res.to_dict())
                        break
                    sub_cmd = resolved_sub
                    await rt._emit(
                        "action.emit",
                        step=step,
                        group_index=sub_idx,
                        raw=sub_cmd.raw,
                        verb=sub_cmd.verb,
                        args=sub_cmd.args,
                    )
                    if sub_cmd.verb == "wait":
                        t_w0 = time.perf_counter()
                        w_ms = max(20, min(int(sub_cmd.args.get("ms", 150)), 2000))
                        await asyncio.sleep(w_ms / 1000.0)
                        sub_res = ActionResult(
                            command=sub_cmd,
                            ok=True,
                            elapsed_ms=(time.perf_counter() - t_w0) * 1000.0,
                        )
                    else:
                        sub_res = await rt.executor.execute(sub_cmd, rt._latest_frame)
                    step_results.append(sub_res)
                    receipts.append(
                        {
                            "index": sub_idx,
                            "raw": sub_cmd.raw,
                            "ok": sub_res.ok,
                            "elapsed_ms": round(sub_res.elapsed_ms, 1),
                            "error": sub_res.error,
                        }
                    )
                    await rt._emit("action.result", step=step, group_index=sub_idx, **sub_res.to_dict())
                    if sub_cmd.verb == "say" and str(sub_cmd.args.get("text", "")).strip():
                        await rt._emit(
                            "assistant.reply",
                            step=step,
                            source="fast",
                            text=str(sub_cmd.args["text"]).strip(),
                        )
                    if not sub_res.ok:
                        break
                await rt._emit("ops_group.receipt", step=step, count=len(receipts), receipts=receipts)
                continue
            resolved_cmd, ref_err = rt._resolve_element_refs(cmd)
            if ref_err is not None or resolved_cmd is None:
                await rt._emit("action.emit", step=step, raw=cmd.raw, verb=cmd.verb, args=cmd.args)
                res = ActionResult(
                    command=cmd,
                    ok=False,
                    error=ref_err or "STALE_REF",
                    elapsed_ms=0.0,
                )
                step_results.append(res)
                await rt._emit("action.result", step=step, **res.to_dict())
                continue
            cmd = resolved_cmd
            await rt._emit("action.emit", step=step, raw=cmd.raw, verb=cmd.verb, args=cmd.args)
            if cmd.verb == "wait":
                res = await execute_interruptible_wait(
                    cmd,
                    cancel_event=rt._cancel_event,
                    live_speech_event=rt._live_speech_event,
                    live_stream_event=rt._live_stream_event,
                    live_stream_frames=rt._live_stream_frames,
                    live_stream_notes=rt._live_stream_notes,
                )
            else:
                res = await rt.executor.execute(cmd, rt._latest_frame)
            step_results.append(res)
            await rt._emit("action.result", step=step, **res.to_dict())
            if cmd.verb == "say" and str(cmd.args.get("text", "")).strip():
                await rt._emit(
                    "assistant.reply",
                    step=step,
                    source="fast",
                    text=str(cmd.args["text"]).strip(),
                )

    worker = asyncio.create_task(_executor_worker())
    try:
        if step == 1 and instant_clear:
            raw_chunks.append(instant_clear.raw)
            cmd_queue.put_nowait(instant_clear)
        else:
            async for delta in rt.llm.stream_fast_action(action_messages):
                if rt._cancel_event.is_set():
                    break
                raw_chunks.append(delta)
                for cmd in parser.feed(delta):
                    cmd_queue.put_nowait(cmd)
            if not rt._cancel_event.is_set():
                for cmd in parser.flush():
                    cmd_queue.put_nowait(cmd)
        cmd_queue.put_nowait(None)
        await worker
    except BaseException:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        # 无损中断提交：把已真正执行的动作行写入历史与 KV-cache 记忆，保证上下文严格交替不破坏
        executed_lines = [r.command.raw for r in step_results if r.command.verb != "noop"]
        partial_reply = (
            "\n".join(executed_lines) + "\n# interrupted by user"
            if executed_lines
            else "# interrupted by user before any action executed"
        )
        rt.history.log_actions(step, partial_reply, step_results, ttft_ms=rt.llm.last_ttft_ms)
        if not ephemeral_probe or executed_lines:
            if ephemeral_probe:
                commit_ephemeral_user()
            rt.memory.append_assistant(partial_reply, tag=f"fast_interrupted_step_{step}")
        raise

    if rt._cancel_event.is_set():
        return FastStepOutcome(
            raw_action_text="".join(raw_chunks).strip() or "noop",
            step_results=step_results,
            fast_usage={},
            ttft_ms=None,
            cancelled=True,
            has_real_action=False,
            had_gui_action=False,
            had_overlay=False,
            is_pure_wait=False,
            fast_escalated=False,
            fast_emitted_done=False,
        )

    fast_usage = {} if instant_clear and step == 1 else dict(rt.llm.last_usage)
    ttft_ms = 0.0 if instant_clear and step == 1 else rt.llm.last_ttft_ms
    rt.memory.record_usage(fast_usage)
    raw_action_text = "".join(raw_chunks).strip() or "noop"
    rt.history.log_actions(
        step,
        raw_action_text,
        step_results,
        ttft_ms=ttft_ms,
        screenshot_omitted=screenshot_omitted,
    )

    has_real_action = any(r.command.verb != "noop" for r in step_results)
    had_gui_action = any(
        r.command.verb not in ("say", "done", "noop", "escalate", *OVERLAY_VERBS)
        for r in step_results
    )
    had_overlay = any(r.command.verb in OVERLAY_VERBS for r in step_results)
    is_pure_wait = bool(step_results) and all(r.command.verb == "wait" for r in step_results)
    fast_escalated = any(r.command.verb == "escalate" for r in step_results)
    fast_emitted_done = any(r.command.verb == "done" for r in step_results)

    return FastStepOutcome(
        raw_action_text=raw_action_text,
        step_results=step_results,
        fast_usage=fast_usage,
        ttft_ms=ttft_ms,
        cancelled=False,
        has_real_action=has_real_action,
        had_gui_action=had_gui_action,
        had_overlay=had_overlay,
        is_pure_wait=is_pure_wait,
        fast_escalated=fast_escalated,
        fast_emitted_done=fast_emitted_done,
    )


def evaluate_fast_loop_step(
    *,
    step: int,
    max_steps: int,
    burst_steps: int,
    fast_burst_max_steps: int,
    step_results: list[ActionResult],
    had_gui_action: bool,
    is_pure_wait: bool,
    had_live_motion: bool,
    has_live_stream_frames: bool,
    has_attach_frame: bool,
    fast_emitted_done: bool,
    fast_escalated: bool,
    consecutive_waits: int,
    recent_signatures: list[str],
    marker_pt: tuple[int, int] | None,
) -> FastLoopStepEvaluation:
    """评估单步 fast-action 是否继续留在超低延迟闭环，还是停止并交由慢思考反思验证。"""
    step_signature = "|".join(r.command.raw.strip().lower() for r in step_results)
    next_burst_steps = burst_steps
    if is_pure_wait:
        # 观测动态画面时连续 `wait` 属正常行为：画面仍在变化时放宽上限，避免慢反思中途打断动画观测
        next_waits = consecutive_waits + 1
        cycle_len = 0
        active_motion_now = had_live_motion or has_live_stream_frames or (has_attach_frame and step > 1)
        wait_cap = 16 if (had_live_motion or has_live_stream_frames) else 8
        repeated_same_action = next_waits >= wait_cap
        if active_motion_now and next_burst_steps >= fast_burst_max_steps - 1 and next_waits < wait_cap:
            next_burst_steps = max(1, fast_burst_max_steps - 2)
    else:
        next_waits = 0
        if had_gui_action and step_signature:
            recent_signatures.append(step_signature)
            if len(recent_signatures) > 8:
                del recent_signatures[:-8]
        cycle_len = detect_action_cycle(recent_signatures) if had_gui_action else 0
        repeated_same_action = cycle_len > 0

    fast_stopped = (
        (not step_results)
        or fast_emitted_done
        or fast_escalated
        or (not had_gui_action)
        or repeated_same_action
        or (next_burst_steps >= max(1, fast_burst_max_steps))
        or (step >= max_steps)
    )

    pending_summary = ""
    if not fast_stopped:
        pending_summary = "; ".join(
            f"{r.command.raw} -> {'OK' if r.ok else f'ERR({r.error})'}" for r in step_results
        )
        if marker_pt is not None:
            pending_summary += (
                f" (center red dot marks exact landing point {marker_pt[0]}, {marker_pt[1]}; "
                "if the center dot missed the target, adjust X/Y toward the target center)"
            )

    return FastLoopStepEvaluation(
        fast_stopped=fast_stopped,
        consecutive_waits=next_waits,
        burst_steps=next_burst_steps,
        cycle_len=cycle_len,
        repeated_same_action=repeated_same_action,
        pending_fast_summary=pending_summary,
    )


async def finish_fast_step(
    rt: Any,
    state: GoalLoopState,
    *,
    turn: PreparedFastTurn,
    outcome: FastStepOutcome,
    step_t0: float,
) -> tuple[bool, PostActionCaptureOutcome, FastLoopStepEvaluation, dict[str, Any]]:
    """收尾单步 fast-action：执行动作后新鲜抓帧、记录延迟遥测并判定是否继续留在 fast 闭环。

    返回 `(should_continue_fast, post_cap, loop_eval, step_latency)`。
    """
    state.any_overlay_executed_in_task |= outcome.had_overlay
    if outcome.had_gui_action:
        state.any_gui_executed_in_task = True

    post_cap = await settle_and_capture_post_action(
        rt,
        step=state.step,
        step_results=outcome.step_results,
        had_gui_action=outcome.had_gui_action,
        is_pure_wait=outcome.is_pure_wait,
        ruler_annotated_seqs=state.ruler_annotated_seqs,
    )
    state.post_action_stale_note = post_cap.post_action_stale_note
    state.burst_action_results.extend(outcome.step_results)

    step_latency = build_step_latency_record(
        step=state.step,
        ttft_ms=outcome.ttft_ms,
        decode_ms=getattr(rt.llm, "last_decode_ms", None),
        step_results=outcome.step_results,
        settle_ms=post_cap.settle_ms_actual,
        capture_ms=post_cap.capture_ms_actual,
        total_step_ms=(time.perf_counter() - step_t0) * 1000.0,
        fast_usage=outcome.fast_usage,
    )
    rt._last_step_latency = step_latency
    if not state.proactive_watch and not state.early_partial:
        print(format_step_latency_log(step_latency, outcome.raw_action_text), flush=True)

    loop_eval = evaluate_fast_loop_step(
        step=state.step,
        max_steps=rt.cfg.agent.max_steps_per_task,
        burst_steps=state.burst_steps,
        fast_burst_max_steps=rt.cfg.agent.fast_burst_max_steps,
        step_results=outcome.step_results,
        had_gui_action=outcome.had_gui_action,
        is_pure_wait=outcome.is_pure_wait,
        had_live_motion=turn.had_live_motion,
        has_live_stream_frames=bool(rt._live_stream_frames),
        has_attach_frame=turn.attach_frame is not None,
        fast_emitted_done=outcome.fast_emitted_done,
        fast_escalated=outcome.fast_escalated,
        consecutive_waits=state.consecutive_waits,
        recent_signatures=state.recent_signatures,
        marker_pt=post_cap.marker_pt,
    )
    state.consecutive_waits = loop_eval.consecutive_waits
    state.burst_steps = loop_eval.burst_steps

    if not loop_eval.fast_stopped:
        state.pending_fast_frame = post_cap.post_frame
        state.prefetched_ui_snap = post_cap.post_ui_snap
        state.pending_fast_summary = loop_eval.pending_fast_summary
        state.from_reflect = False
        state.all_steps.append({
            "step": state.step,
            "fast_ttft_ms": round(outcome.ttft_ms, 1) if outcome.ttft_ms is not None else None,
            "latency_ms": dict(step_latency),
            "fast_usage": outcome.fast_usage,
            "actions": [r.to_dict() for r in outcome.step_results],
            "reflection": None,
        })
        return True, post_cap, loop_eval, step_latency

    return False, post_cap, loop_eval, step_latency
