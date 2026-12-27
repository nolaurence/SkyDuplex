"""屏幕截帧采集、实时帧流缓冲与动作后新鲜帧确认流水线。

从 `runtime.py` 拆出，集中管理：
- 手动/推送/自动截帧与持久化归档（保持 `_frame_seq` 与 `_latest_frame` 权威状态同步）
- 实时画面帧流去重、压缩与增量事件唤醒（`push_live_stream_update` / `drain_live_frames`）
- 任务首帧准备（支持 `early_partial` 3s 复用、`voice` 2s 视觉无变化复用及截图/UI Tree 并行抓取）
- 动作后自适应等待（settle）、新鲜帧确认（防 ScreenCaptureKit 延迟旧帧误判）与指针红点/坐标尺标注
"""
from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass
from typing import Any

from ..actions.ui_tree import UIElementsSnapshot
from ..types import ActionResult, ScreenFrame


@dataclass
class PostActionCaptureOutcome:
    """单步动作执行后完成 settle、抓帧、新鲜度判定及标注后的汇总结果。"""

    post_frame: ScreenFrame | None
    post_frame_fresh: bool
    post_ui_snap: UIElementsSnapshot | None
    post_action_stale_note: str
    marker_pt: tuple[int, int] | None
    settle_ms_actual: float
    capture_ms_actual: float


def capture_now_frame(rt: Any, label: str = "manual_capture") -> ScreenFrame:
    """立即采集一帧屏幕画面，归档到历史存储并通知事件订阅者。"""
    if rt._frame_provider is not None:
        rt._frame_seq += 1
        frame = rt._frame_provider(rt._frame_seq)
    else:
        rt._frame_seq += 1
        frame = rt._capture_native_screen(
            max_edge=rt.cfg.agent.watch_max_edge,
            jpeg_quality=rt.cfg.agent.jpeg_quality,
            seq=rt._frame_seq,
        )
    saved = rt.history.save_frame(frame, label=label)
    rt._latest_frame = saved
    rt._notify_frame_sync(saved, label)
    return saved


def update_pushed_frame(
    rt: Any,
    jpeg_bytes: bytes,
    width: int,
    height: int,
    *,
    mime_type: str = "image/jpeg",
    label: str = "screen",
) -> ScreenFrame:
    """接收外部推送的图像帧字节，编排序号并归档。"""
    rt._frame_seq += 1
    raw_frame = ScreenFrame(
        jpeg_bytes=jpeg_bytes,
        width=width,
        height=height,
        seq=rt._frame_seq,
        mime_type=mime_type,
    )
    saved = rt.history.save_frame(raw_frame, label=label)
    rt._latest_frame = saved
    rt._notify_frame_sync(saved, label)
    return saved


def capture_if_enabled(rt: Any, label: str) -> ScreenFrame | None:
    """按配置（自定义 provider 或自动原生截屏）采集一帧；未开启或失败时回退最新缓存帧。"""
    if rt._frame_provider is not None:
        rt._frame_seq += 1
        frame = rt._frame_provider(rt._frame_seq)
        saved = rt.history.save_frame(frame, label=label)
        rt._latest_frame = saved
        rt._notify_frame_sync(saved, label)
        return saved
    if rt.cfg.agent.auto_capture_screen:
        try:
            rt._frame_seq += 1
            frame = rt._capture_native_screen(
                max_edge=rt.cfg.agent.watch_max_edge,
                jpeg_quality=rt.cfg.agent.jpeg_quality,
                seq=rt._frame_seq,
            )
            saved = rt.history.save_frame(frame, label=label)
            rt._latest_frame = saved
            rt._notify_frame_sync(saved, label)
            return saved
        except Exception:
            return rt._latest_frame
    return rt._latest_frame


