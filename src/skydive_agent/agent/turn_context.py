"""多模态轮次上下文组装、KV-cache 记忆维护与后台预热管理。

从 `runtime.py` 拆出，集中管理：
- 单次任务循环状态对象 `GoalLoopState` 与单步上下文 `PreparedFastTurn`
- 启动时持久化桌面记忆摘要恢复（Computer Memory）与服务端上下文窗口长度自动探测
- 单步 fast-action 的多帧附件打包（含运动轨迹帧采样、思考后增量帧汇总、坐标尺标注与 UI Tree 注入）
- 记忆追加（ephemeral probe 与正式写入）、淘汰日志记录与公网 WAN 图像预算裁剪
- 空闲水位 rollover 压缩与后台 KV-cache prefix 预热调度
- 用户手动中断声明写入记忆，避免模型复读或自动重启被取消的任务
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

from ..actions.ui_tree import UIElementsSnapshot
from ..types import ActionCommand, ActionResult, ScreenFrame
from .perception import build_fast_action_user_text

_LOCAL_LLM_PREFIXES = ("http://127.0.0.1", "http://localhost", "http://[::1]")


@dataclass
class GoalLoopState:
    """单次目标任务主循环的可变执行状态上下文。"""

    goal: str
    source: str
    proactive_watch: bool = False
    early_partial: bool = False
    change_ratio: float = 0.0
    instant_clear: ActionCommand | None = None
    initial_frame: ScreenFrame | None = None
    prefetched_ui_snap: UIElementsSnapshot | None = None
    step: int = 0
    burst_steps: int = 0
    all_steps: list[dict[str, Any]] = field(default_factory=list)
    burst_action_results: list[ActionResult] = field(default_factory=list)
    any_gui_executed_in_task: bool = False
    any_overlay_executed_in_task: bool = False
    active_plan: str = ""
    recalled_history: str = ""
    pending_fast_frame: ScreenFrame | None = None
    pending_fast_summary: str = ""
    post_action_stale_note: str = ""
    recent_signatures: list[str] = field(default_factory=list)
    consecutive_waits: int = 0
    from_reflect: bool = False
    post_think_frames: list[ScreenFrame] = field(default_factory=list)
    ruler_annotated_seqs: set[int] = field(default_factory=set)
    final_status: str = "max_steps"
    acted_any: bool = True


@dataclass
class PreparedFastTurn:
    """完成多帧打包、UI 控件树注入与提示词拼装后的单步 fast-action 输入上下文。"""

    prompt_mode: str
    fast_user_text: str
    attach_frame: ScreenFrame | None
    attach_extra_frames: list[ScreenFrame]
    had_live_motion: bool
    pin_turn: bool
    ephemeral_probe: bool
    screenshot_omitted: bool = False


def is_public_wan_without_dedup(llm: Any) -> bool:
    """判断当前 LLM 是否走公网 WAN API 且未启用本地图像去重代理。"""
    llm_url = getattr(getattr(llm, "cfg", None), "base_url", "") or ""
    if not llm_url or llm_url.startswith(_LOCAL_LLM_PREFIXES):
        return False
    return not getattr(llm, "_dedup_enabled", False)


def restore_startup_memory_digest(
    history: Any,
    memory: Any,
    *,
    enabled: bool,
    memory_store: Any | None = None,
) -> bool:
    """在启动阶段将历史持久化桌面记忆摘要（含 SQLite 用户画像与近期收据）注入共享上下文。"""
    if not enabled:
        return False
    parts: list[str] = []
    if hasattr(history, "build_startup_digest"):
        digest = history.build_startup_digest()
        if digest:
            parts.append(digest)
    if memory_store is not None and hasattr(memory_store, "build_planner_memory_context"):
        try:
            sq = memory_store.build_planner_memory_context("", limit=4, max_chars=800)
            if sq:
                parts.append(f"[PERSISTENT SQLITE USER MEMORY]\n{sq}")
        except Exception:
            pass
    if not parts:
        return False
    memory.append_user("\n\n".join(parts), frame=None, tag="prior_memory_digest")
    memory.append_assistant(
        "Understood — prior persistent computer memory loaded.",
        tag="prior_memory_ack",
    )
    return True


def record_user_cancellation(memory: Any, reason: str) -> bool:
    """当用户显式取消任务时写入一轮成对提示，防止模型后续擅自恢复旧任务。"""
    if not (reason in ("user_esc", "user_stop") or reason.startswith("nack:")):
        return False
    memory.append_user(
        f"[USER STOPPED TASK ({reason})] The user explicitly cancelled the previous task. Do NOT resume, retry, or repeat it.",
        frame=None,
        tag="user_cancelled_notice",
    )
    memory.append_assistant(
        "Understood — stopped and will not resume the cancelled task.",
        tag="user_cancelled_ack",
    )
    return True


def log_eviction_if_needed(history: Any, memory: Any, evicted: bool) -> None:
    """若本次记忆写入触发了上下文淘汰，则将统计信息写入历史归档。"""
    if not evicted:
        return
    st = memory.stats()
    history.log_eviction(st["evicted_turns"], st["kept_turns"], st["estimated_tokens"])


def prune_wan_images_if_needed(
    llm: Any,
    memory: Any,
    *,
    max_attached: int,
    keep_recent: int,
) -> bool:
    """对无本地图像去重代理的公网 WAN 模型裁剪历史内联截图，保持多步 TTFT 平稳。"""
    if not is_public_wan_without_dedup(llm):
        return False
    if memory.stats()["attached_images"] <= max_attached:
        return False
    memory.prune_old_images(keep_recent_frames=keep_recent)
    return True


async def ensure_server_max_model_len(rt: Any) -> int | None:
    """首次调用模型前探测服务端 `max_model_len` 并同步裁剪本地有效窗口上限。"""
    if rt._server_len_checked:
        return None
    rt._server_len_checked = True
    if not hasattr(rt.llm, "detect_max_model_len"):
        return None
    srv_len = await rt.llm.detect_max_model_len()
    eff = rt.memory.set_server_max_model_len(srv_len)
    if srv_len is not None:
        print(
            f"[CONTEXT] Configured={rt.cfg.context.max_tokens}, "
            f"server_max_model_len={srv_len} -> effective_window={eff}",
            flush=True,
        )
    return eff


async def prepare_fast_turn(rt: Any, state: GoalLoopState) -> PreparedFastTurn:
    """组装当前 fast-action 轮次的提示文本、多帧附件、坐标尺标注及 `@eN` 控件树上下文。"""
    step = state.step
    attach_frame: ScreenFrame | None = None
    attach_extra_frames: list[ScreenFrame] = []
    had_live_motion = False
    pin_turn = False
    motion_note = ""
    think_update_note = ""
    stream_notes = ""

    if step == 1 and state.instant_clear:
        prompt_mode = "instant_clear"
    elif step == 1 and state.early_partial:
        attach_frame = state.initial_frame
        prompt_mode = "early_partial"
    elif step == 1 and state.proactive_watch:
        attach_frame = state.initial_frame
        prompt_mode = "proactive_watch"
    elif step == 1 and not rt._initial_frame_recorded:
        attach_frame = state.initial_frame
        pin_turn = True
        rt._initial_frame_recorded = True
        prompt_mode = "initial_turn"
    elif step == 1:
        attach_frame = state.initial_frame
        prompt_mode = "new_request"
    elif not state.from_reflect:
        live_frames = rt._drain_live_frames(
            label=f"live_step_{step}",
            min_ts=state.pending_fast_frame.ts if state.pending_fast_frame is not None else None,
        )
        if state.pending_fast_frame is not None:
            live_frames = [fr for fr in live_frames if fr.seq != state.pending_fast_frame.seq]
            live_frames.append(state.pending_fast_frame)
            live_frames.sort(key=lambda fr: (fr.ts, fr.seq))
        state.pending_fast_frame = None
        if len(live_frames) >= 2:
            had_live_motion = True
            attach_frame, attach_extra_frames = rt._sample_motion_frames(live_frames, max_frames=5)
            shown_frames = ([attach_frame] if attach_frame else []) + attach_extra_frames
            seq_desc = " -> ".join(f"seq={f.seq}@{f.ts_str}" for f in shown_frames)
            motion_note = (
                f"Motion sequence attached ({len(shown_frames)} chronological frames: {seq_desc}; "
                "the last attached image is the current live screen).\n"
            )
        elif len(live_frames) == 1:
            attach_frame = live_frames[0]
        if rt._live_stream_notes:
            stream_notes = "Live stream updates:\n- " + "\n- ".join(rt._live_stream_notes) + "\n"
            rt._live_stream_notes.clear()
        rt._live_speech_event.clear()
        prompt_mode = "fast_closed_loop"
    else:
        state.from_reflect = False
        for fresh in rt._drain_live_frames(label=f"after_think_{step}"):
            if not state.post_think_frames or fresh.seq != state.post_think_frames[-1].seq:
                state.post_think_frames.append(fresh)
        if state.post_think_frames:
            had_live_motion = len(state.post_think_frames) >= 2
            attach_frame, attach_extra_frames = rt._sample_motion_frames(state.post_think_frames, max_frames=5)
            seq_span = (
                f"seq={state.post_think_frames[0].seq}..{state.post_think_frames[-1].seq}"
                if len(state.post_think_frames) > 1
                else f"seq={state.post_think_frames[-1].seq}"
            )
            think_update_note = (
                f"Live screen updated while planning ({len(state.post_think_frames)} frame(s) archived: {seq_span}). "
                "Verify the latest live screenshot below before acting (re-ground coordinates or adapt if the scene moved).\n"
            )
            state.post_think_frames = []
        if rt._live_stream_notes:
            stream_notes = "Live stream updates during planning:\n- " + "\n- ".join(rt._live_stream_notes) + "\n"
            rt._live_stream_notes.clear()
        rt._live_speech_event.clear()
        prompt_mode = "post_reflect"

    res_frame = attach_extra_frames[-1] if attach_extra_frames else attach_frame
    fast_user_text = build_fast_action_user_text(
        mode=prompt_mode,
        goal=state.goal,
        source=state.source,
        step=step,
        max_steps=rt.cfg.agent.max_steps_per_task,
        burst_steps=state.burst_steps,
        fast_burst_max_steps=rt.cfg.agent.fast_burst_max_steps,
        coord_space=rt.cfg.agent.coord_space,
        res_frame=res_frame,
        history_path=str(rt.history.history_path),
        change_ratio=state.change_ratio,
        active_watch_items=rt._active_watch_items,
        pending_fast_summary=state.pending_fast_summary,
        motion_note=motion_note,
        think_update_note=think_update_note,
        post_action_stale_note=state.post_action_stale_note,
        stream_notes=stream_notes,
        active_plan=state.active_plan,
        recalled_history=state.recalled_history,
    )
    if prompt_mode == "fast_closed_loop":
        state.pending_fast_summary = ""
    elif prompt_mode == "post_reflect":
        state.recalled_history = ""

    latest_attached = attach_extra_frames[-1] if attach_extra_frames else attach_frame
    screenshot_mode = (getattr(rt.cfg.agent, "screenshot_mode", "always") or "always").strip().lower()
    ui_note = ""
    ui_refs = {}
    ui_dense = False
    if not (step == 1 and (state.proactive_watch or state.early_partial or state.instant_clear)):
        ui_note, ui_refs, ui_dense = await rt._capture_ui_tree_observation(
            latest_attached,
            query=state.goal,
            prefetched=state.prefetched_ui_snap,
        )
    state.prefetched_ui_snap = None
    rt._active_ui_refs = ui_refs

    screenshot_omitted = False
    if screenshot_mode == "off":
        screenshot_omitted = attach_frame is not None or bool(attach_extra_frames)
        attach_frame = None
        attach_extra_frames = []
        latest_attached = None
    elif screenshot_mode == "auto" and ui_dense and not had_live_motion and step > 1:
        # Skip redundant screenshot upload when dense AX/UIA elements are available on follow-up steps
        screenshot_omitted = attach_frame is not None or bool(attach_extra_frames)
        attach_frame = None
        attach_extra_frames = []
        latest_attached = None
        fast_user_text = (
            f"{fast_user_text}\n"
            "[screenshot=auto: omitted screenshot because AX/UIA elements are dense; "
            "use exact @(X,Y) coordinates below]"
        )

    if latest_attached is not None:
        rt._last_visual_seq_seen = latest_attached.seq
        if (
            rt.cfg.agent.annotate_coord_ruler
            and (rt.cfg.agent.coord_space or "pixel").strip().lower() != "pixel"
            and latest_attached.seq not in state.ruler_annotated_seqs
        ):
            ruled = rt._annotate_coord_ruler(
                latest_attached,
                coord_space=rt.cfg.agent.coord_space,
                jpeg_quality=rt.cfg.agent.jpeg_quality,
            )
            if ruled is not None:
                state.ruler_annotated_seqs.add(ruled.seq)
                if attach_extra_frames:
                    attach_extra_frames[-1] = ruled
                else:
                    attach_frame = ruled
                latest_attached = ruled
    if ui_note:
        fast_user_text = f"{fast_user_text}\n{ui_note.rstrip()}"

    state.post_action_stale_note = ""
    ephemeral_probe = step == 1 and (state.proactive_watch or state.early_partial)
    return PreparedFastTurn(
        prompt_mode=prompt_mode,
        fast_user_text=fast_user_text,
        attach_frame=attach_frame,
        attach_extra_frames=attach_extra_frames,
        had_live_motion=had_live_motion,
        pin_turn=pin_turn,
        ephemeral_probe=ephemeral_probe,
        screenshot_omitted=screenshot_omitted,
    )


def append_fast_turn_messages(
    rt: Any,
    *,
    turn: PreparedFastTurn,
    step: int,
) -> tuple[list[dict[str, Any]], Callable[[], None]]:
    """根据是否为试探轮（ephemeral probe）构造发送给快模型的消息列表，并返回延迟提交回调。"""
    extra = turn.attach_extra_frames or None

    def _commit_ephemeral_user() -> None:
        evicted = rt.memory.append_user(
            turn.fast_user_text,
            frame=turn.attach_frame,
            extra_frames=extra,
            tag=f"fast_prompt_step_{step}",
        )
        log_eviction_if_needed(rt.history, rt.memory, evicted)

    if turn.ephemeral_probe:
        action_messages = rt.memory.messages_with_ephemeral_user(
            turn.fast_user_text,
            frame=turn.attach_frame,
            extra_frames=extra,
        )
        return action_messages, _commit_ephemeral_user

    evicted_fast = rt.memory.append_user(
        turn.fast_user_text,
        frame=turn.attach_frame,
        extra_frames=extra,
        tag="initial_fast_action" if turn.pin_turn else f"fast_prompt_step_{step}",
        pinned=turn.pin_turn,
    )
    log_eviction_if_needed(rt.history, rt.memory, evicted_fast)
    # 公网 WAN API 且无本地图像去重代理时，任务进行中最多保留最新 2 张内联截图以稳住 TTFT
    prune_wan_images_if_needed(rt.llm, rt.memory, max_attached=2, keep_recent=2)
    return rt.memory.messages(), _commit_ephemeral_user


def schedule_background_prefill(rt: Any) -> None:
    """在模型停止输出且窗口完成 rollover 后，于后台异步预热压缩后的 KV-cache 前缀。"""
    if not rt.cfg.context.prefill_on_rollover or not rt.memory.needs_prefill:
        return
    if not hasattr(rt.llm, "prefill_cache"):
        return
    if rt._prefill_task is not None and not rt._prefill_task.done():
        return

    async def _run_prefill() -> None:
        try:
            msgs = rt.memory.messages()
            elapsed_ms = await rt.llm.prefill_cache(msgs)
            rt.memory.mark_prefilled(elapsed_ms)
            st = rt.memory.stats()
            print(
                f"[PREFILL] Warmed rolled-over prefix ({st['estimated_tokens']} est tokens, "
                f"epoch={st['prefix_epoch']}) in {elapsed_ms:.1f}ms",
                flush=True,
            )
            await rt._emit("context.prefilled", elapsed_ms=round(elapsed_ms, 1), **st)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[PREFILL WARN] {exc}", flush=True)

    rt._prefill_task = asyncio.create_task(_run_prefill())


def finalize_post_task_memory(
    rt: Any,
    *,
    final_status: str,
    early_partial: bool,
    proactive_watch: bool,
) -> None:
    """任务结束后的记忆维护：WAN 图像裁剪、空闲水位 rollover 压缩及后台 KV-cache 预热。"""
    if final_status == "stopped":
        return
    if not early_partial and not proactive_watch:
        prune_wan_images_if_needed(rt.llm, rt.memory, max_attached=6, keep_recent=3)
    if rt.memory.should_idle_rollover():
        evicted = rt.memory.rollover_for_prefill()
        log_eviction_if_needed(rt.history, rt.memory, evicted)
    rt._schedule_background_prefill()
