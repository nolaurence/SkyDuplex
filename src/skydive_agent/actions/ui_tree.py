"""Lightweight cross-platform Accessibility (macOS AXUIElement) / UI Automation (Windows UIA) perception.

Captures a bounded, time-capped snapshot of visible interactive controls in the frontmost window
so Vision LLMs receive exact element coordinates alongside screenshots, while silently falling
back to screenshot-only mode on timeout, missing permissions, or unsupported platforms.
"""
from __future__ import annotations

import collections
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from ..types import ScreenFrame
from .executor import get_macos_logical_bounds, normalize_device_target
from .windows_executor import get_windows_primary_bounds

_WS_RE = re.compile(r"\s+")

# macOS AXRole -> concise normalized role name
_MACOS_INTERACTIVE_ROLES: dict[str, str] = {
    "AXButton": "button",
    "AXPopUpButton": "button",
    "AXMenuButton": "button",
    "AXLink": "link",
    "AXTextField": "textfield",
    "AXTextArea": "textfield",
    "AXSearchField": "textfield",
    "AXComboBox": "combobox",
    "AXCheckBox": "checkbox",
    "AXRadioButton": "radio",
    "AXTab": "tab",
    "AXMenuItem": "menuitem",
    "AXMenuBarItem": "menuitem",
    "AXSlider": "slider",
    "AXSwitch": "switch",
    "AXDisclosureTriangle": "toggle",
    "AXSegmentedControl": "tab",
}

# macOS container roles we descend into without emitting as interactive leaf controls
_MACOS_CONTAINER_ROLES: frozenset[str] = frozenset({
    "AXWindow",
    "AXSheet",
    "AXDrawer",
    "AXDialog",
    "AXGroup",
    "AXSplitGroup",
    "AXScrollArea",
    "AXToolbar",
    "AXTabGroup",
    "AXWebArea",
    "AXList",
    "AXOutline",
    "AXTable",
    "AXRow",
    "AXCell",
    "AXMenuBar",
    "AXMenu",
    "AXPopover",
    "AXLayoutArea",
    "AXLayoutItem",
    "AXSection",
    "AXGenericElement",
})

# Windows UIA ControlTypeName -> concise normalized role name
_WINDOWS_INTERACTIVE_ROLES: dict[str, str] = {
    "ButtonControl": "button",
    "SplitButtonControl": "button",
    "HyperlinkControl": "link",
    "EditControl": "textfield",
    "DocumentControl": "textfield",
    "ComboBoxControl": "combobox",
    "CheckBoxControl": "checkbox",
    "RadioButtonControl": "radio",
    "TabItemControl": "tab",
    "MenuItemControl": "menuitem",
    "SliderControl": "slider",
    "ListItemControl": "listitem",
    "TreeItemControl": "treeitem",
}


@dataclass(frozen=True)
class UIElementNode:
    """One visible interactive UI control in display coordinates (macOS logical pts or Windows px)."""

    role: str
    label: str
    cx: float
    cy: float
    width: float = 0.0
    height: float = 0.0
    focused: bool = False


_QUERY_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", re.IGNORECASE)
_QUERY_STOPWORDS = frozenset({
    "点击", "点一下", "打开", "输入", "帮我", "给我", "请把", "一下", "那个", "这个", "然后", "里面",
    "click", "open", "type", "the", "and", "for", "with", "into", "from", "this", "that",
})


def _extract_query_keywords(query: str) -> list[str]:
    if not query:
        return []
    out: list[str] = []
    seen: set[str] = set()
    cleaned = query.lower()
    for sw in _QUERY_STOPWORDS:
        if any("\u4e00" <= ch <= "\u9fff" for ch in sw):
            cleaned = cleaned.replace(sw, " ")
    for raw in _QUERY_TOKEN_RE.findall(cleaned):
        tok = raw.strip()
        if len(tok) < 2 or tok in _QUERY_STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
        # Also emit CJK 2-grams for long continuous Chinese phrases so partial UI labels still match
        if len(tok) > 2 and all("\u4e00" <= ch <= "\u9fff" for ch in tok):
            for i in range(len(tok) - 1):
                bg = tok[i : i + 2]
                if bg not in _QUERY_STOPWORDS and bg not in seen:
                    seen.add(bg)
                    out.append(bg)
    return out[:16]


