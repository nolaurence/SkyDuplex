"""Pure visual frame processing helpers for SkyDiveRuntime.

Covers coordinate-ruler drawing, post-action pointer pinpoint + overlay ink mirroring,
frame downscaling, temporal motion-sequence sampling, and visual diff ratio computation.
Keeping these stateless helpers separate from `runtime.py` makes them independently
testable and keeps the async execution loop focused on orchestration.
"""
from __future__ import annotations

import io
import math

from PIL import Image, ImageDraw

from ..actions.executor import _catmull_rom_smooth
from ..types import ActionResult, ScreenFrame


def format_resolution_note(frame: ScreenFrame | None, *, coord_space: str = "pixel") -> str:
    """Format the screenshot resolution & coordinate-system hint appended to fast prompts."""
    if frame is None:
        return ""
    if (coord_space or "pixel").strip().lower() == "pixel":
        return (
            f"Screenshot resolution: {frame.width}x{frame.height} pixels "
            f"(X in 0..{frame.width}, Y in 0..{frame.height}).\n"
        )
    return (
        f"Screenshot resolution: {frame.width}x{frame.height}. "
        "Coordinates: normalized 0..1000 (0,0 = top-left; 1000,1000 = bottom-right).\n"
    )


def draw_coord_ruler_on_image(im: Image.Image) -> None:
    """Draw subtle 100..900 edge-only coordinate ticks on top (X) & right (Y) borders.

    Gives Vision LLMs exact 100-unit visual anchors on 16:9 screens without cluttering
    the interior UI, left sidebars, top-left controls, or bottom taskbar.
    """
    w, h = im.size
    if w < 640 or h < 360:
        return
    draw = ImageDraw.Draw(im)
    # Top edge X-axis ticks (100..900)
    for val in range(100, 1000, 100):
        tx = int(round((val / 1000.0) * (w - 1)))
        draw.line((tx, 0, tx, 7), fill=(255, 224, 64), width=1)
        lbl = str(val)
        bx0 = max(1, tx - 10)
        bx1 = min(w - 2, bx0 + 21)
        draw.rectangle((bx0, 8, bx1, 19), fill=(12, 16, 24))
        draw.text((bx0 + 2, 9), lbl, fill=(255, 232, 110))
    # Right edge Y-axis ticks (100..900)
    for val in range(100, 1000, 100):
        ty = int(round((val / 1000.0) * (h - 1)))
        draw.line((w - 8, ty, w - 1, ty), fill=(255, 224, 64), width=1)
        lbl = str(val)
        by0 = max(21, ty - 5)
        by1 = min(h - 2, by0 + 11)
        draw.rectangle((w - 30, by0, w - 9, by1), fill=(12, 16, 24))
        draw.text((w - 28, by0 + 1), lbl, fill=(255, 232, 110))


def annotate_coord_ruler(
    frame: ScreenFrame | None,
    *,
    coord_space: str = "1000",
    jpeg_quality: int = 65,
) -> ScreenFrame | None:
    """Return a copy of `frame` with 100..900 edge ruler ticks (no-op in pixel mode or small frames)."""
    if frame is None or (coord_space or "pixel").strip().lower() == "pixel":
        return frame
    if frame.width < 640 or frame.height < 360:
        return frame
    try:
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as raw_im:
            im = raw_im.convert("RGB")
            draw_coord_ruler_on_image(im)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=max(45, min(90, int(jpeg_quality))))
            return ScreenFrame(
                jpeg_bytes=buf.getvalue(),
                width=im.width,
                height=im.height,
                seq=frame.seq,
                ts=frame.ts,
                mime_type="image/jpeg",
            )
    except Exception:
        return frame