def store_captured_frame(rt: Any, frame: ScreenFrame, label: str) -> ScreenFrame:
    """为按需拉取/新鲜抓取到的帧分配递增序号、落盘归档并发布帧事件。"""
    rt._frame_seq += 1
    sequenced = ScreenFrame(
        jpeg_bytes=frame.jpeg_bytes,
        width=frame.width,
        height=frame.height,
        seq=rt._frame_seq,
        ts=frame.ts,
        mime_type=frame.mime_type,
    )
    saved = rt.history.save_frame(sequenced, label=label)
    rt._latest_frame = saved
    rt._notify_frame_sync(saved, label)
    return saved


async def capture_post_action_frame(
    rt: Any,
    label: str,
    *,
    fresh_after: float,
) -> tuple[ScreenFrame | None, bool]:
    """获取确保晚于 `fresh_after` 的动作后确认截图。

    流式 ScreenCaptureKit 链路可能存在最高约 2 秒延迟（节流/变化门控/心跳），
    若直接复用缓存最新帧会导致模型拿动作前旧图误判开关类操作。
    返回 `(frame, is_fresh)`，其中 `is_fresh=False` 表示超时降级返回了未确认新鲜的帧。
    """
    if rt._fresh_frame_provider is not None:
        try:
            cand = rt._fresh_frame_provider(rt._frame_seq + 1)
            if inspect.isawaitable(cand):
                cand = await cand
            if cand is not None and cand.ts > fresh_after:
                return rt._store_captured_frame(cand, label), True
        except Exception as exc:
            print(f"[SCREEN] Fresh post-action capture failed ({label}): {exc}", flush=True)

    if rt._frame_provider is not None:
        timeout_s = max(0.0, rt.cfg.agent.post_action_fresh_timeout_ms / 1000.0)
        deadline = time.monotonic() + timeout_s
        last: ScreenFrame | None = None
        while True:
            try:
                cand = await asyncio.to_thread(rt._frame_provider, rt._frame_seq + 1)
            except Exception:
                cand = None
            if cand is not None:
                last = cand
                if cand.ts > fresh_after:
                    return rt._store_captured_frame(cand, label), True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.04, remaining))
        if last is not None:
            return rt._store_captured_frame(last, label), False

    if rt.cfg.agent.auto_capture_screen:
        try:
            rt._frame_seq += 1
            frame = await asyncio.to_thread(
                rt._capture_native_screen,
                max_edge=rt.cfg.agent.watch_max_edge,
                jpeg_quality=rt.cfg.agent.jpeg_quality,
                seq=rt._frame_seq,
            )
            saved = rt.history.save_frame(frame, label=label)
            rt._latest_frame = saved
            rt._notify_frame_sync(saved, label)
            return saved, True
        except Exception:
            return rt._latest_frame, False
    return rt._latest_frame, True


def ingest_live_frame(rt: Any, frame: ScreenFrame, *, label: str) -> ScreenFrame:
    """对实时流帧执行统一缩放、字节去重、编排序号并归档。"""
    compact = rt._downscale_frame(frame, rt.cfg.agent.watch_max_edge)
    if rt._latest_frame is not None and compact.jpeg_bytes == rt._latest_frame.jpeg_bytes:
        return rt._latest_frame
    rt._frame_seq += 1
    sequenced = ScreenFrame(
        jpeg_bytes=compact.jpeg_bytes,
        width=compact.width,
        height=compact.height,
        seq=rt._frame_seq,
        ts=compact.ts,
        mime_type=compact.mime_type,
    )
    saved = rt.history.save_frame(sequenced, label=label)
    rt._latest_frame = saved
    return saved


def drain_live_frames(
    rt: Any,
    *,
    label: str,
    min_ts: float | None = None,
) -> list[ScreenFrame]:
    """按时间顺序取出并归档所有待处理的差异实时流帧。"""
    if not rt._live_stream_frames:
        return []
    raw_list = list(rt._live_stream_frames)
    rt._live_stream_frames.clear()
    if min_ts is not None:
        raw_list = [raw for raw in raw_list if raw.ts >= min_ts]
    archived: list[ScreenFrame] = []
    for raw in raw_list:
        prev_seq = rt._frame_seq
        saved = rt._ingest_live_frame(raw, label=label)
        if saved.seq != prev_seq or not archived:
            if not archived or saved.seq != archived[-1].seq:
                archived.append(saved)
    return archived