@dataclass
class UIElementsSnapshot:
    elements: list[UIElementNode] = field(default_factory=list)
    display_bounds: tuple[float, float, float, float] = (0.0, 0.0, 1440.0, 900.0)
    active_app: str = ""
    window_title: str = ""
    elapsed_ms: float = 0.0
    truncated: bool = False

    def is_dense_enough(self, *, min_controls: int = 6) -> bool:
        """Return True when AX/UIA controls are rich enough to guide actions without forcing a screenshot."""
        if len(self.elements) < max(1, int(min_controls)):
            return False
        labeled = sum(1 for el in self.elements if (el.label or "").strip())
        return labeled >= max(3, int(min_controls) // 2)

    def has_focused_search_input(self) -> bool:
        for el in self.elements:
            if el.focused and el.role in ("textfield", "combobox"):
                return True
        return False

    def rank_for_query(self, query: str = "") -> tuple[list[UIElementNode], int]:
        """Boost controls matching task keywords (especially when a search box is focused).

        Returns `(ranked_elements, search_hits)`.
        """
        keywords = _extract_query_keywords(query)
        if not keywords or not self.elements:
            return list(self.elements), 0
        search_active = self.has_focused_search_input()
        scored: list[tuple[int, int, UIElementNode]] = []
        hits = 0
        for idx, el in enumerate(self.elements):
            lbl = (el.label or "").lower()
            match_cnt = sum(1 for kw in keywords if kw in lbl)
            if match_cnt > 0:
                hits += 1
            score = match_cnt * (20 if search_active else 10)
            if el.focused:
                score += 5
            scored.append((score, -idx, el))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored], hits

    def format_summary(
        self,
        *,
        coord_space: str = "1000",
        frame: ScreenFrame | None = None,
        max_nodes: int = 80,
        query: str = "",
    ) -> str:
        ranked, hits = self.rank_for_query(query)
        return format_ui_elements_summary(
            ranked,
            display_bounds=self.display_bounds,
            coord_space=coord_space,
            frame=frame,
            active_app=self.active_app,
            window_title=self.window_title,
            max_nodes=max_nodes,
            query=query,
            search_hits=hits,
        )


def _clean_label(raw: Any, max_len: int = 44) -> str:
    if raw is None:
        return ""
    s = _WS_RE.sub(" ", str(raw)).strip().replace('"', "'")
    if len(s) > max_len:
        return s[: max_len - 1] + "…"
    return s


def project_ui_point(
    cx: float,
    cy: float,
    *,
    display_bounds: tuple[float, float, float, float],
    coord_space: str = "1000",
    frame: ScreenFrame | None = None,
) -> tuple[int, int]:
    """Project display coordinates (`cx, cy` within `display_bounds`) into model coordinate space."""
    ox, oy, dw, dh = display_bounds
    dw = max(1.0, float(dw))
    dh = max(1.0, float(dh))
    nx = max(0.0, min(1.0, (float(cx) - float(ox)) / dw))
    ny = max(0.0, min(1.0, (float(cy) - float(oy)) / dh))

    if (coord_space or "").strip().lower() == "pixel":
        if frame is not None and frame.width > 0 and frame.height > 0:
            return (
                int(round(nx * float(frame.width))),
                int(round(ny * float(frame.height))),
            )
        return (int(round(nx * dw)), int(round(ny * dh)))

    return (int(round(nx * 1000.0)), int(round(ny * 1000.0)))


