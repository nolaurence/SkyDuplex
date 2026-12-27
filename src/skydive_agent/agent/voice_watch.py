"""流式语音 VAD/ASR 摄入、Partial Speech 快路径与主动屏幕监听收尾编排。

从 `runtime.py` 拆出，集中管理：
- PCM 音频流分片 VAD 检测、`speech_end` 触发 ASR 转写并提交文本任务（合并 `feed_audio_pcm` 与 `flush_audio` 重复逻辑）
- `submit_partial_speech` 零 LLM 瞬时指令匹配（清屏 / 打开应用或网址）与防重复执行记录
- `early_partial` 推测快路径的安全动作校验、延迟提交及动作后新鲜抓帧
- `proactive_watch` 首轮 `noop` 零上下文污染退出，以及有真实动作时的任务升级与事件广播
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Iterable

from ..actions.parser import match_instant_partial_prep
from .fast_executor import EARLY_PARTIAL_SAFE_VERBS, OVERLAY_VERBS, FastStepOutcome
from .turn_context import log_eviction_if_needed


async def _handle_vad_events(
    rt: Any,
    events: Iterable[Any],
    *,
    sample_rate: int,
    emit_speech_start: bool,
) -> list[dict[str, Any]]:
    """统一处理 VAD 产生的语音开始/结束事件，调用 ASR 并异步提交任务。"""
    triggered: list[dict[str, Any]] = []
    for ev in events:
        if emit_speech_start and ev.kind == "speech_start":
            await rt._emit("vad.speech_start", duration_ms=round(ev.duration_ms, 1), prob=ev.speech_prob)
        elif ev.kind == "speech_end":
            await rt._emit("vad.speech_end", duration_ms=round(ev.duration_ms, 1))
            try:
                asr_ev = await rt.asr.transcribe(ev.pcm, sample_rate)
            except Exception as exc:
                await rt._emit("error", stage="asr", message=f"ASR failed ({rt.cfg.asr.endpoint}): {exc}")
                continue
            await rt._emit("asr.final", text=asr_ev.text, elapsed_ms=round(asr_ev.elapsed_ms, 1))
            if asr_ev.text.strip():
                info = await rt.submit_text(asr_ev.text, source="voice", wait=False)
                triggered.append({"text": asr_ev.text, **info})
    return triggered


async def feed_audio_pcm_stream(
    rt: Any,
    pcm16: bytes,
    sample_rate: int | None = None,
) -> list[dict[str, Any]]:
    """向流式 VAD 喂入 PCM16 音频块，自动触发 ASR 与任务提交。"""
    rate = sample_rate or rt.cfg.vad.sample_rate
    return await _handle_vad_events(rt, rt.vad.feed(pcm16), sample_rate=rate, emit_speech_start=True)


async def flush_audio_stream(
    rt: Any,
    sample_rate: int | None = None,
) -> list[dict[str, Any]]:
    """刷新 VAD 尾部残留音频，完成最后一句语音转写与任务提交。"""
    rate = sample_rate or rt.cfg.vad.sample_rate
    return await _handle_vad_events(rt, rt.vad.flush(), sample_rate=rate, emit_speech_start=False)


async def try_instant_partial_action(
    rt: Any,
    text: str,
    *,
    allow_instant_match: bool = True,
) -> dict[str, Any] | None:
    """尝试对流式 partial speech 命中零 LLM 瞬时动作（清屏/打开应用/打开网址）。

    若命中并已执行或去重跳过，返回最终响应字典；未命中则返回 `None` 交由 LLM 推测路径处理。
    """
    instant_cmd = (
        match_instant_partial_prep(text, target=rt._resolved_target())
        if allow_instant_match
        else None
    )
    if instant_cmd is None:
        return None

    sig = instant_cmd.raw.lower()
    if sig in rt._early_instant_history:
        reason = "already_cleared" if instant_cmd.verb == "clear" else "already_opened"
        return {"status": "early_noop", "partial": text, "reason": reason}

    rt._early_instant_history.add(sig)
    rt._pending_partial_text = None
    if rt._active_task is not None and not rt._active_task.done() and rt._state == "early_acting":
        await rt.stop_current(reason="superseded_by_instant_partial")

    rt.history.log_user_input(text, source="voice_partial")
    await rt._emit("action.emit", step=1, raw=instant_cmd.raw, verb=instant_cmd.verb, args=instant_cmd.args)
    res = await rt.executor.execute(instant_cmd, rt._latest_frame)
    await rt._emit("action.result", step=1, **res.to_dict())
    rt.history.log_actions(1, instant_cmd.raw, [res])
    evicted = rt.memory.append_user(
        f"[MODE: FAST_ACTION]\nTrigger: partial_speech (instant action)\n"
        f"Partial user speech: {text}",
        frame=None,
        tag="fast_partial_instant",
    )
    log_eviction_if_needed(rt.history, rt.memory, evicted)
    rt.memory.append_assistant(instant_cmd.raw, tag="fast_partial_instant_reply")
    rt.last_action_finished_at = time.monotonic()
    print(f"[EARLY INSTANT] {res.elapsed_ms:.1f}ms -> {instant_cmd.raw}", flush=True)
    return {"status": "early_acted", "partial": text, "instant": True, "actions": [res.to_dict()]}


async def finalize_early_partial_step(
    rt: Any,
    *,
    step: int,
    outcome: FastStepOutcome,
    commit_ephemeral_user: Callable[[], None],
) -> tuple[str, bool, dict[str, Any]]:
    """收尾 `early_partial` 推测快路径：最多执行 1 步安全预备动作并按需抓取动作后新帧。

    返回 `(final_status, acted_any, step_record)`。
    """
    executed_safe = [
        r for r in outcome.step_results
        if r.command.verb.lower() in EARLY_PARTIAL_SAFE_VERBS
        and r.command.verb.lower() != "noop"
        and not r.error
    ]
    acted_any = False
    if executed_safe:
        commit_ephemeral_user()
        rt.memory.append_assistant(outcome.raw_action_text, tag=f"fast_reply_step_{step}")
        acted_any = True
        if any(r.command.verb not in OVERLAY_VERBS for r in executed_safe):
            if rt.cfg.agent.post_action_settle_ms > 0 and not rt.cfg.agent.dry_run:
                await asyncio.sleep(rt.cfg.agent.post_action_settle_ms / 1000.0)
            if all(r.command.verb == "wait" for r in executed_safe):
                rt._capture_if_enabled("after_early_action")
            else:
                await rt._capture_post_action_frame(
                    "after_early_action",
                    fresh_after=time.time(),
                )
        final_status = "early_acted"
    else:
        final_status = "early_noop"

    step_record = {
        "step": step,
        "fast_ttft_ms": round(outcome.ttft_ms, 1) if outcome.ttft_ms is not None else None,
        "fast_usage": outcome.fast_usage,
        "actions": [r.to_dict() for r in outcome.step_results],
        "reflection": None,
    }
    return final_status, acted_any, step_record


async def handle_proactive_watch_and_commit(
    rt: Any,
    *,
    step: int,
    proactive_watch: bool,
    ephemeral_probe: bool,
    outcome: FastStepOutcome,
    commit_ephemeral_user: Callable[[], None],
) -> tuple[bool, dict[str, Any] | None, bool]:
    """处理主动屏幕监听首轮结果并提交快模型回复到共享记忆。

    - 若为主动监听首轮且返回纯 `noop`：不污染 KV-cache 滚动记忆，直接返回 `(should_break=True, step_record, promoted_acted=False)`；
    - 否则先按需提交 ephemeral user 与 assistant 回复；若为主动监听首轮且触发真实动作，则升级状态为 `running` 并广播 `task.started`。
    """
    if proactive_watch and step == 1 and not outcome.has_real_action:
        step_record = {
            "step": step,
            "fast_ttft_ms": round(outcome.ttft_ms, 1) if outcome.ttft_ms is not None else None,
            "fast_usage": outcome.fast_usage,
            "actions": [r.to_dict() for r in outcome.step_results],
            "reflection": None,
        }
        return True, step_record, False

    if ephemeral_probe:
        commit_ephemeral_user()
    rt.memory.append_assistant(outcome.raw_action_text, tag=f"fast_reply_step_{step}")

    promoted_acted = False
    if proactive_watch and step == 1 and outcome.has_real_action:
        promoted_acted = True
        rt._state = "running"
        rt._tasks_processed += 1
        first_summary = next(
            (r.command.raw for r in outcome.step_results if r.command.verb != "noop"),
            "Proactive assist",
        )
        await rt._emit("task.started", goal=f"[Proactive] {first_summary[:80]}", source="screen_watch")

    return False, None, promoted_acted
