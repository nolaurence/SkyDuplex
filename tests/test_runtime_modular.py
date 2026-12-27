"""`runtime.py` 模块化拆解后的独立单元测试与向后兼容契约测试。

覆盖新增子模块：
- `fast_executor.py`：自适应 settle、可打断 wait、流式 token 分发、`@eN` / `STALE_REF` 拦截、无损中断提交与循环检测；
- `reflect_runner.py`：`turbo`/`smart`/`always` 与 overlay/proactive 策略裁决、`run_bash`/`recall_history` 慢路径、完成态 `say` 递送与主动播报状态清理；
- `turn_context.py`：公网 WAN 图像预算裁剪、启动记忆恢复、中断声明、多帧运动轨迹上下文组装及空闲 rollover + 后台预热；
- `frame_capture.py` & `voice_watch.py`：动作后新鲜帧确认与超时降级、VAD/ASR 语音摄入、instant partial 去重、proactive watch 节流与状态恢复；
- `runtime.py`：`SkyDiveRuntime` 全部公开/受测属性、静态工具方法与 monkeypatch 挂钩向后兼容性。
"""
from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest
from PIL import Image

from skydive_agent.actions.executor import DryRunExecutor
from skydive_agent.actions.ui_tree import ResolvedUIElement, UIElementNode, UIElementsSnapshot
from skydive_agent.agent.fast_executor import (
    EARLY_PARTIAL_SAFE_VERBS,
    FAST_ATOMIC_VERBS,
    OVERLAY_VERBS,
    compute_effective_settle_ms,
    evaluate_fast_loop_step,
    execute_interruptible_wait,
    stream_and_execute_fast_step,
)
from skydive_agent.agent.frame_capture import (
    capture_post_action_frame,
    settle_and_capture_post_action,
)
from skydive_agent.agent.reflect_runner import (
    decide_reflection_policy,
    deliver_completed_plan_say,
    run_proactive_state_cleanup,
    run_reflect_tool_loop,
)
from skydive_agent.agent.reflector import ProactiveStateCleanup, ReflectionReport
from skydive_agent.agent.runtime import (
    SkyDiveRuntime,
    _EARLY_PARTIAL_SAFE_VERBS,
    _FAST_ATOMIC_VERBS,
    _OVERLAY_VERBS,
)
from skydive_agent.agent.turn_context import (
    GoalLoopState,
    finalize_post_task_memory,
    is_public_wan_without_dedup,
    prepare_fast_turn,
    prune_wan_images_if_needed,
    record_user_cancellation,
    restore_startup_memory_digest,
)
from skydive_agent.agent.voice_watch import feed_audio_pcm_stream, flush_audio_stream
from skydive_agent.audio.asr import MockASR
from skydive_agent.audio.vad import VADEvent
from skydive_agent.config import AgentConfig, AppConfig, ContextConfig, LLMConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.memory import SharedKVCacheMemory32K
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult, EngineEvent, ReflectionDecision, ScreenFrame


def _make_jpeg(color: tuple[int, int, int] = (30, 80, 140), size: tuple[int, int] = (320, 180)) -> bytes:
    """生成测试用纯色 JPEG 字节。"""
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _make_frame(seq: int, color: tuple[int, int, int] = (40, 90, 150), ts: float | None = None) -> ScreenFrame:
    return ScreenFrame(
        jpeg_bytes=_make_jpeg(color=color),
        width=320,
        height=180,
        seq=seq,
        ts=time.time() if ts is None else ts,
    )


class _DummyLLM:
    """最小桩模型，支持自定义流式输出、反思响应与缓存预热计数。"""

    def __init__(
        self,
        *,
        stream_chunks: list[str] | None = None,
        reflect_contents: list[str] | None = None,
        base_url: str = "http://127.0.0.1:8000/v1",
        dedup_enabled: bool = False,
        stream_gate: asyncio.Event | None = None,
    ) -> None:
        self.cfg = SimpleNamespace(base_url=base_url)
        self._dedup_enabled = dedup_enabled
        self._stream_chunks = list(stream_chunks or ['say "ok"\ndone "ok"\n'])
        self._reflect_contents = list(
            reflect_contents or ['{"task_completed": true, "should_continue": false, "next_action_plan": ""}']
        )
        self._stream_gate = stream_gate
        self.last_usage: dict[str, Any] = {"prompt_tokens": 120, "completion_tokens": 12}
        self.last_ttft_ms: float | None = 8.5
        self.last_decode_ms: float | None = 15.0
        self.fast_calls = 0
        self.reflect_calls = 0
        self.prefill_calls = 0

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.fast_calls += 1
        for idx, chunk in enumerate(self._stream_chunks):
            yield chunk
            if idx == 0 and self._stream_gate is not None:
                await self._stream_gate.wait()

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        self.reflect_calls += 1
        idx = min(self.reflect_calls - 1, len(self._reflect_contents) - 1)
        return LLMCallResult(
            content=self._reflect_contents[idx],
            elapsed_ms=12.0,
            usage={"prompt_tokens": 200, "completion_tokens": 20},
        )

    async def prefill_cache(self, messages: list[dict[str, Any]]) -> float:
        self.prefill_calls += 1
        return 14.2

    async def aclose(self) -> None:
        return None


