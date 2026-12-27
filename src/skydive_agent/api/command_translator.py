"""协议指令翻译与客户端坐标映射模块。

职责：
  - 将大脑侧解析出的 `ActionCommand` 翻译为 MiniSkydive 客户端线协议语法；
  - 统一处理 0..1000 归一化坐标与 `pixel` 缩放帧坐标到目标截图分辨率的映射；
  - 对仅需大脑侧本地处理的动词（如 `open_app`/`say`/`noop`）返回 `(None, None)`。
"""
from __future__ import annotations

import json
from typing import Any

from ..agent.runtime import _OVERLAY_VERBS
from ..types import ActionCommand, ScreenFrame
from .overlay_ink import frame_size, pixel_coord

# 仅在服务端本地消化、无需下发到客户端线协议执行的动词集合
BRAIN_LOCAL_VERBS: frozenset[str] = frozenset({"open_app", "open_url", "say", "noop", "escalate"})


def translate_command_to_skydive(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    *,
    display_id: int = 0,
    coord_space: str = "normalized",
    model_frame: ScreenFrame | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """将 `ActionCommand` 翻译为 MiniSkydive 客户端 CommandParser 线协议格式。

    返回 `(wire_line, target_dict)`；若动词仅应在服务端本地处理（如 `open_app`/`noop`），
    则返回 `(None, None)`。
    """
    verb = cmd.verb.lower()
    args = cmd.args
    w, h = frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else w
    src_h = model_frame.height if model_frame and model_frame.height > 0 else h

    def _px(nx: Any, ny: Any) -> tuple[int, int]:
        if coord_space == "pixel":
            sx = float(nx) * (w / float(src_w)) if src_w != w else float(nx)
            sy = float(ny) * (h / float(src_h)) if src_h != h else float(ny)
            return max(0, min(w - 1, int(round(sx)))), max(0, min(h - 1, int(round(sy))))
        return pixel_coord(float(nx), w, coord_space), pixel_coord(float(ny), h, coord_space)

    if verb in _OVERLAY_VERBS:
        parts = [verb]
        if verb in ("pen", "marker"):
            parts.extend(f"{x} {y}" for x, y in (_px(*point) for point in args["points"]))
        if verb == "label":
            x, y = _px(args["x"], args["y"])
            parts.append(f"{x} {y}")
        if verb in ("caption", "label"):
            parts.append(json.dumps(args["text"], ensure_ascii=False))
        if "color" in args:
            parts.append(f"color={args['color']}")
        if "width" in args:
            parts.append(f"width={args['width']:g}")
        if verb == "label":
            parts.append("bg=on" if args.get("bg", True) else "bg=off")
        if "ttl" in args:
            parts.append(f"ttl={args['ttl']}")
        return " ".join(parts), None

    if verb == "move":
        px, py = _px(args["x"], args["y"])
        return f"move {px} {py}", {"x": px, "y": py, "display": display_id}
    if verb == "click":
        px, py = _px(args["x"], args["y"])
        btn = str(args.get("button", "left")).lower()
        line = f"click {px} {py}" if btn == "left" else f"click {px} {py} {btn}"
        return line, {"x": px, "y": py, "display": display_id}
    if verb == "double_click":
        px, py = _px(args["x"], args["y"])
        return f"double {px} {py}", {"x": px, "y": py, "display": display_id}
    if verb == "right_click":
        px, py = _px(args["x"], args["y"])
        return f"click {px} {py} right", {"x": px, "y": py, "display": display_id}
    if verb == "drag":
        x1, y1 = _px(args["x1"], args["y1"])
        x2, y2 = _px(args["x2"], args["y2"])
        return f"drag {x1} {y1} {x2} {y2}", {"x": x1, "y": y1, "display": display_id}
    if verb == "scroll":
        px, py = _px(args["x"], args["y"])
        dx = int(args.get("dx", 0))
        dy = int(args.get("dy", 0))
        return f"scroll {px} {py} {dx} {dy}", {"x": px, "y": py, "display": display_id}
    if verb == "type":
        text = str(args.get("text", ""))
        if not text:
            return None, None
        return f"type {json.dumps(text, ensure_ascii=False)}", None
    if verb in ("press", "hotkey"):
        keys = [str(k).strip().lower() for k in args.get("keys", []) if str(k).strip()]
        if not keys:
            return None, None
        return f"press {'+'.join(keys)}", None
    if verb == "wait":
        ms = max(0, min(10_000, int(args.get("ms", 200))))
        return f"wait {ms}", None
    if verb == "done":
        text = str(args.get("text", ""))
        return f"done {json.dumps(text, ensure_ascii=False)}", None
    if verb in BRAIN_LOCAL_VERBS:
        return None, None
    return None, None


__all__ = ["BRAIN_LOCAL_VERBS", "translate_command_to_skydive"]
