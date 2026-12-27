"""会话屏幕帧管理、按需新鲜截屏与主动巡屏监听模块。

职责：
  - 接收并按序号缓存客户端视频帧（滑动保留最近 64 帧），提供最新帧兜底与合成占位帧；
  - 支持按需拉取新鲜截屏（`media.frame.request` / `media.frame.result` 及 Android ADB 直抓）；
  - 实现 64x36 灰度网格帧差检测（屏蔽顶部状态栏时钟与底部悬浮条区域，防止自触发）；
  - 统一驱动活跃任务的实时视觉流喂入、空闲态主动巡屏监听与自适应退避静默归档，以及本地轮询回退循环。
"""
from __future__ import annotations

import asyncio
import math
import sys
import time
import uuid
from io import BytesIO
from typing import Any, Callable

import numpy as np
from PIL import Image

from ..agent.runtime import SkyDiveRuntime
from ..types import ScreenFrame

# 帧序号缓存上限与按需截屏等待超时
_MAX_CACHED_FRAMES = 64
_DEFAULT_FRESH_FRAME_TIMEOUT_S = 0.9


def estimate_frame_diff_rect(
    prev_gray: np.ndarray | None,
    jpeg_bytes: bytes,
) -> tuple[np.ndarray, list[int], int, int, float]:
    """在 64x36 灰度网格上计算变化外接矩形 `[x, y, w, h]` 与真实变化比例 `0.0..1.0`。

    自动屏蔽第 0 行（顶部状态栏时钟）以及底部居中悬浮伴随栏区域（`y >= 76%` 且 `22% <= x <= 78%`），
    避免客户端自身回复气泡引发循环自触发。
    """
    gw, gh = 64, 36
    with Image.open(BytesIO(jpeg_bytes)) as im:
        fw, fh = im.size
        small = np.asarray(im.convert("L").resize((gw, gh), Image.Resampling.BILINEAR), dtype=np.int16)
    if prev_gray is None or prev_gray.shape != small.shape:
        return small, [0, 0, 0, 0], fw, fh, 0.0
    diff = np.abs(small - prev_gray)
    # 屏蔽顶部菜单栏时钟所在行
    diff[0, :] = 0
    # 屏蔽底部居中悬浮条与回复弹窗区，防止助手自身 UI 更新触发巡屏
    y_cut = int(gh * 0.76)
    x_lo, x_hi = int(gw * 0.22), int(gw * 0.78)
    diff[y_cut:, x_lo:x_hi] = 0
    ys, xs = np.where(diff >= 15)
    if xs.size == 0:
        return small, [0, 0, 0, 0], fw, fh, 0.0
    true_ratio = float(xs.size) / float((gh - 1) * gw)
    sx = fw / float(gw)
    sy = fh / float(gh)
    rx = max(0, int(math.floor(int(xs.min()) * sx)))
    ry = max(0, int(math.floor(int(ys.min()) * sy)))
    rw = min(fw - rx, max(1, int(math.ceil((int(xs.max()) - int(xs.min()) + 1) * sx))))
    rh = min(fh - ry, max(1, int(math.ceil((int(ys.max()) - int(ys.min()) + 1) * sy))))
    return small, [rx, ry, rw, rh], fw, fh, true_ratio


