"""屏幕覆盖层标注、几何绘图墨迹与坐标映射工具模块。

职责：
  - 提供帧尺寸规范化与归一化/像素坐标双向缩放辅助函数；
  - 构建覆盖层视觉命令（`pen`/`marker`/`label`/`caption`/`clear`）的 `ink.draw` 负载；
  - 将几何绘图原语（`circle`/`ellipse`/`stroke`）转换为经 Catmull-Rom 平滑后的像素折线与语义笔刷色板。
"""
from __future__ import annotations

import math
from typing import Any

from ..actions.executor import _catmull_rom_smooth
from ..types import ActionCommand, ScreenFrame

# 默认参考画布尺寸（未收到客户端视频帧时的兜底分辨率）
DEFAULT_FRAME_WIDTH = 1470
DEFAULT_FRAME_HEIGHT = 956

# 实时几何墨迹覆盖层的默认样式参数与语义笔刷色板
INK_STROKE_TTL_MS = 14000
INK_STROKE_WIDTH = 4.8
STROKE_COLOR_CIRCLE = "gold"
STROKE_COLOR_PETAL = "rose"
STROKE_COLOR_LEAF_OR_STEM = "emerald"
STROKE_COLOR_DEFAULT = "sky"


def frame_size(frame: ScreenFrame | None) -> tuple[int, int]:
    """返回有效帧宽高；帧缺失或宽高非法时回退到默认画布尺寸。"""
    return (
        frame.width if frame and frame.width > 0 else DEFAULT_FRAME_WIDTH,
        frame.height if frame and frame.height > 0 else DEFAULT_FRAME_HEIGHT,
    )


def pixel_coord(value: float, size: int, coord_space: str) -> int:
    """将单轴坐标（`pixel` 或 0..1000 归一化空间）映射到 `[0, size - 1]` 整数像素。"""
    px = value if coord_space == "pixel" else value / 1000.0 * (size - 1)
    return max(0, min(size - 1, round(px)))


def scale_axis_coord(value: float, dst_size: int, src_size: int, coord_space: str) -> int:
    """将模型坐标系下的单轴坐标按比例缩放到目标采集帧像素坐标。"""
    if coord_space == "pixel" and src_size != dst_size:
        return pixel_coord(float(value) * (dst_size / float(src_size)), dst_size, "pixel")
    return pixel_coord(float(value), dst_size, coord_space)


def normalize_axis_coord(value: float, src_size: int, coord_space: str) -> float:
    """将单轴坐标转换为 `[0.0, 1.0]` 单位比例坐标，供无采集映射的客户端使用。"""
    denom = src_size if coord_space == "pixel" else 1000.0
    return min(1.0, max(0.0, float(value) / denom))


def build_ink_payload(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    coord_space: str,
    model_frame: ScreenFrame | None = None,
) -> dict[str, Any]:
    """构建覆盖层 `ink.draw` 事件负载，同时携带截图绝对像素与 0..1 归一化坐标。"""
    shape, args = cmd.verb.lower(), cmd.args
    params: dict[str, Any] = {}
    payload: dict[str, Any] = {"shape": shape, "params": params}
    if "color" in args:
        payload["color"] = args["color"]
    if "ttl" in args:
        payload["ttl_ms"] = int(args["ttl"])
    if shape in ("caption", "label"):
        params["text"] = args["text"]
    if shape in ("clear", "caption"):
        return payload

    w, h = frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else w
    src_h = model_frame.height if model_frame and model_frame.height > 0 else h
    params.update(frame_w=w, frame_h=h)

    if shape == "label":
        x, y = args["x"], args["y"]
        params.update(
            x=scale_axis_coord(x, w, src_w, coord_space),
            y=scale_axis_coord(y, h, src_h, coord_space),
            nx=normalize_axis_coord(x, src_w, coord_space),
            ny=normalize_axis_coord(y, src_h, coord_space),
            bg=args.get("bg", True),
        )
    else:
        params["points"] = [
            [
                scale_axis_coord(x, w, src_w, coord_space),
                scale_axis_coord(y, h, src_h, coord_space),
            ]
            for x, y in args["points"]
        ]
        params["norm_points"] = [
            [
                normalize_axis_coord(x, src_w, coord_space),
                normalize_axis_coord(y, src_h, coord_space),
            ]
            for x, y in args["points"]
        ]
        if "width" in args:
            params["width"] = args["width"]
    return payload