def _build_runtime(
    tmp_path: Path,
    *,
    llm: Any | None = None,
    asr: Any | None = None,
    executor: Any | None = None,
    agent_cfg: AgentConfig | None = None,
    ctx_cfg: ContextConfig | None = None,
    frame_provider: Any = None,
    fresh_frame_provider: Any = None,
    session_id: str = "mod-test",
) -> SkyDiveRuntime:
    cfg = AppConfig(
        vad=VADConfig(backend="energy"),
        context=ctx_cfg or ContextConfig(runs_dir=str(tmp_path / "runs"), persistent_desktop_memory=False),
        agent=agent_cfg or AgentConfig(dry_run=True, reflect_mode="turbo", post_action_settle_ms=0),
    )
    return SkyDiveRuntime(
        cfg,
        llm=llm or _DummyLLM(),
        asr=asr or MockASR("默认语音"),
        executor=executor or DryRunExecutor(),
        history=HistoryStore(tmp_path / "runs", session_id=session_id),
        frame_provider=frame_provider,
        fresh_frame_provider=fresh_frame_provider,
    )


# ---------------------------------------------------------------------------
# 1. fast_executor.py 单元测试
# ---------------------------------------------------------------------------
def test_compute_effective_settle_ms_adaptive_and_non_adaptive() -> None:
    click_res = [ActionResult(command=ActionCommand(verb="click", args={"x": 10, "y": 20}, raw="click 10 20"), ok=True)]
    open_res = [ActionResult(command=ActionCommand(verb="open_app", args={"name": "Safari"}, raw='open_app "Safari"'), ok=True)]
    overlay_only = [ActionResult(command=ActionCommand(verb="clear", args={}, raw="clear"), ok=True)]

    assert compute_effective_settle_ms(click_res, base_ms=250, adaptive=True) == 60
    assert compute_effective_settle_ms(click_res, base_ms=40, adaptive=True) == 40
    assert compute_effective_settle_ms(click_res, base_ms=250, adaptive=False) == 250
    assert compute_effective_settle_ms(open_res, base_ms=250, adaptive=True) == 250
    assert compute_effective_settle_ms(overlay_only, base_ms=250, adaptive=True) == 250
    assert compute_effective_settle_ms(click_res, base_ms=0, adaptive=True) == 0


