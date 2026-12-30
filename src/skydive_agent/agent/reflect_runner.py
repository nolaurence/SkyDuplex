"""Post-Burst 低思考反思策略、慢速工具循环（`recall_history`/`run_bash`）与思考期录屏。

从 `runtime.py` 拆出，集中管理：
- `always` / `smart` / `turbo` 反思触发策略、HUD overlay 视觉不可见豁免及主动监听纯播报分流
- 主动屏幕监听播报后的 System 2 轻量状态清理（保留未完成外层/嵌套监控项）
- 慢思考期间后台视觉差分录屏，确保实时动态应用/游戏无视觉盲区
- 慢模型 `recall_history` 记忆回溯与 `run_bash` 受控 Shell 多轮 append-only 工具循环
- 反思完成且 `task_completed=true` 时，自动递送 `next_action_plan` 中附带的 `say "..."` 回复
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

from ..actions.bash_tool import parse_bash_directive, run_safe_bash
from ..actions.parser import parse_action_line
from ..actions.ui_tree import UIElementsSnapshot
from ..context.history_store import parse_recall_directive
from ..llm.client import extract_reasoning_tokens
from ..types import ActionResult, ReflectionDecision, ScreenFrame
from .fast_executor import FastLoopStepEvaluation, FastStepOutcome
from .frame_capture import PostActionCaptureOutcome
from .perception import build_reflect_loop_note
from .reflector import ReflectionReport
from .turn_context import GoalLoopState, log_eviction_if_needed


@dataclass
class ReflectionPolicyResult:
    """反思策略裁决结果：是否进入慢思考反思，以及是否执行主动监听轻量状态清理。"""

    needs_reflect: bool
    should_cleanup_proactive_state: bool
    fast_gave_up_noop: bool


@dataclass
class ReflectionPhaseOutcome:
    """完整执行一次低思考反思阶段（含工具循环与后台录屏）后的产出。"""

    report: ReflectionReport
    decision: ReflectionDecision
    post_think_frames: list[ScreenFrame]
    step_record: dict[str, Any]
    final_status: str | None
    active_plan: str


def decide_reflection_policy(
    *,
    reflect_mode: str,
    any_gui_executed_in_task: bool,
    any_overlay_executed_in_task: bool,
    had_gui_action: bool,
    had_overlay: bool,
    has_real_action: bool,
    proactive_watch: bool,
    fast_emitted_done: bool,
    fast_escalated: bool,
    had_error: bool,
    repeated_same_action: bool,
    hit_burst_cap: bool,
    empty_stop: bool,
) -> ReflectionPolicyResult:
    """裁决当前 fast burst 结束后是否需要调用慢思考反思模型。

    策略说明：
    - `always`：对每个真实用户任务都调用慢模型核验；
    - `smart` ：核验所有 GUI 操作、异常/循环/升级；纯非 GUI 问答或 overlay 跳过慢思考；
    - `turbo` ：fast 干净 `done` 且零错误/循环/升级时直接跳过慢反思（单任务省 1-4s）；
    - ScreenCaptureKit 不包含透明 HUD，纯 overlay 任务无法被视觉核验，豁免反思；
    - 主动屏幕监听纯播报（无 GUI/错误/升级）跳过完整反思，转交 System 2 轻量状态清理。
    """
    fast_gave_up_noop = (not has_real_action) and (not proactive_watch)
    rmode = (reflect_mode or "smart").lower()
    if rmode == "turbo":
        needs_reflect = (
            fast_escalated
            or fast_gave_up_noop
            or had_error
            or repeated_same_action
            or hit_burst_cap
            or empty_stop
            or (any_gui_executed_in_task and not fast_emitted_done)
        )
    else:
        needs_reflect = (
            rmode == "always"
            or any_gui_executed_in_task
            or fast_escalated
            or fast_gave_up_noop
            or had_error
            or repeated_same_action
            or hit_burst_cap
            or empty_stop
        )

    # ScreenCaptureKit 排除本机透明 HUD，反思模型无法从截图中验证覆盖层效果
    if (
        any_overlay_executed_in_task
        and not any_gui_executed_in_task
        and not had_error
        and not fast_escalated
        and (fast_emitted_done or (not had_gui_action and had_overlay))
    ):
        needs_reflect = False

    should_cleanup_proactive = (
        proactive_watch
        and has_real_action
        and not any_gui_executed_in_task
        and not had_error
        and not fast_escalated
    )
    if should_cleanup_proactive:
        needs_reflect = False

    return ReflectionPolicyResult(
        needs_reflect=needs_reflect,
        should_cleanup_proactive_state=should_cleanup_proactive,
        fast_gave_up_noop=fast_gave_up_noop,
    )


async def run_proactive_state_cleanup(
    rt: Any,
    *,
    step: int,
    step_results: list[ActionResult],
) -> None:
    """主动屏幕播报后的 System 2 状态清理：仅移除刚完成的提醒项，原样保留未完成外层/嵌套监控。"""
    spoken_lines = [
        str(r.command.args.get("text", "")).strip()
        for r in step_results
        if r.command.verb == "say" and str(r.command.args.get("text", "")).strip()
    ]
    if not (spoken_lines and rt._user_request_count > 0 and not rt._cancel_event.is_set()):
        return
    cleanup = await rt.reflector.cleanup_proactive_state(
        spoken_summary="\n".join(spoken_lines),
        current_watches=list(rt._active_watch_items),
        memory=rt.memory,
        step=step,
    )
    rt._active_watch_items = (
        list(cleanup.remaining_active_watches) if cleanup.should_keep_watching else []
    )
    await rt._emit(
        "reflection.state_cleanup",
        step=step,
        resolved_items=cleanup.resolved_items,
        remaining_active_watches=list(rt._active_watch_items),
        should_keep_watching=cleanup.should_keep_watching,
        elapsed_ms=round(cleanup.elapsed_ms, 1),
    )


async def run_reflect_tool_loop(
    rt: Any,
    *,
    goal: str,
    step: int,
    report: ReflectionReport,
) -> ReflectionReport:
    """执行慢模型的 `recall_history` 与 `run_bash` 多轮 append-only 工具调用循环。"""
    decision = report.decision
    tool_rounds = 0
    max_tool_rounds = max(1, int(rt.cfg.agent.slow_max_tool_rounds))
    while decision.should_continue and tool_rounds < max_tool_rounds:
        recall_req = parse_recall_directive(decision.next_action_plan)
        mcp_req = None
        if recall_req is None and getattr(rt, "tool_bridge", None) is not None:
            from ..sidecar.tool_bridge import parse_mcp_directive

            mcp_req = parse_mcp_directive(decision.next_action_plan)
        bash_cmd = (
            parse_bash_directive(decision.next_action_plan)
            if (recall_req is None and mcp_req is None and rt.cfg.agent.allow_slow_bash)
            else None
        )
        if recall_req is None and mcp_req is None and bash_cmd is None:
            break
        tool_rounds += 1
        if recall_req is not None:
            await rt._emit("history.recalling", step=step, request=decision.next_action_plan[:80])
            recalled = rt.history.recall_window(
                recall_req["start"],
                recall_req["end"],
                last_seconds=recall_req["last_seconds"],
                keyword=recall_req["keyword"],
                range_kind=recall_req.get("range_kind"),
                range_start=recall_req.get("range_start"),
                range_end=recall_req.get("range_end"),
            )
            rt.history.log_recall(recalled)
            sqlite_note = ""
            mem_store = getattr(rt, "memory_store", None)
            if mem_store is not None and hasattr(mem_store, "build_planner_memory_context"):
                try:
                    sqlite_note = mem_store.build_planner_memory_context(
                        recall_req.get("keyword") or goal,
                        limit=6,
                    )
                except Exception:
                    sqlite_note = ""
            await rt._emit(
                "history.recalled",
                step=step,
                range=recalled.range_desc or f"{recalled.start_ts_str}..{recalled.end_ts_str}",
                keyword=recalled.keyword,
                matched_lines=recalled.total_matched_lines,
                attached_frames=len(recalled.frames),
                sqlite_hits=bool(sqlite_note),
            )
            report = await rt.reflector.evaluate_with_recall(
                goal=goal,
                step=step,
                memory=rt.memory,
                recalled=recalled,
                history_path=str(rt.history.history_path),
                recall_index=tool_rounds,
                sqlite_memory_note=sqlite_note,
            )
        elif mcp_req is not None:
            t_mcp0 = time.perf_counter()
            action = mcp_req["action"]
            await rt._emit(
                "mcp.started",
                step=step,
                action=action,
                server=mcp_req.get("server"),
                tool=mcp_req.get("tool"),
            )
            try:
                if action == "list":
                    if mcp_req.get("server"):
                        tools = await rt.tool_bridge.list_mcp_tools(mcp_req["server"], timeout_s=10.0)
                        mcp_text = json.dumps({"server": mcp_req["server"], "tools": tools}, ensure_ascii=False)[:4000]
                    else:
                        tools = await rt.tool_bridge.list_all_mcp_tools(timeout_s=10.0)
                        mcp_text = json.dumps({"tools": tools}, ensure_ascii=False)[:4000]
                    mcp_ok = True
                else:
                    res = await rt.tool_bridge.call_mcp_tool(
                        mcp_req["server"],
                        mcp_req["tool"],
                        mcp_req.get("arguments") or {},
                        timeout_s=30.0,
                    )
                    mcp_text = json.dumps(res, ensure_ascii=False)[:4000]
                    mcp_ok = True
            except Exception as exc:
                mcp_text = f"MCP call failed: {exc}"
                mcp_ok = False
            mcp_elapsed = (time.perf_counter() - t_mcp0) * 1000.0
            await rt._emit(
                "mcp.result",
                step=step,
                action=action,
                server=mcp_req.get("server"),
                tool=mcp_req.get("tool"),
                ok=mcp_ok,
                elapsed_ms=round(mcp_elapsed, 1),
            )
            report = await rt.reflector.evaluate_with_mcp(
                goal=goal,
                step=step,
                memory=rt.memory,
                mcp_summary=mcp_text,
                tool_index=tool_rounds,
            )
        else:
            assert bash_cmd is not None
            await rt._emit("bash.started", step=step, command=bash_cmd)
            bash_res = await run_safe_bash(
                bash_cmd,
                cwd=rt.history.session_dir,
                timeout_s=rt.cfg.agent.slow_bash_timeout_s,
            )
            rt.history.log_bash(
                bash_res.command,
                exit_code=bash_res.exit_code,
                elapsed_ms=bash_res.elapsed_ms,
                stdout=bash_res.stdout,
                stderr=bash_res.stderr,
                blocked=bash_res.blocked,
            )
            await rt._emit(
                "bash.result",
                step=step,
                command=bash_res.command,
                exit_code=bash_res.exit_code,
                blocked=bash_res.blocked,
                timed_out=bash_res.timed_out,
                elapsed_ms=round(bash_res.elapsed_ms, 1),
            )
            report = await rt.reflector.evaluate_with_bash(
                goal=goal,
                step=step,
                memory=rt.memory,
                bash_result=bash_res,
                tool_index=tool_rounds,
            )
        log_eviction_if_needed(rt.history, rt.memory, report.evicted_before_call)
        decision = report.decision
        rt._last_reflection = decision
        ref_r_tok = extract_reasoning_tokens(report.usage)
        ref_r_disp = ref_r_tok if ref_r_tok is not None else (0 if report.usage else "-")
        print(
            f"[REFLECT] step={step} round={tool_rounds} elapsed={report.elapsed_ms:.0f}ms "
            f"reasoning_tokens={ref_r_disp} completed={decision.task_completed} "
            f"continue={decision.should_continue} plan={decision.next_action_plan[:80]!r}",
            flush=True,
        )
        rt.history.log_reflection(
            step,
            decision,
            elapsed_ms=report.elapsed_ms,
            reasoning_preview=report.reasoning_content,
            reasoning_tokens=ref_r_tok,
            usage=report.usage,
        )
    return report


async def record_frames_during_think(
    rt: Any,
    *,
    think_stop: asyncio.Event,
    captured_frames: list[ScreenFrame],
) -> None:
    """在慢思考模型推理期间后台采集视觉明显变化的帧，消除实时动态画面的视觉盲区。"""
    interval_s = max(0.18, rt.cfg.agent.think_frame_interval_ms / 1000.0)
    last_raw_bytes: bytes | None = rt._latest_frame.jpeg_bytes if rt._latest_frame is not None else None
    while not think_stop.is_set() and not rt._cancel_event.is_set():
        if not rt._live_stream_frames:
            rt._live_stream_event.clear()
            try:
                await asyncio.wait_for(rt._live_stream_event.wait(), timeout=interval_s)
            except TimeoutError:
                pass
        if think_stop.is_set() or rt._cancel_event.is_set():
            break
        candidates: list[ScreenFrame] = []
        if rt._live_stream_frames:
            candidates.extend(rt._live_stream_frames)
            rt._live_stream_frames.clear()
        elif rt._frame_provider is not None:
            try:
                cand = await asyncio.to_thread(rt._frame_provider, rt._frame_seq + 1)
                if cand is not None:
                    candidates.append(cand)
            except Exception:
                pass
        for cand in candidates:
            if cand.jpeg_bytes == last_raw_bytes:
                continue
            ratio = await asyncio.to_thread(rt._visual_diff_ratio, last_raw_bytes, cand.jpeg_bytes)
            if ratio < 0.015:
                continue
            last_raw_bytes = cand.jpeg_bytes
            prev_seq = rt._frame_seq
            saved = rt._ingest_live_frame(cand, label="during_think")
            if saved.seq != prev_seq:
                captured_frames.append(saved)


async def collect_post_think_frames(
    rt: Any,
    *,
    think_captured_frames: list[ScreenFrame],
    decision: ReflectionDecision,
) -> list[ScreenFrame]:
    """慢思考结束后捞取尾端实时帧或补抓一帧（当画面明显变化且任务继续时）。"""
    if rt._live_stream_frames:
        for saved_end in rt._drain_live_frames(label="during_think"):
            if not think_captured_frames or saved_end.seq != think_captured_frames[-1].seq:
                think_captured_frames.append(saved_end)
    elif rt._frame_provider is not None and not decision.task_completed and decision.should_continue:
        try:
            end_cand = await asyncio.to_thread(rt._frame_provider, rt._frame_seq + 1)
        except Exception:
            end_cand = None
        if end_cand is not None:
            prev_b = think_captured_frames[-1] if think_captured_frames else rt._latest_frame
            ratio = await asyncio.to_thread(
                rt._visual_diff_ratio,
                prev_b.jpeg_bytes if prev_b is not None else None,
                end_cand.jpeg_bytes,
            )
            if ratio >= 0.015:
                prev_seq = rt._frame_seq
                saved_end = rt._ingest_live_frame(end_cand, label="during_think")
                if saved_end.seq != prev_seq:
                    think_captured_frames.append(saved_end)
    return think_captured_frames


async def deliver_completed_plan_say(
    rt: Any,
    *,
    step: int,
    decision: ReflectionDecision,
    fallback_frame: ScreenFrame | None,
) -> bool:
    """若慢模型返回 `task_completed=true` 且 `next_action_plan` 首行为 `say "..."`，直接播报给用户。"""
    plan_txt = (decision.next_action_plan or "").strip()
    if not plan_txt:
        return False
    say_cmd = parse_action_line(plan_txt.splitlines()[0])
    if say_cmd is None or say_cmd.verb != "say" or not say_cmd.args.get("text"):
        return False
    say_text = str(say_cmd.args["text"])
    await rt._emit("assistant.reply", step=step, text=say_text)
    await rt._emit("action.emit", step=step, raw=say_cmd.raw, verb=say_cmd.verb, args=say_cmd.args)
    say_res = await rt.executor.execute(say_cmd, fallback_frame)
    await rt._emit("action.result", step=step, **say_res.to_dict())
    rt.history.log_actions(step, say_cmd.raw, [say_res])
    return True


async def run_reflection_phase(
    rt: Any,
    state: GoalLoopState,
    *,
    outcome: FastStepOutcome,
    post_frame: ScreenFrame | None,
    post_ui_snap: UIElementsSnapshot | None,
    cycle_len: int,
    fast_gave_up_noop: bool,
) -> ReflectionPhaseOutcome:
    """完整编排 post-burst 低思考反思阶段：后台录屏、评估、工具循环、事件广播与终态收尾。"""
    goal = state.goal
    step = state.step
    loop_note = build_reflect_loop_note(
        cycle_len=cycle_len,
        recent_signatures=state.recent_signatures,
        consecutive_waits=state.consecutive_waits,
        fast_gave_up_noop=fast_gave_up_noop,
    )

    if post_frame is None and rt._live_stream_frames:
        drained_pre_reflect = rt._drain_live_frames(label=f"pre_reflect_{step}")
        if drained_pre_reflect:
            post_frame = drained_pre_reflect[-1]

    think_captured_frames: list[ScreenFrame] = []
    think_stop = asyncio.Event()
    think_recorder = asyncio.create_task(
        record_frames_during_think(rt, think_stop=think_stop, captured_frames=think_captured_frames)
    )
    try:
        await rt._emit("reflection.started", step=step)
        reflect_ui_note, reflect_ui_refs = await rt._capture_ui_tree_note_and_refs(
            post_frame, prefetched=post_ui_snap
        )
        if post_frame is not None:
            rt._active_ui_refs = reflect_ui_refs
        mcp_tools_note = (
            rt.tool_bridge.format_mcp_tools_summary()
            if getattr(rt, "tool_bridge", None) is not None
            else ""
        )
        report = await rt.reflector.evaluate(
            goal=goal,
            step=step,
            action_results=state.burst_action_results,
            memory=rt.memory,
            post_action_frame=post_frame,
            history_path=str(rt.history.history_path),
            loop_note=loop_note,
            frame_warning=state.post_action_stale_note,
            history_bounds=rt.history.time_bounds(),
            session_index=rt.history.session_index(),
            coord_space=rt.cfg.agent.coord_space,
            ui_elements_note=reflect_ui_note,
            mcp_tools_note=mcp_tools_note,
        )
        log_eviction_if_needed(rt.history, rt.memory, report.evicted_before_call)

        decision = report.decision
        rt._last_reflection = decision
        ref_r_tok = extract_reasoning_tokens(report.usage)
        ref_r_disp = ref_r_tok if ref_r_tok is not None else (0 if report.usage else "-")
        print(
            f"[REFLECT] step={step} elapsed={report.elapsed_ms:.0f}ms "
            f"reasoning_tokens={ref_r_disp} completed={decision.task_completed} "
            f"continue={decision.should_continue} plan={decision.next_action_plan[:80]!r}",
            flush=True,
        )
        rt.history.log_reflection(
            step,
            decision,
            elapsed_ms=report.elapsed_ms,
            reasoning_preview=report.reasoning_content,
            reasoning_tokens=ref_r_tok,
            usage=report.usage,
        )

        report = await rt._run_reflect_tool_loop(goal=goal, step=step, report=report)
        decision = report.decision
    finally:
        think_stop.set()
        think_recorder.cancel()
        await asyncio.gather(think_recorder, return_exceptions=True)

    post_think_frames = await collect_post_think_frames(
        rt,
        think_captured_frames=think_captured_frames,
        decision=decision,
    )

    ctx_stats = rt.memory.stats()
    final_ref_r_tok = extract_reasoning_tokens(report.usage)
    await rt._emit(
        "reflection.json",
        step=step,
        decision=decision.model_dump(),
        elapsed_ms=round(report.elapsed_ms, 1),
        usage=report.usage,
        reasoning_tokens=final_ref_r_tok,
        has_reasoning=bool(report.reasoning_content),
    )
    await rt._emit("context.stats", **ctx_stats)

    step_record = {
        "step": step,
        "fast_ttft_ms": round(outcome.ttft_ms, 1) if outcome.ttft_ms is not None else None,
        "fast_usage": outcome.fast_usage,
        "actions": [r.to_dict() for r in outcome.step_results],
        "reflection": decision.model_dump(),
        "reflection_elapsed_ms": round(report.elapsed_ms, 1),
        "reflection_usage": report.usage,
    }

    final_status: str | None = None
    active_plan = ""
    if decision.task_completed:
        await deliver_completed_plan_say(
            rt,
            step=step,
            decision=decision,
            fallback_frame=post_frame or state.initial_frame,
        )
        final_status = "completed"
    elif not decision.should_continue:
        final_status = "paused"
    else:
        active_plan = decision.next_action_plan

    state.burst_action_results = []
    state.burst_steps = 0
    state.recent_signatures.clear()
    state.consecutive_waits = 0
    state.from_reflect = True
    state.post_think_frames = post_think_frames

    return ReflectionPhaseOutcome(
        report=report,
        decision=decision,
        post_think_frames=post_think_frames,
        step_record=step_record,
        final_status=final_status,
        active_plan=active_plan,
    )


async def finish_burst_with_reflection(
    rt: Any,
    state: GoalLoopState,
    *,
    outcome: FastStepOutcome,
    post_cap: PostActionCaptureOutcome,
    loop_eval: FastLoopStepEvaluation,
    step_latency: dict[str, Any],
) -> bool:
    """裁决反思策略并完成本轮 burst 收尾（返回 `True` 表示目标循环应立即终止）。"""
    had_error = any(not r.ok for r in state.burst_action_results)
    hit_burst_cap = (
        state.burst_steps >= max(1, rt.cfg.agent.fast_burst_max_steps)
    ) and not outcome.fast_emitted_done
    policy = decide_reflection_policy(
        reflect_mode=rt.cfg.agent.reflect_mode,
        any_gui_executed_in_task=state.any_gui_executed_in_task,
        any_overlay_executed_in_task=state.any_overlay_executed_in_task,
        had_gui_action=outcome.had_gui_action,
        had_overlay=outcome.had_overlay,
        has_real_action=outcome.has_real_action,
        proactive_watch=state.proactive_watch,
        fast_emitted_done=outcome.fast_emitted_done,
        fast_escalated=outcome.fast_escalated,
        had_error=had_error,
        repeated_same_action=loop_eval.repeated_same_action,
        hit_burst_cap=hit_burst_cap,
        empty_stop=not outcome.step_results,
    )
    if policy.should_cleanup_proactive_state:
        await run_proactive_state_cleanup(rt, step=state.step, step_results=outcome.step_results)

    if not policy.needs_reflect:
        state.all_steps.append({
            "step": state.step,
            "fast_ttft_ms": round(outcome.ttft_ms, 1) if outcome.ttft_ms is not None else None,
            "latency_ms": dict(step_latency),
            "fast_usage": outcome.fast_usage,
            "actions": [r.to_dict() for r in outcome.step_results],
            "reflection": None,
        })
        state.final_status = "completed"
        return True

    ref_outcome = await run_reflection_phase(
        rt,
        state,
        outcome=outcome,
        post_frame=post_cap.post_frame,
        post_ui_snap=post_cap.post_ui_snap,
        cycle_len=loop_eval.cycle_len,
        fast_gave_up_noop=policy.fast_gave_up_noop,
    )
    state.all_steps.append(ref_outcome.step_record)
    if ref_outcome.final_status is not None:
        state.final_status = ref_outcome.final_status
        return True
    state.active_plan = ref_outcome.active_plan
    return False