def push_live_stream_update(
    rt: Any,
    *,
    speech: str | None = None,
    frame: ScreenFrame | None = None,
    change_ratio: float = 0.0,
) -> None:
    """向正在运行的推理闭环注入实时增量语音或屏幕画面变化，并立即唤醒等待事件。"""
    updated = False
    if speech and speech.strip():
        rt._live_stream_notes.append(f"Live partial speech: {speech.strip()}")
        rt._live_speech_event.set()
        updated = True
    if frame is not None:
        if not rt._live_stream_frames or frame.jpeg_bytes != rt._live_stream_frames[-1].jpeg_bytes:
            rt._live_stream_frames.append(frame)
            if len(rt._live_stream_frames) > 24:
                rt._live_stream_frames = rt._live_stream_frames[-24:]
        if change_ratio > 0:
            rt._live_stream_notes.append(f"Live screen changed ({change_ratio * 100:.1f}%, seq={frame.seq})")
        updated = True
    if len(rt._live_stream_notes) > 8:
        rt._live_stream_notes = rt._live_stream_notes[-8:]
    if updated:
        rt._live_stream_event.set()


async def prepare_initial_frame_and_ui(
    rt: Any,
    *,
    source: str,
    instant_clear: Any,
    proactive_watch: bool,
    watch_frame: ScreenFrame | None,
    early_partial: bool,
) -> tuple[ScreenFrame | None, UIElementsSnapshot | None]:
    """为任务首轮准备初始截图，并在适用场景下并行采集 OS UIA/AX 控件树快照。"""
    prefetched_ui_snap: UIElementsSnapshot | None = None
    if instant_clear:
        return None, None

    if proactive_watch and watch_frame is not None:
        compact = rt._downscale_frame(watch_frame, rt.cfg.agent.watch_max_edge)
        rt._frame_seq += 1
        compact = ScreenFrame(
            jpeg_bytes=compact.jpeg_bytes,
            width=compact.width,
            height=compact.height,
            seq=rt._frame_seq,
            ts=compact.ts,
            mime_type=compact.mime_type,
        )
        initial_frame = rt.history.save_frame(compact, label="watch")
        rt._latest_frame = initial_frame
        return initial_frame, None

    if early_partial:
        # 复用 3 秒内的新鲜缓存帧，实现零同步截屏延迟与 100% KV-cache 命中
        fresh_needed = (
            rt._latest_frame is None
            or (time.time() - rt._latest_frame.ts) >= 3.0
        )
        initial_frame = (
            rt._latest_frame
            if not fresh_needed
            else await asyncio.to_thread(rt._capture_if_enabled, "initial")
        )
        return initial_frame, None

    if rt._frame_provider is not None or rt.cfg.agent.auto_capture_screen or rt._latest_frame is None:
        # 语音输入且 2 秒内刚记录过同序号帧且视觉无变化时，直接复用缓存帧避免重复上传 JPEG
        if (
            source == "voice"
            and rt._latest_frame is not None
            and rt._last_visual_seq_seen == rt._latest_frame.seq
            and (time.time() - rt._latest_frame.ts) < 2.0
            and rt._frame_provider is not None
        ):
            cand, prefetched_ui_snap = await asyncio.gather(
                asyncio.to_thread(rt._frame_provider, rt._frame_seq + 1),
                rt._capture_ui_tree_snapshot(),
            )
            if cand is not None and rt._visual_diff_ratio(rt._latest_frame.jpeg_bytes, cand.jpeg_bytes) < 0.015:
                return rt._latest_frame, prefetched_ui_snap
            initial_frame = await asyncio.to_thread(rt._capture_if_enabled, "initial")
            return initial_frame, prefetched_ui_snap

        initial_frame, prefetched_ui_snap = await asyncio.gather(
            asyncio.to_thread(rt._capture_if_enabled, "initial"),
            rt._capture_ui_tree_snapshot(),
        )
        return initial_frame, prefetched_ui_snap

    return rt._latest_frame, None


