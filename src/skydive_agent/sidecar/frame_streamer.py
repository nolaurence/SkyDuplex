"""Sidecar background low-FPS diff-gated screen frame streaming loop."""
from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

from ..agent.runtime import SkyDiveRuntime


async def run_sidecar_frame_stream_loop(session: Any) -> None:
    """Forward low-FPS (~1 FPS or change-triggered) JPEG frames directly at 640px for Omni."""
    from .engine import is_likely_blank_screen_frame
    try:
        while not session._closed and session._frame_stream_enabled:
            interval = 1.0 / max(0.2, session._frame_fps)
            try:
                session._stream_seq += 1
                frame = await asyncio.to_thread(
                    session._provide_frame, session._stream_seq, max_edge=640, jpeg_quality=55
                )
                if (
                    not session._blank_frame_warned
                    and not callable(session._frame_capturer)
                    and await asyncio.to_thread(is_likely_blank_screen_frame, frame.jpeg_bytes)
                ):
                    session._blank_frame_warned = True
                    print(
                        "[SCREEN] 检测到纯色空白截屏（大概率缺少屏幕录制权限），请检查系统隐私设置并重启终端。",
                        flush=True,
                    )
                ratio = await asyncio.to_thread(
                    SkyDiveRuntime._visual_diff_ratio,
                    session._last_pushed_frame_bytes,
                    frame.jpeg_bytes,
                )
                if session._last_pushed_frame_bytes is None or ratio >= 0.035:
                    session._last_pushed_frame_bytes = frame.jpeg_bytes
                    compact = (
                        frame
                        if max(frame.width, frame.height) <= 640
                        else await asyncio.to_thread(
                            SkyDiveRuntime._downscale_frame, frame, 640, jpeg_quality=55
                        )
                    )
                    await session.send_json(
                        {
                            "type": "screen_frame",
                            "seq": frame.seq,
                            "width": compact.width,
                            "height": compact.height,
                            "mimeType": compact.mime_type,
                            "data": base64.b64encode(compact.jpeg_bytes).decode("ascii"),
                            "changeRatio": round(ratio, 4),
                            "activeApp": session._refresh_active_app() or None,
                            "timestamp": int(time.time() * 1000),
                        }
                    )
            except Exception:
                pass
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        raise