def build_ink_stroke(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    coord_space: str,
    model_frame: ScreenFrame | None = None,
) -> tuple[list[list[float]], str, int, int]:
    """将几何绘图指令（`circle`/`ellipse`/`stroke`）转为平滑像素折线与语义颜色。"""
    fw, fh = frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else fw
    src_h = model_frame.height if model_frame and model_frame.height > 0 else fh

    def _to_px(x: float, y: float) -> tuple[float, float]:
        if coord_space == "pixel":
            sx = float(x) * (fw / float(src_w)) if src_w != fw else float(x)
            sy = float(y) * (fh / float(src_h)) if src_h != fh else float(y)
            return (max(0.0, min(float(fw), sx)), max(0.0, min(float(fh), sy)))
        return (
            max(0.0, min(1000.0, float(x))) / 1000.0 * fw,
            max(0.0, min(1000.0, float(y))) / 1000.0 * fh,
        )

    verb = cmd.verb.lower()
    args = cmd.args
    if verb == "circle":
        cx, cy = _to_px(float(args["cx"]), float(args["cy"]))
        rx_pt, _ = _to_px(float(args["cx"]) + float(args["r"]), float(args["cy"]))
        radius = max(2.0, abs(rx_pt - cx))
        segs = max(16, min(72, int(args.get("segments", 36))))
        pts = [
            [
                round(cx + radius * math.cos(2.0 * math.pi * i / segs), 1),
                round(cy + radius * math.sin(2.0 * math.pi * i / segs), 1),
            ]
            for i in range(segs + 1)
        ]
        return pts, STROKE_COLOR_CIRCLE, fw, fh

    if verb == "ellipse":
        cx, cy = _to_px(float(args["cx"]), float(args["cy"]))
        rx_pt, _ = _to_px(float(args["cx"]) + float(args["rx"]), float(args["cy"]))
        _, ry_pt = _to_px(float(args["cx"]), float(args["cy"]) + float(args["ry"]))
        rx, ry = max(2.0, abs(rx_pt - cx)), max(2.0, abs(ry_pt - cy))
        rad = math.radians(float(args.get("angle", 0.0)))
        ca, sa = math.cos(rad), math.sin(rad)
        segs = max(16, min(72, int(args.get("segments", 36))))
        pts = []
        for i in range(segs + 1):
            theta = 2.0 * math.pi * i / segs
            lx, ly = rx * math.cos(theta), ry * math.sin(theta)
            pts.append([round(cx + lx * ca - ly * sa, 1), round(cy + lx * sa + ly * ca, 1)])
        # 画布下半区的小尺寸椭圆按叶片呈现翠绿色，其余花瓣等呈现玫瑰色
        color = (
            STROKE_COLOR_LEAF_OR_STEM
            if (cy > fh * 0.56 and max(rx, ry) < min(fw, fh) * 0.11)
            else STROKE_COLOR_PETAL
        )
        return pts, color, fw, fh

    if verb == "stroke":
        raw_pts = [_to_px(float(p[0]), float(p[1])) for p in (args.get("points") or []) if len(p) >= 2]
        smooth = _catmull_rom_smooth(raw_pts)
        pts = [[round(px, 1), round(py, 1)] for px, py in smooth]
        if len(raw_pts) >= 2:
            dx = abs(raw_pts[-1][0] - raw_pts[0][0])
            dy = raw_pts[-1][1] - raw_pts[0][1]
            # 纵向向下延伸的笔触按枝干着翠绿色，其余着天蓝色
            color = STROKE_COLOR_LEAF_OR_STEM if dy > max(40.0, dx * 1.1) else STROKE_COLOR_DEFAULT
        else:
            color = STROKE_COLOR_DEFAULT
        return pts, color, fw, fh

    return [], STROKE_COLOR_DEFAULT, fw, fh


__all__ = [
    "DEFAULT_FRAME_HEIGHT",
    "DEFAULT_FRAME_WIDTH",
    "INK_STROKE_TTL_MS",
    "INK_STROKE_WIDTH",
    "STROKE_COLOR_CIRCLE",
    "STROKE_COLOR_DEFAULT",
    "STROKE_COLOR_LEAF_OR_STEM",
    "STROKE_COLOR_PETAL",
    "build_ink_payload",
    "build_ink_stroke",
    "frame_size",
    "normalize_axis_coord",
    "pixel_coord",
    "scale_axis_coord",
]