def annotate_pointer_marker(
    frame: ScreenFrame | None,
    step_results: list[ActionResult],
    *,
    coord_space: str = "pixel",
    draw_coord_ruler: bool = False,
    jpeg_quality: int = 65,
) -> tuple[ScreenFrame | None, tuple[int, int] | None]:
    """Draw a compact surgical red pinpoint dot at the last pointer target and mirror desktop overlay ink strokes
    so closed-loop verification sees exact click landing accuracy without covering adjacent buttons."""
    if frame is None:
        return None, None
    pt: tuple[int, int] | None = None
    for r in reversed(step_results):
        v = r.command.verb.lower()
        a = r.command.args
        if v in ("click", "double_click", "right_click", "move", "scroll") and "x" in a and "y" in a:
            pt = (int(a["x"]), int(a["y"]))
            break
        if v == "drag" and "x2" in a and "y2" in a:
            pt = (int(a["x2"]), int(a["y2"]))
            break
    ink_cmds = [r.command for r in step_results if r.ok and r.command.verb.lower() in ("circle", "ellipse", "stroke")]
    want_ruler = (
        draw_coord_ruler
        and (coord_space or "pixel").strip().lower() != "pixel"
        and frame.width >= 640
        and frame.height >= 360
    )
    if pt is None and not ink_cmds and not want_ruler:
        return frame, None
    try:
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as raw_im:
            im = raw_im.convert("RGB")
            w, h = im.size
            if want_ruler:
                draw_coord_ruler_on_image(im)
            draw = ImageDraw.Draw(im)

            def _map_xy(x: float, y: float) -> tuple[float, float]:
                if coord_space == "pixel":
                    return (max(0.0, min(float(w - 1), float(x))), max(0.0, min(float(h - 1), float(y))))
                return (
                    max(0.0, min(1000.0, float(x))) / 1000.0 * max(1, w - 1),
                    max(0.0, min(1000.0, float(y))) / 1000.0 * max(1, h - 1),
                )

            for cmd in ink_cmds:
                cv = cmd.verb.lower()
                ca = cmd.args
                if cv == "circle":
                    cx_f, cy_f = _map_xy(float(ca["cx"]), float(ca["cy"]))
                    rx_f, _ = _map_xy(float(ca["cx"]) + float(ca["r"]), float(ca["cy"]))
                    rad_f = max(2.0, abs(rx_f - cx_f))
                    segs = max(16, min(72, int(ca.get("segments", 36))))
                    pts = [
                        (
                            cx_f + rad_f * math.cos(2.0 * math.pi * i / segs),
                            cy_f + rad_f * math.sin(2.0 * math.pi * i / segs),
                        )
                        for i in range(segs + 1)
                    ]
                    draw.line(pts, fill=(252, 199, 46), width=5)
                elif cv == "ellipse":
                    cx_f, cy_f = _map_xy(float(ca["cx"]), float(ca["cy"]))
                    rx_f, _ = _map_xy(float(ca["cx"]) + float(ca["rx"]), float(ca["cy"]))
                    _, ry_f = _map_xy(float(ca["cx"]), float(ca["cy"]) + float(ca["ry"]))
                    rx_v, ry_v = max(2.0, abs(rx_f - cx_f)), max(2.0, abs(ry_f - cy_f))
                    ang = math.radians(float(ca.get("angle", 0.0)))
                    cs, sn = math.cos(ang), math.sin(ang)
                    segs = max(16, min(72, int(ca.get("segments", 36))))
                    pts = []
                    for i in range(segs + 1):
                        th = 2.0 * math.pi * i / segs
                        lx, ly = rx_v * math.cos(th), ry_v * math.sin(th)
                        pts.append((cx_f + lx * cs - ly * sn, cy_f + lx * sn + ly * cs))
                    col = (46, 209, 122) if (cy_f > h * 0.56 and max(rx_v, ry_v) < min(w, h) * 0.11) else (245, 76, 138)
                    draw.line(pts, fill=col, width=5)
                elif cv == "stroke":
                    raw_pts = [_map_xy(float(p[0]), float(p[1])) for p in (ca.get("points") or []) if len(p) >= 2]
                    smooth = _catmull_rom_smooth(raw_pts)
                    if len(smooth) >= 2:
                        dx = abs(raw_pts[-1][0] - raw_pts[0][0])
                        dy = raw_pts[-1][1] - raw_pts[0][1]
                        col = (46, 209, 122) if dy > max(40.0, dx * 1.1) else (56, 189, 248)
                        draw.line(smooth, fill=col, width=5)

            if pt is not None:
                cx_i, cy_i = int(round(_map_xy(pt[0], pt[1])[0])), int(round(_map_xy(pt[0], pt[1])[1]))
                ring_r = 6
                tick_in = 4
                tick_out = 10
                draw.ellipse(
                    (cx_i - ring_r - 1, cy_i - ring_r - 1, cx_i + ring_r + 1, cy_i + ring_r + 1),
                    outline=(255, 255, 255),
                    width=1,
                )
                draw.ellipse(
                    (cx_i - ring_r, cy_i - ring_r, cx_i + ring_r, cy_i + ring_r),
                    outline=(255, 32, 32),
                    width=1,
                )
                draw.line((cx_i - tick_out, cy_i, cx_i - tick_in, cy_i), fill=(255, 32, 32), width=1)
                draw.line((cx_i + tick_in, cy_i, cx_i + tick_out, cy_i), fill=(255, 32, 32), width=1)
                draw.line((cx_i, cy_i - tick_out, cx_i, cy_i - tick_in), fill=(255, 32, 32), width=1)
                draw.line((cx_i, cy_i + tick_in, cx_i, cy_i + tick_out), fill=(255, 32, 32), width=1)
                draw.ellipse((cx_i - 3, cy_i - 3, cx_i + 3, cy_i + 3), fill=(255, 255, 255))
                draw.ellipse((cx_i - 2, cy_i - 2, cx_i + 2, cy_i + 2), fill=(255, 24, 24))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=max(45, min(90, int(jpeg_quality))))
            return ScreenFrame(
                jpeg_bytes=buf.getvalue(),
                width=w,
                height=h,
                seq=frame.seq,
                ts=frame.ts,
                mime_type="image/jpeg",
            ), pt
    except Exception:
        return frame, pt