def format_ui_elements_summary(
    elements: list[UIElementNode],
    *,
    display_bounds: tuple[float, float, float, float],
    coord_space: str = "1000",
    frame: ScreenFrame | None = None,
    active_app: str = "",
    window_title: str = "",
    max_nodes: int = 80,
    query: str = "",
    search_hits: int = 0,
) -> str:
    """Format visible UI elements into a compact prompt block with coordinates in the active coord_space."""
    if not elements or max_nodes <= 0:
        return ""

    cs = (coord_space or "1000").strip().lower()
    coord_label = (
        f"pixel {frame.width}x{frame.height}"
        if cs == "pixel" and frame is not None and frame.width > 0 and frame.height > 0
        else ("pixel" if cs == "pixel" else "0..1000")
    )
    keywords = _extract_query_keywords(query)

    lines: list[str] = []
    seen: set[tuple[str, str, int, int]] = set()
    for node in elements:
        if len(lines) >= max_nodes:
            break
        px, py = project_ui_point(
            node.cx,
            node.cy,
            display_bounds=display_bounds,
            coord_space=cs,
            frame=frame,
        )
        label = _clean_label(node.label)
        dedup_key = (node.role, label.lower(), px // 4, py // 4)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        tags: list[str] = []
        if node.focused:
            tags.append("[focused]")
        if keywords and label and any(kw in label.lower() for kw in keywords):
            tags.append("[match]")
        tag_suffix = (" " + " ".join(tags)) if tags else ""
        if label:
            lines.append(f'- {node.role} "{label}" @({px},{py}){tag_suffix}')
        else:
            lines.append(f"- {node.role} @({px},{py}){tag_suffix}")

    if not lines:
        return ""

    meta_parts: list[str] = []
    if active_app:
        meta_parts.append(f"app={_clean_label(active_app, 32)}")
    if window_title and window_title != active_app:
        meta_parts.append(f'win="{_clean_label(window_title, 40)}"')
    meta_parts.append(f"coords={coord_label}")
    meta_parts.append(f"count={len(lines)}")
    if search_hits > 0:
        meta_parts.append(f"matches={search_hits}")
    header = f"Active UI elements ({', '.join(meta_parts)}):"
    return header + "\n" + "\n".join(lines) + "\n"


def _in_visible_bounds(
    x: float,
    y: float,
    w: float,
    h: float,
    bounds: tuple[float, float, float, float],
) -> tuple[bool, float, float]:
    if w <= 1.0 or h <= 1.0:
        return False, 0.0, 0.0
    ox, oy, dw, dh = bounds
    cx = x + w * 0.5
    cy = y + h * 0.5
    if cx < ox or cx > ox + dw or cy < oy or cy > oy + dh:
        return False, 0.0, 0.0
    return True, cx, cy


def _ax_attr(as_mod: Any, elem: Any, attr: str) -> Any:
    try:
        err, val = as_mod.AXUIElementCopyAttributeValue(elem, attr, None)
        if err == 0:
            return val
    except Exception:
        return None
    return None


def _ax_point_size(as_mod: Any, elem: Any) -> tuple[float, float, float, float] | None:
    pos_val = _ax_attr(as_mod, elem, "AXPosition")
    size_val = _ax_attr(as_mod, elem, "AXSize")
    if pos_val is None or size_val is None:
        return None
    try:
        ok_p, pt = as_mod.AXValueGetValue(pos_val, as_mod.kAXValueCGPointType, None)
        ok_s, sz = as_mod.AXValueGetValue(size_val, as_mod.kAXValueCGSizeType, None)
        if not (ok_p and ok_s):
            return None
        return (float(pt.x), float(pt.y), float(sz.width), float(sz.height))
    except Exception:
        return None


def _capture_macos_ui_elements(
    *,
    max_nodes: int = 80,
    timeout_ms: int = 150,
    max_depth: int = 10,
) -> UIElementsSnapshot:
    """Capture visible interactive AXUIElement nodes from the frontmost macOS window."""
    t0 = time.perf_counter()
    bounds = get_macos_logical_bounds()
    if sys.platform != "darwin" or max_nodes <= 0:
        return UIElementsSnapshot(display_bounds=bounds)

    try:
        import ApplicationServices as AS
        from AppKit import NSWorkspace
    except Exception:
        return UIElementsSnapshot(display_bounds=bounds)

    try:
        if not AS.AXIsProcessTrusted():
            return UIElementsSnapshot(display_bounds=bounds)
        front_app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if front_app is None:
            return UIElementsSnapshot(display_bounds=bounds)
        pid = int(front_app.processIdentifier())
        app_name = str(front_app.localizedName() or "")
        if pid <= 0:
            return UIElementsSnapshot(display_bounds=bounds, active_app=app_name)
    except Exception:
        return UIElementsSnapshot(display_bounds=bounds)

    deadline = t0 + max(0.01, float(timeout_ms) / 1000.0)
    app_el = AS.AXUIElementCreateApplication(pid)
    root = _ax_attr(AS, app_el, "AXFocusedWindow") or _ax_attr(AS, app_el, "AXMainWindow")
    if root is None:
        wins = _ax_attr(AS, app_el, "AXWindows")
        if wins and len(wins) > 0:
            root = wins[0]
    if root is None:
        return UIElementsSnapshot(
            display_bounds=bounds,
            active_app=app_name,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    win_title = _clean_label(_ax_attr(AS, root, "AXTitle"), 48)
    elements: list[UIElementNode] = []
    queue: collections.deque[tuple[Any, int]] = collections.deque([(root, 0)])
    visited = 0
    max_visited = max(200, max_nodes * 12)
    truncated = False

    while queue and len(elements) < max_nodes:
        if time.perf_counter() >= deadline or visited >= max_visited:
            truncated = True
            break
        node, depth = queue.popleft()
        visited += 1

        role_raw = _ax_attr(AS, node, "AXRole")
        role_str = str(role_raw or "")

        mapped_role = _MACOS_INTERACTIVE_ROLES.get(role_str)
        if mapped_role == "radio":
            subrole = str(_ax_attr(AS, node, "AXSubrole") or "")
            if "Tab" in subrole:
                mapped_role = "tab"

        if mapped_role is not None:
            enabled = _ax_attr(AS, node, "AXEnabled")
            if enabled is not False:
                rect = _ax_point_size(AS, node)
                if rect is not None:
                    rx, ry, rw, rh = rect
                    ok_vis, cx, cy = _in_visible_bounds(rx, ry, rw, rh, bounds)
                    if ok_vis:
                        label = ""
                        for attr_name in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp", "AXValue"):
                            raw_v = _ax_attr(AS, node, attr_name)
                            if isinstance(raw_v, (str, int, float)) and str(raw_v).strip():
                                label = _clean_label(raw_v)
                                if label:
                                    break
                        # Keep unnamed inputs/sliders/checkboxes, skip empty generic buttons with huge frames
                        if label or mapped_role in ("textfield", "combobox", "checkbox", "switch", "slider"):
                            is_focused = bool(_ax_attr(AS, node, "AXFocused"))
                            elements.append(
                                UIElementNode(
                                    role=mapped_role,
                                    label=label,
                                    cx=cx,
                                    cy=cy,
                                    width=rw,
                                    height=rh,
                                    focused=is_focused,
                                )
                            )

        if depth >= max_depth:
            continue
        if mapped_role is not None and role_str not in ("AXTabGroup", "AXSegmentedControl", "AXMenuBarItem"):
            continue
        if mapped_role is None and role_str and role_str not in _MACOS_CONTAINER_ROLES:
            continue

        children = _ax_attr(AS, node, "AXVisibleChildren")
        if children is None:
            children = _ax_attr(AS, node, "AXChildren")
        if children:
            for ch in children[:64]:
                if time.perf_counter() >= deadline:
                    truncated = True
                    break
                queue.append((ch, depth + 1))

    return UIElementsSnapshot(
        elements=elements,
        display_bounds=bounds,
        active_app=app_name,
        window_title=win_title,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        truncated=truncated,
    )


def _capture_windows_ui_elements(
    *,
    max_nodes: int = 80,
    timeout_ms: int = 150,
    max_depth: int = 10,
) -> UIElementsSnapshot:
    """Capture visible interactive UIA controls from the foreground Windows window (best-effort)."""
    t0 = time.perf_counter()
    ox, oy, pw, ph = get_windows_primary_bounds()
    bounds = (float(ox), float(oy), float(pw), float(ph))
    if sys.platform != "win32" or max_nodes <= 0:
        return UIElementsSnapshot(display_bounds=bounds)

    try:
        import uiautomation as auto  # type: ignore[import-not-found]
    except Exception:
        return UIElementsSnapshot(display_bounds=bounds)

    deadline = t0 + max(0.01, float(timeout_ms) / 1000.0)
    elements: list[UIElementNode] = []
    win_title = ""
    app_name = ""
    truncated = False

    try:
        initializer = getattr(auto, "UIAutomationInitializerInThread", None)
        ctx = initializer(debug=False) if callable(initializer) else None
        if ctx is not None:
            ctx.__enter__()
        try:
            root = auto.GetForegroundControl()
            if root is None:
                return UIElementsSnapshot(
                    display_bounds=bounds,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
            win_title = _clean_label(getattr(root, "Name", ""), 48)
            app_name = _clean_label(getattr(root, "ClassName", ""), 32) or win_title
            # Skip SkyDuplex's own floating bar so the VLM never grounds on our overlay controls
            if win_title.lower() in ("skyduplex", "miniskydive"):
                return UIElementsSnapshot(
                    display_bounds=bounds,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )

            queue: collections.deque[tuple[Any, int]] = collections.deque([(root, 0)])
            visited = 0
            max_visited = max(200, max_nodes * 12)

            while queue and len(elements) < max_nodes:
                if time.perf_counter() >= deadline or visited >= max_visited:
                    truncated = True
                    break
                ctrl, depth = queue.popleft()
                visited += 1

                ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                mapped_role = _WINDOWS_INTERACTIVE_ROLES.get(ctype)
                if mapped_role is not None:
                    try:
                        if bool(getattr(ctrl, "IsOffscreen", False)):
                            continue
                        if getattr(ctrl, "IsEnabled", True) is False:
                            continue
                        rect = getattr(ctrl, "BoundingRectangle", None)
                        if rect is not None:
                            left = float(getattr(rect, "left", 0))
                            top = float(getattr(rect, "top", 0))
                            right = float(getattr(rect, "right", 0))
                            bottom = float(getattr(rect, "bottom", 0))
                            rw = right - left
                            rh = bottom - top
                            ok_vis, cx, cy = _in_visible_bounds(left, top, rw, rh, bounds)
                            if ok_vis:
                                label = _clean_label(getattr(ctrl, "Name", ""))
                                if label or mapped_role in ("textfield", "combobox", "checkbox", "slider"):
                                    is_focused = bool(getattr(ctrl, "HasKeyboardFocus", False))
                                    elements.append(
                                        UIElementNode(
                                            role=mapped_role,
                                            label=label,
                                            cx=cx,
                                            cy=cy,
                                            width=rw,
                                            height=rh,
                                            focused=is_focused,
                                        )
                                    )
                    except Exception:
                        pass

                if depth >= max_depth:
                    continue
                try:
                    children = ctrl.GetChildren() or []
                except Exception:
                    children = []
                for ch in children[:64]:
                    if time.perf_counter() >= deadline:
                        truncated = True
                        break
                    queue.append((ch, depth + 1))
        finally:
            if ctx is not None:
                ctx.__exit__(None, None, None)
    except Exception:
        return UIElementsSnapshot(
            elements=elements,
            display_bounds=bounds,
            active_app=app_name,
            window_title=win_title,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            truncated=True,
        )

    return UIElementsSnapshot(
        elements=elements,
        display_bounds=bounds,
        active_app=app_name,
        window_title=win_title,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        truncated=truncated,
    )


def capture_active_ui_elements(
    *,
    target: str = "auto",
    max_nodes: int = 80,
    timeout_ms: int = 150,
) -> UIElementsSnapshot:
    """Cross-platform lightweight UI element tree capture with strict node cap & hard timeout.

    Silently returns an empty snapshot when permissions are missing, dependencies are absent,
    the target platform is unsupported, or an error occurs.
    """
    resolved = normalize_device_target(target)
    capped_nodes = max(1, min(120, int(max_nodes)))
    capped_timeout = max(20, min(1000, int(timeout_ms)))
    try:
        if resolved == "macos" and sys.platform == "darwin":
            return _capture_macos_ui_elements(max_nodes=capped_nodes, timeout_ms=capped_timeout)
        if resolved == "windows" and sys.platform == "win32":
            return _capture_windows_ui_elements(max_nodes=capped_nodes, timeout_ms=capped_timeout)
    except Exception:
        pass
    return UIElementsSnapshot()


def capture_active_ui_elements_text(
    *,
    target: str = "auto",
    max_nodes: int = 80,
    timeout_ms: int = 150,
    coord_space: str = "1000",
    frame: ScreenFrame | None = None,
    query: str = "",
) -> str:
    """Capture and format active UI elements into a compact prompt string (returns '' on fallback)."""
    snap = capture_active_ui_elements(target=target, max_nodes=max_nodes, timeout_ms=timeout_ms)
    if not snap.elements:
        return ""
    return snap.format_summary(coord_space=coord_space, frame=frame, max_nodes=max_nodes, query=query)