class SessionScreenManager:
    """管理单个会话的屏幕帧缓存、新鲜截屏拉取与主动巡屏调度。"""

    def __init__(
        self,
        session: Any,
        *,
        platform_getter: Callable[[], str] | None = None,
        fresh_frame_timeout_s: float = _DEFAULT_FRESH_FRAME_TIMEOUT_S,
    ) -> None:
        self._session = session
        self._platform_getter = platform_getter or (lambda: sys.platform)
        self._fresh_frame_timeout_s = fresh_frame_timeout_s

        self.latest_app_frame: ScreenFrame | None = None
        self.latest_app_seq: int = 0
        self.last_app_frame_at: float = 0.0
        self.app_frames_by_seq: dict[int, ScreenFrame] = {}
        self.fresh_frame_futures: dict[str, asyncio.Future[ScreenFrame | None]] = {}
        self.local_watch_seq: int = 0
        self.local_watch_prev_gray: np.ndarray | None = None
        self.frame_ready = asyncio.Event()

        self.last_watch_at: float = 0.0
        self.consecutive_watch_noops: int = 0
        self.last_bg_archive_at: float = 0.0
        self.last_live_frame_push_at: float = 0.0
        self.watch_paused_by_escape: bool = False

    def handle_frame_bytes(self, seq: int, payload: bytes) -> None:
        """解析客户端上传的 JPEG 视频帧（kind=1）并更新按序号缓存。"""
        # 操控 Android 设备时忽略宿主机桌面推流
        if self._session._resolved_target() == "android":
            return
        try:
            with Image.open(BytesIO(payload)) as im:
                w, h = im.size
        except Exception:
            return
        frame = ScreenFrame(jpeg_bytes=payload, width=w, height=h, seq=seq)
        self.app_frames_by_seq[seq] = frame
        if len(self.app_frames_by_seq) > _MAX_CACHED_FRAMES:
            for old_seq in sorted(self.app_frames_by_seq)[:-_MAX_CACHED_FRAMES]:
                self.app_frames_by_seq.pop(old_seq, None)
        if seq >= self.latest_app_seq:
            self.latest_app_seq = seq
            self.latest_app_frame = frame
            self.last_app_frame_at = time.monotonic()
        self.frame_ready.set()

    def resolve_frame_for_meta(self, seq: Any) -> ScreenFrame | None:
        """按 `media.frame.meta` 携带的精确整数 `seq` 绑定对应帧，未传 `seq` 时回退到最新帧。"""
        if type(seq) is int:
            return self.app_frames_by_seq.get(seq)
        return self.latest_app_frame

    def handle_frame_result(self, data: dict[str, Any]) -> None:
        """处理客户端返回的 `media.frame.result` 并唤醒对应按需截屏 Future。"""
        req_id = data.get("request_id")
        fut = self.fresh_frame_futures.get(req_id) if isinstance(req_id, str) else None
        if fut is not None and not fut.done():
            seq_num = data.get("seq")
            frame: ScreenFrame | None = None
            if data.get("ok") is True and isinstance(seq_num, int):
                frame = self.app_frames_by_seq.pop(seq_num, None)
                if frame is None and self.latest_app_seq == seq_num:
                    frame = self.latest_app_frame
            fut.set_result(frame)

    def cancel_pending_frame_futures(self) -> None:
        """断开连接时将所有等待中的新鲜截屏 Future 置为 `None` 并清空。"""
        for fut in self.fresh_frame_futures.values():
            if not fut.done():
                fut.set_result(None)
        self.fresh_frame_futures.clear()

    def provide_latest_frame(self, seq: int) -> ScreenFrame:
        """为运行时提供当前最新截图；优先用客户端推流，其次本机采集，最后返回占位帧。"""
        max_edge = max(640, self._session.runtime.cfg.agent.watch_max_edge)
        quality = getattr(self._session.runtime.cfg.agent, "jpeg_quality", 48)
        target = self._session._resolved_target()
        if target != "android" and self.latest_app_frame is not None:
            f = SkyDiveRuntime._downscale_frame(self.latest_app_frame, max_edge)
            return ScreenFrame(
                jpeg_bytes=f.jpeg_bytes,
                width=f.width,
                height=f.height,
                seq=seq,
                ts=f.ts,
                mime_type=f.mime_type,
            )
        platform_name = self._platform_getter()
        can_local = (
            (target == "android")
            or (target == "macos" and platform_name == "darwin")
            or (target == "windows" and platform_name == "win32")
            or (target == "linux" and platform_name.startswith("linux"))
        )
        if can_local and not self._session.runtime.cfg.agent.dry_run:
            try:
                return self._session._capture_local_target(
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
            except Exception as exc:
                print(f"[SCREEN] Local {target} capture fallback failed: {exc}", flush=True)
        # 客户端帧与本机采集均不可用时，生成空白占位 JPEG 保障链路不中断
        im = Image.new("RGB", (896, 560), (24, 28, 36))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=60)
        return ScreenFrame(jpeg_bytes=buf.getvalue(), width=896, height=560, seq=seq)

    async def capture_fresh_frame(self, seq: int) -> ScreenFrame | None:
        """主动向客户端或 Android ADB 拉取一张动作后新鲜截图。"""
        if self._session.runtime.cfg.agent.dry_run:
            return None
        t_cf0 = time.perf_counter()
        if self._session._resolved_target() == "android":
            max_edge = max(640, self._session.runtime.cfg.agent.watch_max_edge)
            quality = getattr(self._session.runtime.cfg.agent, "jpeg_quality", 55)
            try:
                res_android = await asyncio.to_thread(
                    self._session._capture_local_target,
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
                confirm_ms = round((time.perf_counter() - t_cf0) * 1000.0, 1)
                await self._session.emit(
                    "frame.confirmed",
                    request_id="adb_pull",
                    seq=res_android.seq,
                    ok=True,
                    confirm_frame_ms=confirm_ms,
                )
                return res_android
            except Exception as exc:
                print(f"[SCREEN] Android fresh post-action capture failed: {exc}", flush=True)
                await self._session.emit(
                    "frame.confirmed",
                    request_id="adb_pull",
                    seq=seq,
                    ok=False,
                    confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
                )
                return None

        if "fresh_frame" not in self._session.client_capabilities:
            return None
        loop = asyncio.get_running_loop()
        req_id = "fr_" + uuid.uuid4().hex[:16]
        fut: asyncio.Future[ScreenFrame | None] = loop.create_future()
        self.fresh_frame_futures[req_id] = fut
        try:
            await self._session.emit("media.frame.request", request_id=req_id)
            fresh = await asyncio.wait_for(fut, timeout=self._fresh_frame_timeout_s)
            await self._session.emit(
                "frame.confirmed",
                request_id=req_id,
                seq=fresh.seq if fresh is not None else seq,
                ok=fresh is not None,
                confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
            )
            return fresh
        except TimeoutError:
            print("[SCREEN] On-demand fresh frame request timed out; falling back", flush=True)
            await self._session.emit(
                "frame.confirmed",
                request_id=req_id,
                seq=seq,
                ok=False,
                confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
            )
            return None
        except Exception as exc:
            print(f"[SCREEN] On-demand fresh frame request failed: {exc}", flush=True)
            return None
        finally:
            self.fresh_frame_futures.pop(req_id, None)

    async def maybe_trigger_screen_watch(
        self,
        meta: dict[str, Any],
        *,
        frame_override: ScreenFrame | None = None,
    ) -> None:
        """统一视觉变化触发器：活跃任务时实时喂入最新帧，空闲时按退避策略巡屏或静默归档。"""
        ag = self._session.runtime.cfg.agent
        watch_frame = frame_override or self.latest_app_frame
        if watch_frame is None:
            return

        explicit_ratio = meta.get("change_ratio")
        if isinstance(explicit_ratio, (int, float)):
            ratio = max(0.0, min(1.0, float(explicit_ratio)))
            if ratio <= 0.0:
                return
        else:
            changed_rect = meta.get("changed_rect")
            if not (isinstance(changed_rect, list) and len(changed_rect) == 4):
                return
            w = int(meta.get("width") or watch_frame.width or 0)
            h = int(meta.get("height") or watch_frame.height or 0)
            if w <= 0 or h <= 0:
                return
            cw, ch = max(0, int(changed_rect[2])), max(0, int(changed_rect[3]))
            ratio = (cw * ch) / float(w * h)
        now = time.monotonic()

        # 活跃任务阶段：高频（~6.5 FPS）将变化帧送入等待唤醒与后台帧归档，不受空闲节流限制
        if not self._session.runtime.is_idle:
            if ratio < ag.active_stream_min_change_ratio:
                return
            if (now - self.last_live_frame_push_at) < ag.active_stream_min_interval_s:
                return
            self.last_live_frame_push_at = now
            self._session.runtime.push_live_stream_update(frame=watch_frame, change_ratio=ratio)
            return

        # 空闲巡屏阶段：仅在 Live 开启且未被 Esc 暂停时工作
        if not ag.proactive_screen_watch or not self._session.live_on or self.watch_paused_by_escape:
            return

        # 自适应空闲退避：连续多次 noop 后切换为零模型调用的静默 HistoryStore 归档，防止上下文膨胀
        if self.consecutive_watch_noops >= 6:
            if ratio >= 0.18 and (now - self.last_bg_archive_at) >= 5.0:
                self.last_bg_archive_at = now
                compact = SkyDiveRuntime._downscale_frame(watch_frame, ag.watch_max_edge)
                self._session.runtime._frame_seq += 1
                archived = ScreenFrame(
                    jpeg_bytes=compact.jpeg_bytes,
                    width=compact.width,
                    height=compact.height,
                    seq=self._session.runtime._frame_seq,
                    ts=compact.ts,
                    mime_type=compact.mime_type,
                )
                try:
                    await asyncio.to_thread(
                        self._session.runtime.history.save_frame,
                        archived,
                        label="background_observe",
                    )
                except OSError as exc:
                    # 后台静默归档为尽力而为操作，磁盘异常不可拖垮语音与控制链路
                    print(f"[WATCH] Could not archive background frame: {type(exc).__name__}", flush=True)
                    return
                self._session.runtime._latest_frame = archived
            return

        eff_min_ratio = (
            max(ag.watch_min_change_ratio, 0.15)
            if self.consecutive_watch_noops >= 3
            else ag.watch_min_change_ratio
        )
        eff_min_interval = (
            max(ag.watch_min_interval_s, 6.0)
            if self.consecutive_watch_noops >= 3
            else ag.watch_min_interval_s
        )
        if ratio < eff_min_ratio or (now - self.last_watch_at) < eff_min_interval:
            return

        # 用户正在讲话或有 ASR 在途时避免与中句增量帧重复触发
        if self._session.runtime.vad.in_speech or self._session._asr_in_flight > 0:
            return

        last_done = self._session.runtime.last_action_finished_at
        if last_done > 0 and (now - last_done) < ag.watch_post_action_cooldown_s:
            return

        seq_num = int(meta.get("seq") or self.latest_app_seq)
        self.last_watch_at = now
        print(f"[WATCH] Screen changed {ratio * 100:.1f}% (seq={seq_num}) -> fast check", flush=True)
        await self._session.runtime.submit_screen_watch(watch_frame, change_ratio=ratio, wait=False)

    async def local_screen_watch_loop(self) -> None:
        """客户端视频推流缺失时的本地轮询兜底循环，持续驱动画面变化检测。"""
        max_edge = max(640, self._session.runtime.cfg.agent.watch_max_edge)
        quality = getattr(self._session.runtime.cfg.agent, "jpeg_quality", 55)
        while True:
            await asyncio.sleep(0.65)
            if not self._session.live_on or self._session.mode == "dry-run" or self._session.runtime.cfg.agent.dry_run:
                continue
            if not self._session.runtime.is_idle and not getattr(self._session.runtime, "_waiting_for_stream", False):
                continue
            # 客户端推流活跃时保持零 CPU 休眠
            if self.last_app_frame_at > 0 and (time.monotonic() - self.last_app_frame_at) < 2.2:
                self.local_watch_prev_gray = None
                continue
            try:
                self.local_watch_seq += 1
                seq = self.local_watch_seq
                frame = await asyncio.to_thread(
                    self._session._capture_local_target,
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
                gray, rect, fw, fh, true_ratio = await asyncio.to_thread(
                    estimate_frame_diff_rect,
                    self.local_watch_prev_gray,
                    frame.jpeg_bytes,
                )
                self.local_watch_prev_gray = gray
                if true_ratio > 0.0:
                    await self._session._maybe_trigger_screen_watch(
                        {"seq": seq, "width": fw, "height": fh, "changed_rect": rect, "change_ratio": true_ratio},
                        frame_override=frame,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(1.0)


__all__ = ["SessionScreenManager", "estimate_frame_diff_rect"]