def downscale_frame(frame: ScreenFrame, max_edge: int, jpeg_quality: int = 65) -> ScreenFrame:
    """Downscale a ScreenFrame so `max(width, height) <= max_edge`, preserving metadata."""
    if max_edge <= 0 or max(frame.width, frame.height) <= max_edge:
        return frame
    try:
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
            im = im.convert("RGB")
            w, h = im.size
            if max(w, h) <= max_edge:
                return frame
            scale = max_edge / float(max(w, h))
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=jpeg_quality)
            return ScreenFrame(
                jpeg_bytes=buf.getvalue(),
                width=im.width,
                height=im.height,
                seq=frame.seq,
                ts=frame.ts,
                mime_type="image/jpeg",
            )
    except Exception:
        return frame


def sample_motion_frames(
    frames: list[ScreenFrame],
    max_frames: int = 5,
) -> tuple[ScreenFrame | None, list[ScreenFrame]]:
    """Select up to `max_frames` chronological frames (`primary`, `extras`) for temporal motion grounding.

    Intermediate trajectory frames are compacted to 640px max-edge to minimize token overhead while
    keeping the final live frame at full resolution for exact pixel coordinate grounding.
    """
    if not frames:
        return None, []
    if len(frames) == 1 or max_frames <= 1:
        return frames[-1], []
    if len(frames) <= max_frames:
        picked = list(frames)
    else:
        indices = [round(i * (len(frames) - 1) / (max_frames - 1)) for i in range(max_frames)]
        seen: set[int] = set()
        picked = []
        for idx in indices:
            if idx not in seen:
                seen.add(idx)
                picked.append(frames[idx])
    compacted: list[ScreenFrame] = []
    for fr in picked[:-1]:
        c = downscale_frame(fr, 640, jpeg_quality=50)
        compacted.append(
            ScreenFrame(
                jpeg_bytes=c.jpeg_bytes,
                width=c.width,
                height=c.height,
                seq=fr.seq,
                ts=fr.ts,
                mime_type=c.mime_type,
                saved_path=fr.saved_path,
            )
        )
    compacted.append(picked[-1])
    return compacted[0], compacted[1:]


def visual_diff_ratio(prev_jpg: bytes | None, curr_jpg: bytes) -> float:
    """True changed-tile fraction (0.0..1.0) masking top menu bar & bottom Floating Bar."""
    if prev_jpg is None:
        return 1.0
    if prev_jpg == curr_jpg:
        return 0.0
    try:
        import numpy as np

        with Image.open(io.BytesIO(prev_jpg)) as im_a, Image.open(io.BytesIO(curr_jpg)) as im_b:
            a = np.asarray(im_a.convert("L").resize((64, 36), Image.Resampling.BILINEAR), dtype=np.int16)
            b = np.asarray(im_b.convert("L").resize((64, 36), Image.Resampling.BILINEAR), dtype=np.int16)
        diff = np.abs(a - b)
        diff[0, :] = 0  # mask menu-bar clock / network meter
        diff[int(36 * 0.76) :, int(64 * 0.22) : int(64 * 0.78)] = 0  # mask floating bar
        return float(np.count_nonzero(diff >= 15)) / float(35 * 64)
    except Exception:
        return 1.0