async def settle_and_capture_post_action(
    rt: Any,
    *,
    step: int,
    step_results: list[ActionResult],
    had_gui_action: bool,
    is_pure_wait: bool,
    ruler_annotated_seqs: set[int],
) -> PostActionCaptureOutcome:
    """在 GUI 动作后执行自适应 settle、并行新鲜抓帧与 UI Tree 采集，并按需叠加红点/坐标尺标注。"""
    settle_ms_actual = 0.0
    if had_gui_action and not is_pure_wait and not rt.cfg.agent.dry_run:
        eff_settle_ms = rt._effective_settle_ms(step_results)
        if eff_settle_ms > 0:
            t_settle0 = time.perf_counter()
            await asyncio.sleep(eff_settle_ms / 1000.0)
            settle_ms_actual = (time.perf_counter() - t_settle0) * 1000.0

    post_frame: ScreenFrame | None = None
    post_frame_fresh = True
    post_ui_snap: UIElementsSnapshot | None = None
    capture_ms_actual = 0.0
    if had_gui_action and not (is_pure_wait and rt._live_stream_frames):
        t_cap0 = time.perf_counter()
        if is_pure_wait:
            post_frame, post_ui_snap = await asyncio.gather(
                asyncio.to_thread(rt._capture_if_enabled, f"after_step_{step}"),
                rt._capture_ui_tree_snapshot(),
            )
        else:
            (post_frame, post_frame_fresh), post_ui_snap = await asyncio.gather(
                rt._capture_post_action_frame(
                    f"after_step_{step}",
                    fresh_after=time.time(),
                ),
                rt._capture_ui_tree_snapshot(),
            )
        capture_ms_actual = (time.perf_counter() - t_cap0) * 1000.0

    post_action_stale_note = ""
    if had_gui_action and not is_pure_wait and not post_frame_fresh:
        post_action_stale_note = (
            "IMPORTANT: the post-action screenshot above could NOT be confirmed as fresh "
            "(screen stream lagged behind your last action). Do NOT blindly repeat a toggle action "
            "such as pressing space or clicking play/pause; emit `wait 600` and re-check first.\n"
        )

    marker_pt: tuple[int, int] | None = None
    want_ruler = (
        rt.cfg.agent.annotate_coord_ruler
        and (rt.cfg.agent.coord_space or "pixel").strip().lower() != "pixel"
    )
    if (
        post_frame is not None
        and had_gui_action
        and not is_pure_wait
        and rt.cfg.agent.annotate_pointer_marker
    ):
        t_ann0 = time.perf_counter()
        post_frame, marker_pt = rt._annotate_pointer_marker(
            post_frame,
            step_results,
            coord_space=rt.cfg.agent.coord_space,
            draw_coord_ruler=want_ruler,
            jpeg_quality=rt.cfg.agent.jpeg_quality,
        )
        if post_frame is not None and want_ruler:
            ruler_annotated_seqs.add(post_frame.seq)
        capture_ms_actual += (time.perf_counter() - t_ann0) * 1000.0
    elif post_frame is not None and want_ruler and post_frame.seq not in ruler_annotated_seqs:
        t_ann0 = time.perf_counter()
        post_frame = rt._annotate_coord_ruler(
            post_frame,
            coord_space=rt.cfg.agent.coord_space,
            jpeg_quality=rt.cfg.agent.jpeg_quality,
        )
        if post_frame is not None:
            ruler_annotated_seqs.add(post_frame.seq)
        capture_ms_actual += (time.perf_counter() - t_ann0) * 1000.0

    return PostActionCaptureOutcome(
        post_frame=post_frame,
        post_frame_fresh=post_frame_fresh,
        post_ui_snap=post_ui_snap,
        post_action_stale_note=post_action_stale_note,
        marker_pt=marker_pt,
        settle_ms_actual=settle_ms_actual,
        capture_ms_actual=capture_ms_actual,
    )