def test_execute_interruptible_wait_wakes_immediately_on_live_speech() -> None:
    async def _run() -> None:
        cancel_ev = asyncio.Event()
        speech_ev = asyncio.Event()
        stream_ev = asyncio.Event()
        cmd = ActionCommand(verb="wait", args={"ms": 2000}, raw="wait 2000")

        async def _trigger_speech() -> None:
            await asyncio.sleep(0.03)
            speech_ev.set()
            stream_ev.set()

        trigger = asyncio.create_task(_trigger_speech())
        t0 = time.perf_counter()
        res = await execute_interruptible_wait(
            cmd,
            cancel_event=cancel_ev,
            live_speech_event=speech_ev,
            live_stream_event=stream_ev,
            live_stream_frames=[],
            live_stream_notes=[],
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        await trigger
        assert res.ok is True
        assert elapsed_ms < 400.0

    asyncio.run(_run())


def test_stream_and_execute_fast_step_streaming_dispatch_and_stale_ref_interception(tmp_path: Path) -> None:
    async def _run() -> None:
        executed: list[ActionCommand] = []
        events: list[EngineEvent] = []

        class _RecExec:
            async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
                executed.append(cmd)
                return ActionResult(command=cmd, ok=True, elapsed_ms=1.5, simulated=True)

        llm = _DummyLLM(
            stream_chunks=[
                'label 100 100 "提示"\n',
                "click @e99\n",
                "click @e1\n",
                'say "已点击"\n',
                'done "完成"\n',
            ]
        )
        rt = _build_runtime(tmp_path, llm=llm, executor=_RecExec())
        rt.on_event(lambda ev: events.append(ev))
        rt._active_ui_refs = {
            "e1": ResolvedUIElement(
                ref="e1", role="button", label="确认", x=300, y=400, cx=600.0, cy=800.0, snapshot_id="s1"
            )
        }
        rt.memory.append_user("[MODE: FAST_ACTION]\n点击确认", frame=None, tag="test_prompt")

        outcome = await stream_and_execute_fast_step(
            rt,
            step=1,
            action_messages=rt.memory.messages(),
            instant_clear=None,
            early_partial=False,
            ephemeral_probe=False,
            commit_ephemeral_user=lambda: None,
        )

        assert outcome.cancelled is False
        assert outcome.had_overlay is True
        assert outcome.had_gui_action is True
        assert outcome.fast_emitted_done is True
        assert outcome.has_real_action is True
        # @e99 必须 fail-closed 拦截，绝不能触达真实执行器
        assert [c.verb for c in executed] == ["label", "click", "say", "done"]
        assert executed[1].args["x"] == 300 and executed[1].args["y"] == 400
        assert executed[1].args["display_x"] == 600.0 and executed[1].args["display_y"] == 800.0
        stale_res = [r for r in outcome.step_results if not r.ok]
        assert len(stale_res) == 1 and "STALE_REF" in (stale_res[0].error or "")
        assert any(ev.type == "assistant.reply" and ev.data["text"] == "已点击" for ev in events)
        await rt.aclose()

    asyncio.run(_run())


def test_stream_and_execute_fast_step_lossless_interrupt_commit(tmp_path: Path) -> None:
    async def _run() -> None:
        gate = asyncio.Event()
        first_done = asyncio.Event()
        committed_ephemeral = False

        class _SlowSecondExec:
            async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
                first_done.set()
                return ActionResult(command=cmd, ok=True, elapsed_ms=1.0, simulated=True)

        llm = _DummyLLM(stream_chunks=["click 50 60\n", "click 70 80\n"], stream_gate=gate)
        rt = _build_runtime(tmp_path, llm=llm, executor=_SlowSecondExec())

        def _commit_ephemeral() -> None:
            nonlocal committed_ephemeral
            committed_ephemeral = True
            rt.memory.append_user("[MODE: FAST_ACTION]\nephemeral", frame=None, tag="ephemeral_test")

        msgs = rt.memory.messages_with_ephemeral_user("[MODE: FAST_ACTION]\nephemeral", frame=None)
        task = asyncio.create_task(
            stream_and_execute_fast_step(
                rt,
                step=1,
                action_messages=msgs,
                instant_clear=None,
                early_partial=False,
                ephemeral_probe=True,
                commit_ephemeral_user=_commit_ephemeral,
            )
        )
        await asyncio.wait_for(first_done.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # 无损中断：已执行的 click 50 60 与 interrupted 注释必须成对提交到记忆与历史
        assert committed_ephemeral is True
        mem_msgs = rt.memory.messages()
        assert mem_msgs[-1]["role"] == "assistant"
        assert "click 50 60" in mem_msgs[-1]["content"]
        assert "interrupted by user" in mem_msgs[-1]["content"]
        history_text = rt.history.history_path.read_text(encoding="utf-8")
        assert "click 50 60" in history_text
        await rt.aclose()

    asyncio.run(_run())


def test_evaluate_fast_loop_step_cycle_detection_and_motion_wait_extension() -> None:
    click_a = [ActionResult(command=ActionCommand(verb="click", args={"x": 10, "y": 10}, raw="click 10 10"), ok=True)]
    click_b = [ActionResult(command=ActionCommand(verb="click", args={"x": 20, "y": 20}, raw="click 20 20"), ok=True)]
    sigs = ["click 10 10", "click 20 20", "click 10 10"]

    ev_cycle = evaluate_fast_loop_step(
        step=4,
        max_steps=20,
        burst_steps=4,
        fast_burst_max_steps=12,
        step_results=click_b,
        had_gui_action=True,
        is_pure_wait=False,
        had_live_motion=False,
        has_live_stream_frames=False,
        has_attach_frame=True,
        fast_emitted_done=False,
        fast_escalated=False,
        consecutive_waits=0,
        recent_signatures=sigs,
        marker_pt=(20, 20),
    )
    assert ev_cycle.cycle_len == 2
    assert ev_cycle.repeated_same_action is True
    assert ev_cycle.fast_stopped is True

    # 正常单步不循环时应拼接红点落点反馈提示
    ev_continue = evaluate_fast_loop_step(
        step=2,
        max_steps=20,
        burst_steps=2,
        fast_burst_max_steps=12,
        step_results=click_a,
        had_gui_action=True,
        is_pure_wait=False,
        had_live_motion=False,
        has_live_stream_frames=False,
        has_attach_frame=True,
        fast_emitted_done=False,
        fast_escalated=False,
        consecutive_waits=0,
        recent_signatures=[],
        marker_pt=(10, 10),
    )
    assert ev_continue.fast_stopped is False
    assert "exact landing point 10, 10" in ev_continue.pending_fast_summary

    # 动态画面持续 wait 时应自动放宽 burst 上限并支持高达 16 次观测
    wait_res = [ActionResult(command=ActionCommand(verb="wait", args={"ms": 300}, raw="wait 300"), ok=True)]
    ev_motion_wait = evaluate_fast_loop_step(
        step=11,
        max_steps=30,
        burst_steps=11,
        fast_burst_max_steps=12,
        step_results=wait_res,
        had_gui_action=True,
        is_pure_wait=True,
        had_live_motion=True,
        has_live_stream_frames=True,
        has_attach_frame=True,
        fast_emitted_done=False,
        fast_escalated=False,
        consecutive_waits=9,
        recent_signatures=[],
        marker_pt=None,
    )
    assert ev_motion_wait.fast_stopped is False
    assert ev_motion_wait.consecutive_waits == 10
    assert ev_motion_wait.burst_steps == 10


# ---------------------------------------------------------------------------
# 2. reflect_runner.py 单元测试
# ---------------------------------------------------------------------------
def test_decide_reflection_policy_modes_and_exemptions() -> None:
    # turbo 模式：干净 GUI + done 直接跳过慢反思
    p_turbo_clean = decide_reflection_policy(
        reflect_mode="turbo",
        any_gui_executed_in_task=True,
        any_overlay_executed_in_task=False,
        had_gui_action=True,
        had_overlay=False,
        has_real_action=True,
        proactive_watch=False,
        fast_emitted_done=True,
        fast_escalated=False,
        had_error=False,
        repeated_same_action=False,
        hit_burst_cap=False,
        empty_stop=False,
    )
    assert p_turbo_clean.needs_reflect is False

    # turbo 模式：出现错误或 escalate 或未发 done 时必须触发反思
    p_turbo_err = decide_reflection_policy(
        reflect_mode="turbo",
        any_gui_executed_in_task=True,
        any_overlay_executed_in_task=False,
        had_gui_action=True,
        had_overlay=False,
        has_real_action=True,
        proactive_watch=False,
        fast_emitted_done=True,
        fast_escalated=False,
        had_error=True,
        repeated_same_action=False,
        hit_burst_cap=False,
        empty_stop=False,
    )
    assert p_turbo_err.needs_reflect is True

    # smart vs always：纯语音问答（无 GUI）在 smart 下跳过、在 always 下反思
    common_qa = dict(
        any_gui_executed_in_task=False,
        any_overlay_executed_in_task=False,
        had_gui_action=False,
        had_overlay=False,
        has_real_action=True,
        proactive_watch=False,
        fast_emitted_done=True,
        fast_escalated=False,
        had_error=False,
        repeated_same_action=False,
        hit_burst_cap=False,
        empty_stop=False,
    )
    assert decide_reflection_policy(reflect_mode="smart", **common_qa).needs_reflect is False
    assert decide_reflection_policy(reflect_mode="always", **common_qa).needs_reflect is True

    # HUD overlay-only 即使在 always 模式下也豁免反思
    p_hud = decide_reflection_policy(
        reflect_mode="always",
        any_gui_executed_in_task=False,
        any_overlay_executed_in_task=True,
        had_gui_action=False,
        had_overlay=True,
        has_real_action=True,
        proactive_watch=False,
        fast_emitted_done=True,
        fast_escalated=False,
        had_error=False,
        repeated_same_action=False,
        hit_burst_cap=False,
        empty_stop=False,
    )
    assert p_hud.needs_reflect is False

    # proactive_watch 纯播报不走完整反思，而是进入轻量状态清理
    p_watch = decide_reflection_policy(
        reflect_mode="always",
        any_gui_executed_in_task=False,
        any_overlay_executed_in_task=False,
        had_gui_action=False,
        had_overlay=False,
        has_real_action=True,
        proactive_watch=True,
        fast_emitted_done=True,
        fast_escalated=False,
        had_error=False,
        repeated_same_action=False,
        hit_burst_cap=False,
        empty_stop=False,
    )
    assert p_watch.needs_reflect is False
    assert p_watch.should_cleanup_proactive_state is True


def test_run_reflect_tool_loop_bash_and_recall_history(tmp_path: Path) -> None:
    async def _run() -> None:
        events: list[EngineEvent] = []
        llm = _DummyLLM(
            reflect_contents=[
                '{"task_completed": false, "should_continue": true, "next_action_plan": "recall_history last 5m"}',
                '{"task_completed": true, "should_continue": false, "next_action_plan": "say \\"已查清并执行完成\\""}',
            ]
        )
        rt = _build_runtime(
            tmp_path,
            llm=llm,
            agent_cfg=AgentConfig(
                dry_run=True,
                reflect_mode="always",
                allow_slow_bash=True,
                slow_max_tool_rounds=4,
            ),
        )
        rt.on_event(lambda ev: events.append(ev))
        rt.history.log_user_input("测试历史记录条目", source="text")

        initial_report = ReflectionReport(
            decision=ReflectionDecision(
                task_completed=False,
                should_continue=True,
                next_action_plan="run_bash echo modular_bash_ok",
            ),
            raw_content='{"task_completed": false, "should_continue": true, "next_action_plan": "run_bash echo modular_bash_ok"}',
            reasoning_content="",
            elapsed_ms=5.0,
            usage={},
            messages_sent=1,
            evicted_before_call=False,
        )

        final_report = await run_reflect_tool_loop(rt, goal="排查并汇总", step=1, report=initial_report)
        assert final_report.decision.task_completed is True
        assert "已查清并执行完成" in final_report.decision.next_action_plan

        event_types = [e.type for e in events]
        assert "bash.started" in event_types
        assert "bash.result" in event_types
        assert "history.recalling" in event_types
        assert "history.recalled" in event_types

        bash_res_ev = next(e for e in events if e.type == "bash.result")
        assert bash_res_ev.data["exit_code"] == 0
        assert bash_res_ev.data["blocked"] is False

        # allow_slow_bash=False 时不执行 run_bash
        rt.cfg.agent.allow_slow_bash = False
        stopped_report = await run_reflect_tool_loop(rt, goal="禁用bash", step=2, report=initial_report)
        assert stopped_report is initial_report
        await rt.aclose()

    asyncio.run(_run())


def test_deliver_completed_plan_say_and_proactive_state_cleanup(tmp_path: Path) -> None:
    async def _run() -> None:
        events: list[EngineEvent] = []
        rt = _build_runtime(tmp_path)
        rt.on_event(lambda ev: events.append(ev))

        delivered = await deliver_completed_plan_say(
            rt,
            step=1,
            decision=ReflectionDecision(
                task_completed=True,
                should_continue=False,
                next_action_plan='say "后台命令结果已准备好"',
            ),
            fallback_frame=None,
        )
        assert delivered is True
        assert any(ev.type == "assistant.reply" and ev.data["text"] == "后台命令结果已准备好" for ev in events)

        not_delivered = await deliver_completed_plan_say(
            rt,
            step=2,
            decision=ReflectionDecision(task_completed=True, should_continue=False, next_action_plan="click 10 20"),
            fallback_frame=None,
        )
        assert not_delivered is False

        # 主动状态清理：仅移除已播报项，保留外层未完成监控
        rt._user_request_count = 1
        rt._active_watch_items = ["弹窗出现时提醒我", "下载完成后通知我"]

        async def _fake_cleanup(**kwargs: Any) -> ProactiveStateCleanup:
            return ProactiveStateCleanup(
                resolved_items=["弹窗出现时提醒我"],
                remaining_active_watches=["下载完成后通知我"],
                should_keep_watching=True,
                elapsed_ms=9.0,
            )

        rt.reflector.cleanup_proactive_state = _fake_cleanup  # type: ignore[method-assign]
        say_results = [
            ActionResult(command=ActionCommand(verb="say", args={"text": "弹窗已出现"}, raw='say "弹窗已出现"'), ok=True)
        ]
        await run_proactive_state_cleanup(rt, step=1, step_results=say_results)
        assert rt._active_watch_items == ["下载完成后通知我"]
        assert any(ev.type == "reflection.state_cleanup" for ev in events)
        await rt.aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. turn_context.py 单元测试
# ---------------------------------------------------------------------------
def test_wan_image_pruning_startup_digest_and_cancellation(tmp_path: Path) -> None:
    wan_llm = _DummyLLM(base_url="https://api.example.com/v1", dedup_enabled=False)
    wan_dedup_llm = _DummyLLM(base_url="https://api.example.com/v1", dedup_enabled=True)
    local_llm = _DummyLLM(base_url="http://127.0.0.1:8000/v1", dedup_enabled=False)

    assert is_public_wan_without_dedup(wan_llm) is True
    assert is_public_wan_without_dedup(wan_dedup_llm) is False
    assert is_public_wan_without_dedup(local_llm) is False

    mem = SharedKVCacheMemory32K("system prompt", ContextConfig(runs_dir=str(tmp_path / "runs")))
    for seq in range(1, 5):
        mem.append_user(f"turn {seq}", frame=_make_frame(seq), tag=f"t{seq}")
        mem.append_assistant("ok", tag=f"a{seq}")
    assert mem.stats()["attached_images"] == 4

    # 本地模型与去重代理不裁剪
    assert prune_wan_images_if_needed(local_llm, mem, max_attached=2, keep_recent=2) is False
    assert prune_wan_images_if_needed(wan_dedup_llm, mem, max_attached=2, keep_recent=2) is False
    # 公网 WAN 裁剪至最近 2 张
    assert prune_wan_images_if_needed(wan_llm, mem, max_attached=2, keep_recent=2) is True
    assert mem.stats()["attached_images"] == 2

    # 启动记忆摘要恢复与取消声明写入
    fake_history = SimpleNamespace(build_startup_digest=lambda: "[PRIOR COMPUTER MEMORY]\n- 昨天打开了文档")
    assert restore_startup_memory_digest(fake_history, mem, enabled=False) is False
    assert restore_startup_memory_digest(fake_history, mem, enabled=True) is True
    assert any("PRIOR COMPUTER MEMORY" in str(m.get("content", "")) for m in mem.messages())

    before_len = len(mem.messages())
    assert record_user_cancellation(mem, "superseded_by_new_input") is False
    assert len(mem.messages()) == before_len
    assert record_user_cancellation(mem, "user_esc") is True
    assert len(mem.messages()) == before_len + 2
    assert "USER STOPPED TASK (user_esc)" in str(mem.messages()[-2]["content"])


def test_prepare_fast_turn_motion_frames_and_post_task_rollover_prefill(tmp_path: Path) -> None:
    async def _run() -> None:
        events: list[EngineEvent] = []
        llm = _DummyLLM(base_url="https://api.example.com/v1")
        ctx_cfg = ContextConfig(
            runs_dir=str(tmp_path / "runs"),
            persistent_desktop_memory=False,
            max_tokens=4000,
            reserve_output_tokens=400,
            rollover_idle_ratio=0.35,
            evict_target_ratio=0.25,
            prefill_on_rollover=True,
        )
        rt = _build_runtime(tmp_path, llm=llm, ctx_cfg=ctx_cfg)
        rt.on_event(lambda ev: events.append(ev))

        # 注入多帧实时画面变化与实时语音注记，检验 fast_closed_loop 多帧打包
        f1 = _make_frame(1, color=(10, 20, 30), ts=100.0)
        f2 = _make_frame(2, color=(60, 70, 80), ts=101.0)
        f3 = _make_frame(3, color=(120, 130, 140), ts=102.0)
        rt.push_live_stream_update(speech="往右边拖一点", frame=f2, change_ratio=0.12)
        rt.push_live_stream_update(frame=f3, change_ratio=0.25)

        state = GoalLoopState(
            goal="拖拽窗口",
            source="text",
            step=2,
            burst_steps=2,
            pending_fast_frame=f1,
            pending_fast_summary="move 10 20 -> OK",
            from_reflect=False,
        )
        turn = await prepare_fast_turn(rt, state)
        assert turn.prompt_mode == "fast_closed_loop"
        assert turn.had_live_motion is True
        assert turn.attach_frame is not None
        assert len(turn.attach_extra_frames) >= 1
        assert "Motion sequence attached" in turn.fast_user_text
        assert "往右边拖一点" in turn.fast_user_text
        assert state.pending_fast_frame is None
        assert state.pending_fast_summary == ""

        # 填充上下文触发空闲水位 rollover 与后台 prefill
        for idx in range(8):
            rt.memory.append_user(
                f"历史长文本轮次 {idx} " + ("内容" * 180),
                frame=_make_frame(10 + idx, color=(idx * 25 % 255, 50, 90)),
                tag=f"fill_{idx}",
            )
            rt.memory.append_assistant("已执行动作并记录状态 " + ("细节" * 80), tag=f"fill_a_{idx}")

        finalize_post_task_memory(rt, final_status="completed", early_partial=False, proactive_watch=False)
        assert rt._prefill_task is not None
        await rt._prefill_task
        assert llm.prefill_calls == 1
        assert any(ev.type == "context.prefilled" for ev in events)
        await rt.aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. frame_capture.py 与 voice_watch.py 单元测试
# ---------------------------------------------------------------------------
def test_capture_post_action_frame_freshness_and_stale_warning(tmp_path: Path) -> None:
    async def _run() -> None:
        fresh_ts = time.time() + 10.0

        async def _async_fresh_provider(seq: int) -> ScreenFrame:
            return _make_frame(seq, color=(20, 180, 90), ts=fresh_ts)

        rt_fresh = _build_runtime(tmp_path, fresh_frame_provider=_async_fresh_provider, session_id="fresh-ok")
        frame, is_fresh = await capture_post_action_frame(rt_fresh, "after_click", fresh_after=time.time())
        assert frame is not None and is_fresh is True
        assert rt_fresh._latest_frame is frame

        # 仅返回旧时间戳帧时应超时降级并返回 stale 警告文本
        stale_ts = time.time() - 5.0
        rt_stale = _build_runtime(
            tmp_path,
            agent_cfg=AgentConfig(
                dry_run=True,
                post_action_settle_ms=0,
                post_action_fresh_timeout_ms=60,
                annotate_pointer_marker=False,
                annotate_coord_ruler=False,
                ui_tree_enabled=False,
            ),
            frame_provider=lambda seq: _make_frame(seq, color=(90, 90, 90), ts=stale_ts),
            session_id="fresh-stale",
        )
        click_results = [ActionResult(command=ActionCommand(verb="click", args={"x": 40, "y": 50}, raw="click 40 50"), ok=True)]
        post_cap = await settle_and_capture_post_action(
            rt_stale,
            step=1,
            step_results=click_results,
            had_gui_action=True,
            is_pure_wait=False,
            ruler_annotated_seqs=set(),
        )
        assert post_cap.post_frame is not None
        assert post_cap.post_frame_fresh is False
        assert "could NOT be confirmed as fresh" in post_cap.post_action_stale_note

        await rt_fresh.aclose()
        await rt_stale.aclose()

    asyncio.run(_run())


def test_voice_ingest_vad_asr_and_error_isolation(tmp_path: Path) -> None:
    async def _run() -> None:
        events: list[EngineEvent] = []
        submitted: list[tuple[str, str]] = []

        class _FakeVAD:
            backend_name = "fake"
            in_speech = False

            def feed(self, pcm: bytes) -> list[VADEvent]:
                return [
                    VADEvent(kind="speech_start", pcm=b"", duration_ms=120.0, speech_prob=0.92),
                    VADEvent(kind="speech_end", pcm=b"\x01\x02" * 40, duration_ms=480.0),
                ]

            def flush(self) -> list[VADEvent]:
                return [VADEvent(kind="speech_end", pcm=b"\x03\x04" * 20, duration_ms=210.0)]

        class _FlakyASR:
            def __init__(self) -> None:
                self.calls = 0

            async def transcribe(self, pcm: bytes, sample_rate: int) -> Any:
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("asr timeout")
                return SimpleNamespace(text="打开浏览器", elapsed_ms=18.5)

        rt = _build_runtime(tmp_path, asr=_FlakyASR())
        rt.vad = _FakeVAD()  # type: ignore[assignment]
        rt.on_event(lambda ev: events.append(ev))

        async def _fake_submit(text: str, *, source: str = "text", wait: bool = True) -> dict[str, Any]:
            submitted.append((text, source))
            return {"status": "started", "goal": text, "source": source}

        rt.submit_text = _fake_submit  # type: ignore[method-assign]

        triggered = await feed_audio_pcm_stream(rt, b"\x00\x00" * 160)
        assert len(triggered) == 1
        assert submitted == [("打开浏览器", "voice")]
        assert any(ev.type == "vad.speech_start" for ev in events)
        assert any(ev.type == "asr.final" and ev.data["text"] == "打开浏览器" for ev in events)

        # flush 阶段 ASR 抛异常时必须发 error(stage="asr") 而不中断调用链
        flushed = await flush_audio_stream(rt)
        assert flushed == []
        assert any(ev.type == "error" and ev.data.get("stage") == "asr" for ev in events)
        await rt.aclose()

    asyncio.run(_run())


def test_instant_partial_dedup_and_proactive_watch_throttling_and_recovery(tmp_path: Path) -> None:
    async def _run() -> None:
        llm = _DummyLLM(stream_chunks=["noop\n"])
        rt = _build_runtime(
            tmp_path,
            llm=llm,
            agent_cfg=AgentConfig(
                dry_run=True,
                reflect_mode="turbo",
                early_action_on_partial=True,
                proactive_screen_watch=True,
                post_action_settle_ms=0,
            ),
        )
        # 1) instant partial clear 去重：首次执行，第二次命中 already_cleared
        first = await rt.submit_partial_speech("清除标注", wait=True)
        assert first["status"] == "early_acted" and first["instant"] is True
        second = await rt.submit_partial_speech("清除标注", wait=True)
        assert second["status"] == "early_noop" and second["reason"] == "already_cleared"
        assert llm.fast_calls == 0

        # 2) proactive screen watch 在用户说话时必须节流跳过
        rt.vad = SimpleNamespace(backend_name="stub", in_speech=True)  # type: ignore[assignment]
        skipped = await rt.submit_screen_watch(_make_frame(1), change_ratio=0.2, wait=True)
        assert skipped == {"status": "skipped", "reason": "busy_or_speaking"}
        assert rt.is_idle is True

        # 3) 静音空闲时允许巡检，noop 零污染记忆并恢复 idle 与清理过期 refs
        rt.vad = SimpleNamespace(backend_name="stub", in_speech=False)  # type: ignore[assignment]
        rt._active_ui_refs = {
            "e1": ResolvedUIElement(ref="e1", role="button", label="旧按钮", x=1, y=1, cx=1.0, cy=1.0, snapshot_id="s0")
        }
        mem_turns_before = len(rt.memory.messages())
        watch_res = await rt.submit_screen_watch(_make_frame(2, color=(200, 10, 10)), change_ratio=0.18, wait=True)
        assert watch_res["status"] == "noop"
        assert rt.is_idle is True
        assert rt._active_ui_refs == {}
        assert len(rt.memory.messages()) == mem_turns_before
        await rt.aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. SkyDiveRuntime 向后兼容接口契约测试
# ---------------------------------------------------------------------------
def test_runtime_backward_compat_exports_attributes_and_monkeypatch_hooks(tmp_path: Path) -> None:
    assert _OVERLAY_VERBS == OVERLAY_VERBS
    assert _FAST_ATOMIC_VERBS == FAST_ATOMIC_VERBS
    assert _EARLY_PARTIAL_SAFE_VERBS == EARLY_PARTIAL_SAFE_VERBS

    async def _run() -> None:
        executed: list[ActionCommand] = []

        class _RecExec:
            async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
                executed.append(cmd)
                return ActionResult(command=cmd, ok=True, elapsed_ms=1.0, simulated=True)

        llm = _DummyLLM(stream_chunks=['click @e1\ndone "clicked"\n'])
        rt = _build_runtime(
            tmp_path,
            llm=llm,
            executor=_RecExec(),
            agent_cfg=AgentConfig(dry_run=False, reflect_mode="turbo", ui_tree_enabled=True, post_action_settle_ms=0),
            frame_provider=lambda seq: _make_frame(seq, color=(60, 120, 180)),
        )

        # 验证所有对外/单测依赖属性存在
        for attr in (
            "cfg",
            "history",
            "memory",
            "executor",
            "llm",
            "asr",
            "vad",
            "reflector",
            "_active_ui_refs",
            "_frame_provider",
            "_fresh_frame_provider",
            "_ui_tree_provider",
            "_latest_frame",
            "_frame_seq",
            "_state",
            "_active_watch_items",
            "_pending_partial_text",
            "_prefill_task",
            "_server_len_checked",
            "last_action_finished_at",
        ):
            assert hasattr(rt, attr), f"SkyDiveRuntime 缺少兼容属性: {attr}"

        # 验证静态视觉工具与状态接口
        base = _make_frame(1, color=(80, 90, 100))
        assert SkyDiveRuntime._downscale_frame(base, 160).width <= 160
        assert SkyDiveRuntime._visual_diff_ratio(base.jpeg_bytes, base.jpeg_bytes) == 0.0
        assert SkyDiveRuntime._annotate_coord_ruler(base, coord_space="pixel") is base
        st = rt.status()
        assert st["state"] == "idle" and st["session_id"] == rt.session_id

        # 验证 monkeypatch `_capture_ui_tree_snapshot` 在拆分后的完整管道中依然生效
        snap = UIElementsSnapshot(
            elements=[UIElementNode(role="button", label="提交", cx=160.0, cy=90.0, width=80.0, height=30.0)],
            display_bounds=(0.0, 0.0, 320.0, 180.0),
            active_app="TestApp",
        )

        async def _fake_ui_snap() -> UIElementsSnapshot:
            return snap

        rt._capture_ui_tree_snapshot = _fake_ui_snap  # type: ignore[method-assign]

        q = rt.subscribe()
        res = await rt.submit_text("点击提交按钮", wait=True)
        rt.unsubscribe(q)

        assert res["status"] == "completed"
        clicks = [c for c in executed if c.verb == "click"]
        assert len(clicks) == 1
        assert clicks[0].args["ref"] == "e1"
        assert clicks[0].args["ref_label"] == "提交"
        assert rt.is_idle is True
        await rt.aclose()

    asyncio.run(_run())
