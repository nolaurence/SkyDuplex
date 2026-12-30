"""Lightweight cross-platform Accessibility (macOS AXUIElement) / UI Automation (Windows UIA) perception.

Captures a bounded, time-capped snapshot of visible interactive controls in the frontmost window
so Vision LLMs receive exact element coordinates alongside screenshots, while silently falling
back to screenshot-only mode on timeout, missing permissions, or unsupported platforms.
"""
from __future__ import annotations

import collections
import ctypes
import itertools
import math
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ..types import ScreenFrame
from .executor import get_macos_logical_bounds, normalize_device_target
from .windows_executor import get_windows_primary_bounds

_WS_RE = re.compile(r"\s+")
_UI_LINE_REF_RE = re.compile(
    r"^\s*-\s+(?:@?(?:s[0-9a-zA-Z]+:)?(?P<ref>e\d+)\s+)?"
    r"(?P<role>[a-zA-Z0-9_-]+)\s*"
    r'(?:"(?P<label>[^"]*)")?\s*'
    r"@\(\s*(?P<x>-?\d+)\s*,\s*(?P<y>-?\d+)\s*\)"
)
_SNAPSHOT_COUNTER = itertools.count(1)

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
    "ToggleButtonControl": "button",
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

_TASKBAR_BUTTON_TYPES: frozenset[str] = frozenset({
    "ButtonControl",
    "ToggleButtonControl",
    "SplitButtonControl",
    "MenuItemControl",
})

# Windows UIA ControlType numeric IDs (for batched IUIAutomationCacheRequest traversal)
_WIN_UIA_CT_ROLES: dict[int, str] = {
    50000: "button",     # ButtonControl
    50002: "checkbox",   # CheckBoxControl
    50003: "combobox",   # ComboBoxControl
    50004: "textfield",  # EditControl
    50005: "link",       # HyperlinkControl
    50007: "listitem",   # ListItemControl
    50011: "menuitem",   # MenuItemControl
    50013: "radio",      # RadioButtonControl
    50015: "slider",     # SliderControl
    50019: "tab",        # TabItemControl
    50024: "treeitem",   # TreeItemControl
    50030: "textfield",  # DocumentControl
    50031: "button",     # SplitButtonControl
}
_WIN_UIA_TASKBAR_CT: frozenset[int] = frozenset({50000, 50011, 50031})
_WIN_UIA_LEAF_CT: frozenset[int] = frozenset({50000, 50002, 50004, 50005, 50013, 50015})
_UIA_TREE_SCOPE_ELEMENT = 0x1
_UIA_TREE_SCOPE_CHILDREN = 0x2
_UIA_PROP_NAME = 30005
_UIA_PROP_CONTROL_TYPE = 30003
_UIA_PROP_BOUNDING_RECT = 30001
_UIA_PROP_IS_OFFSCREEN = 30022
_UIA_PROP_IS_ENABLED = 30010
_UIA_PROP_HAS_KEYBOARD_FOCUS = 30008
_UIA_PROP_CLASS_NAME = 30012

_UIA_CLIENT_LOCK = threading.Lock()
_TASKBAR_CACHE_LOCK = threading.Lock()
_TASKBAR_CACHE_TS: float = 0.0
_TASKBAR_CACHE_BOUNDS: tuple[float, float, float, float] | None = None
_TASKBAR_CACHE_NODES: list[UIElementNode] = []
_TASKBAR_CACHE_TTL_S: float = 3.0


def _clear_taskbar_cache() -> None:
    """Clear the cached Windows taskbar UIA snapshot (e.g. on DPI/display change or in tests)."""
    global _TASKBAR_CACHE_TS, _TASKBAR_CACHE_BOUNDS, _TASKBAR_CACHE_NODES
    with _TASKBAR_CACHE_LOCK:
        _TASKBAR_CACHE_TS = 0.0
        _TASKBAR_CACHE_BOUNDS = None
        _TASKBAR_CACHE_NODES = []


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


@dataclass(frozen=True)
class ResolvedUIElement:
    """One indexed, snapshot-scoped UI element reference (`@e1`, `@e2`, ...) ready for ref-based actions."""

    ref: str
    role: str
    label: str
    x: int
    y: int
    cx: float
    cy: float
    width: float = 0.0
    height: float = 0.0
    focused: bool = False
    snapshot_id: str = ""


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
    snapshot_id: str = field(default_factory=lambda: f"s{next(_SNAPSHOT_COUNTER)}")

    def build_prompt_and_refs(
        self,
        *,
        coord_space: str = "1000",
        frame: ScreenFrame | None = None,
        max_nodes: int = 80,
        query: str = "",
    ) -> tuple[str, dict[str, ResolvedUIElement]]:
        ranked, hits = self.rank_for_query(query)
        return format_ui_elements_with_refs(
            ranked,
            display_bounds=self.display_bounds,
            coord_space=coord_space,
            frame=frame,
            active_app=self.active_app,
            window_title=self.window_title,
            max_nodes=max_nodes,
            snapshot_id=self.snapshot_id,
            query=query,
            search_hits=hits,
        )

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
        summary, _ = self.build_prompt_and_refs(
            coord_space=coord_space,
            frame=frame,
            max_nodes=max_nodes,
            query=query,
        )
        return summary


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
    cx_f = float(cx) if math.isfinite(float(cx)) else float(ox)
    cy_f = float(cy) if math.isfinite(float(cy)) else float(oy)
    dw = max(1.0, float(dw) if math.isfinite(float(dw)) else 1.0)
    dh = max(1.0, float(dh) if math.isfinite(float(dh)) else 1.0)
    nx = max(0.0, min(1.0, (cx_f - float(ox)) / dw))
    ny = max(0.0, min(1.0, (cy_f - float(oy)) / dh))

    if (coord_space or "").strip().lower() == "pixel":
        if frame is not None and frame.width > 0 and frame.height > 0:
            return (
                int(round(nx * float(frame.width))),
                int(round(ny * float(frame.height))),
            )
        return (int(round(nx * dw)), int(round(ny * dh)))

    return (int(round(nx * 1000.0)), int(round(ny * 1000.0)))


def format_ui_elements_with_refs(
    elements: list[UIElementNode],
    *,
    display_bounds: tuple[float, float, float, float],
    coord_space: str = "1000",
    frame: ScreenFrame | None = None,
    active_app: str = "",
    window_title: str = "",
    max_nodes: int = 80,
    snapshot_id: str = "",
    query: str = "",
    search_hits: int = 0,
) -> tuple[str, dict[str, ResolvedUIElement]]:
    """Format visible UI elements into a compact `@eN`-indexed prompt block and return the ref map."""
    if not elements or max_nodes <= 0:
        return "", {}

    cs = (coord_space or "1000").strip().lower()
    coord_label = (
        f"pixel {frame.width}x{frame.height}"
        if cs == "pixel" and frame is not None and frame.width > 0 and frame.height > 0
        else ("pixel" if cs == "pixel" else "0..1000")
    )
    keywords = _extract_query_keywords(query)

    lines: list[str] = []
    ref_map: dict[str, ResolvedUIElement] = {}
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
        ref = f"e{len(lines) + 1}"
        ref_map[ref] = ResolvedUIElement(
            ref=ref,
            role=node.role,
            label=label,
            x=px,
            y=py,
            cx=node.cx,
            cy=node.cy,
            width=node.width,
            height=node.height,
            focused=node.focused,
            snapshot_id=snapshot_id,
        )
        tags: list[str] = []
        if node.focused:
            tags.append("[focused]")
        if keywords and label and any(kw in label.lower() for kw in keywords):
            tags.append("[match]")
        tag_suffix = (" " + " ".join(tags)) if tags else ""
        if label:
            lines.append(f'- @{ref} {node.role} "{label}" @({px},{py}){tag_suffix}')
        else:
            lines.append(f"- @{ref} {node.role} @({px},{py}){tag_suffix}")

    if not lines:
        return "", {}

    meta_parts: list[str] = []
    if active_app:
        meta_parts.append(f"app={_clean_label(active_app, 32)}")
    if window_title and window_title != active_app:
        meta_parts.append(f'win="{_clean_label(window_title, 40)}"')
    meta_parts.append(f"coords={coord_label}")
    meta_parts.append(f"count={len(lines)}")
    if search_hits > 0:
        meta_parts.append(f"matches={search_hits}")
    header = (
        f"Active UI elements ({', '.join(meta_parts)}; "
        "prefer `@eN` in click/double_click/right_click/move/scroll/drag):"
    )
    return header + "\n" + "\n".join(lines) + "\n", ref_map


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
    """Format visible UI elements into a compact prompt block with `@eN` refs and coordinates."""
    summary, _ = format_ui_elements_with_refs(
        elements,
        display_bounds=display_bounds,
        coord_space=coord_space,
        frame=frame,
        active_app=active_app,
        window_title=window_title,
        max_nodes=max_nodes,
        query=query,
        search_hits=search_hits,
    )
    return summary


def parse_ui_refs_from_text(text: str) -> dict[str, ResolvedUIElement]:
    """Extract `@eN` element references from a pre-formatted `Active UI elements` summary string."""
    refs: dict[str, ResolvedUIElement] = {}
    if not text:
        return refs
    for line in text.splitlines():
        m = _UI_LINE_REF_RE.match(line)
        if not m:
            continue
        ref = (m.group("ref") or "").lower()
        if not ref:
            continue
        x = int(m.group("x"))
        y = int(m.group("y"))
        refs[ref] = ResolvedUIElement(
            ref=ref,
            role=m.group("role").strip(),
            label=(m.group("label") or "").strip(),
            x=x,
            y=y,
            cx=float(x),
            cy=float(y),
            focused="[focused]" in line,
        )
    return refs


def _in_visible_bounds(
    x: float,
    y: float,
    w: float,
    h: float,
    bounds: tuple[float, float, float, float],
) -> tuple[bool, float, float]:
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(w) and math.isfinite(h)):
        return False, 0.0, 0.0
    if w <= 1.0 or h <= 1.0:
        return False, 0.0, 0.0
    ox, oy, dw, dh = bounds
    if not (math.isfinite(ox) and math.isfinite(oy) and math.isfinite(dw) and math.isfinite(dh)):
        return False, 0.0, 0.0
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


def _clean_taskbar_label(raw: Any, max_len: int = 38) -> str:
    """Keep only the concise first line of Windows taskbar/tray button names (strips multi-line tooltips)."""
    if raw is None:
        return ""
    first_line = str(raw).splitlines()[0] if str(raw) else ""
    return _clean_label(first_line, max_len=max_len)


def _get_windows_uia_com_client(auto: Any) -> Any | None:
    """Return the raw `IUIAutomation` COM pointer when the real `uiautomation` package is loaded."""
    if not getattr(auto, "__file__", None):
        return None
    try:
        from uiautomation import uiautomation as uia_mod  # type: ignore[import-not-found]

        with _UIA_CLIENT_LOCK:
            client = uia_mod._AutomationClient.instance()
            return getattr(client, "IUIAutomation", None)
    except Exception:
        return None


def _build_uia_cache_request(uia: Any) -> Any:
    cr = uia.CreateCacheRequest()
    for prop in (
        _UIA_PROP_NAME,
        _UIA_PROP_CONTROL_TYPE,
        _UIA_PROP_BOUNDING_RECT,
        _UIA_PROP_IS_OFFSCREEN,
        _UIA_PROP_IS_ENABLED,
        _UIA_PROP_HAS_KEYBOARD_FOCUS,
        _UIA_PROP_CLASS_NAME,
    ):
        cr.AddProperty(prop)
    cr.TreeScope = _UIA_TREE_SCOPE_ELEMENT
    return cr


def _walk_uia_hwnd_cached(
    uia: Any,
    hwnd: int,
    bounds: tuple[float, float, float, float],
    *,
    cr: Any,
    true_cond: Any,
    max_nodes: int,
    deadline: float,
    max_depth: int,
    max_visited: int,
    taskbar_mode: bool = False,
    skip_own_titles: bool = False,
) -> tuple[list[UIElementNode], str, str, bool]:
    """Fast batched-COM BFS via `FindAllBuildCache(TreeScope_Children)` (4-6x faster than per-property RPC)."""
    root = uia.ElementFromHandleBuildCache(hwnd, cr)
    if root is None:
        return [], "", "", False

    win_title = _clean_label(getattr(root, "CachedName", ""), 48)
    app_name = _clean_label(getattr(root, "CachedClassName", ""), 32) or win_title
    if skip_own_titles and win_title.lower() in ("skyduplex", "miniskydive"):
        return [], app_name, win_title, False

    nodes: list[UIElementNode] = []
    queue: collections.deque[tuple[Any, int]] = collections.deque([(root, 0)])
    visited = 0
    truncated = False
    child_cap = 48 if taskbar_mode else 64

    while queue and len(nodes) < max_nodes:
        if time.perf_counter() >= deadline or visited >= max_visited:
            truncated = True
            break
        el, depth = queue.popleft()
        visited += 1
        try:
            ctype = int(getattr(el, "CachedControlType", 0) or 0)
            offscreen = bool(getattr(el, "CachedIsOffscreen", False))
            enabled = getattr(el, "CachedIsEnabled", True) is not False
        except Exception:
            continue

        # Skip invisible container subtrees (hidden tabs / collapsed panels) except root
        if depth > 0 and offscreen:
            continue

        if taskbar_mode:
            if ctype in _WIN_UIA_TASKBAR_CT and not offscreen and enabled:
                try:
                    rect = el.CachedBoundingRectangle
                    left, top, right, bottom = float(rect.left), float(rect.top), float(rect.right), float(rect.bottom)
                    ok_vis, cx, cy = _in_visible_bounds(left, top, right - left, bottom - top, bounds)
                    if ok_vis:
                        label = _clean_taskbar_label(getattr(el, "CachedName", ""))
                        if label:
                            nodes.append(
                                UIElementNode(
                                    role="taskbar",
                                    label=label,
                                    cx=cx,
                                    cy=cy,
                                    width=right - left,
                                    height=bottom - top,
                                    focused=False,
                                )
                            )
                except Exception:
                    pass
        else:
            mapped_role = _WIN_UIA_CT_ROLES.get(ctype)
            if mapped_role is not None and not offscreen and enabled:
                try:
                    rect = el.CachedBoundingRectangle
                    left, top, right, bottom = float(rect.left), float(rect.top), float(rect.right), float(rect.bottom)
                    rw, rh = right - left, bottom - top
                    ok_vis, cx, cy = _in_visible_bounds(left, top, rw, rh, bounds)
                    if ok_vis:
                        label = _clean_label(getattr(el, "CachedName", ""))
                        if label or mapped_role in ("textfield", "combobox", "checkbox", "slider"):
                            focused = bool(getattr(el, "CachedHasKeyboardFocus", False))
                            nodes.append(
                                UIElementNode(
                                    role=mapped_role,
                                    label=label,
                                    cx=cx,
                                    cy=cy,
                                    width=rw,
                                    height=rh,
                                    focused=focused,
                                )
                            )
                except Exception:
                    pass

        if depth >= max_depth:
            continue
        if not taskbar_mode and ctype in _WIN_UIA_LEAF_CT:
            continue
        try:
            children = el.FindAllBuildCache(_UIA_TREE_SCOPE_CHILDREN, true_cond, cr)
            if children is not None:
                n_ch = min(int(children.Length), child_cap)
                for idx in range(n_ch):
                    if time.perf_counter() >= deadline:
                        truncated = True
                        break
                    queue.append((children.GetElement(idx), depth + 1))
        except Exception:
            continue

    return nodes, app_name, win_title, truncated


def _capture_windows_taskbar_elements(
    auto: Any,
    bounds: tuple[float, float, float, float],
    *,
    max_nodes: int = 26,
    timeout_ms: int = 160,
    cache_ttl_s: float = _TASKBAR_CACHE_TTL_S,
    uia: Any | None = None,
    cr: Any | None = None,
    true_cond: Any | None = None,
    overall_deadline: float | None = None,
) -> list[UIElementNode]:
    """Capture visible Windows taskbar & system-tray buttons (`Shell_TrayWnd`) with short TTL caching."""
    global _TASKBAR_CACHE_TS, _TASKBAR_CACHE_BOUNDS, _TASKBAR_CACHE_NODES
    if sys.platform != "win32" or max_nodes <= 0:
        return []
    now = time.monotonic()
    with _TASKBAR_CACHE_LOCK:
        if (
            cache_ttl_s > 0
            and _TASKBAR_CACHE_NODES
            and _TASKBAR_CACHE_BOUNDS == bounds
            and (now - _TASKBAR_CACHE_TS) <= cache_ttl_s
        ):
            return list(_TASKBAR_CACHE_NODES[:max_nodes])

    try:
        user32 = getattr(ctypes, "windll", None)
        user32 = getattr(user32, "user32", None)
        if user32 is None or not hasattr(user32, "FindWindowW"):
            return []
        hwnd = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)
        if not hwnd:
            return []
    except Exception:
        return []

    deadline = time.perf_counter() + max(0.02, float(timeout_ms) / 1000.0)
    if overall_deadline is not None:
        deadline = min(deadline, overall_deadline)
    if time.perf_counter() >= deadline:
        return []
    nodes: list[UIElementNode] = []

    if uia is not None and cr is not None and true_cond is not None:
        try:
            nodes, _, _, _ = _walk_uia_hwnd_cached(
                uia,
                hwnd,
                bounds,
                cr=cr,
                true_cond=true_cond,
                max_nodes=max_nodes,
                deadline=deadline,
                max_depth=8,
                max_visited=240,
                taskbar_mode=True,
            )
            with _TASKBAR_CACHE_LOCK:
                _TASKBAR_CACHE_TS = time.monotonic()
                _TASKBAR_CACHE_BOUNDS = bounds
                _TASKBAR_CACHE_NODES = list(nodes)
            return nodes[:max_nodes]
        except Exception:
            nodes = []

    try:
        tb_root = auto.ControlFromHandle(hwnd)
        if tb_root is None:
            return []
    except Exception:
        return []

    queue: collections.deque[tuple[Any, int]] = collections.deque([(tb_root, 0)])
    visited = 0
    while queue and len(nodes) < max_nodes:
        if time.perf_counter() >= deadline or visited >= 240:
            break
        ctrl, depth = queue.popleft()
        visited += 1
        ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
        if ctype in _TASKBAR_BUTTON_TYPES:
            try:
                if not bool(getattr(ctrl, "IsOffscreen", False)) and getattr(ctrl, "IsEnabled", True) is not False:
                    rect = getattr(ctrl, "BoundingRectangle", None)
                    if rect is not None:
                        left = float(getattr(rect, "left", 0))
                        top = float(getattr(rect, "top", 0))
                        right = float(getattr(rect, "right", 0))
                        bottom = float(getattr(rect, "bottom", 0))
                        ok_vis, cx, cy = _in_visible_bounds(left, top, right - left, bottom - top, bounds)
                        if ok_vis:
                            label = _clean_taskbar_label(getattr(ctrl, "Name", ""))
                            if label:
                                nodes.append(
                                    UIElementNode(
                                        role="taskbar",
                                        label=label,
                                        cx=cx,
                                        cy=cy,
                                        width=right - left,
                                        height=bottom - top,
                                        focused=False,
                                    )
                                )
            except Exception:
                pass
        if depth >= 8:
            continue
        try:
            children = ctrl.GetChildren() or []
        except Exception:
            children = []
        for ch in children[:48]:
            if time.perf_counter() >= deadline:
                break
            queue.append((ch, depth + 1))

    with _TASKBAR_CACHE_LOCK:
        _TASKBAR_CACHE_TS = time.monotonic()
        _TASKBAR_CACHE_BOUNDS = bounds
        _TASKBAR_CACHE_NODES = list(nodes)
    return nodes[:max_nodes]


def _capture_windows_ui_elements(
    *,
    max_nodes: int = 80,
    timeout_ms: int = 150,
    max_depth: int = 10,
    include_taskbar: bool = True,
) -> UIElementsSnapshot:
    """Capture visible interactive UIA controls from the foreground Windows window + taskbar (best-effort)."""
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
        ctx_entered = False
        if ctx is not None:
            ctx.__enter__()
            ctx_entered = True
        uia: Any = None
        cr: Any = None
        true_cond: Any = None
        root: Any = None
        try:
            uia = _get_windows_uia_com_client(auto)
            if uia is not None:
                try:
                    cr = _build_uia_cache_request(uia)
                    true_cond = uia.CreateTrueCondition()
                except Exception:
                    uia = None
                    cr = None
                    true_cond = None

            user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
            tb_hwnd = 0
            fg_hwnd = 0
            try:
                if user32 is not None and hasattr(user32, "FindWindowW"):
                    tb_hwnd = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)
                if user32 is not None and hasattr(user32, "GetForegroundWindow"):
                    fg_hwnd = int(user32.GetForegroundWindow() or 0)
            except Exception:
                tb_hwnd = 0
                fg_hwnd = 0

            taskbar_nodes: list[UIElementNode] = []
            if include_taskbar and max_nodes >= 12:
                tb_budget = min(26, max(8, max_nodes // 3))
                tb_timeout = min(160, max(20, int(timeout_ms * 0.45)))
                taskbar_nodes = _capture_windows_taskbar_elements(
                    auto,
                    bounds,
                    max_nodes=tb_budget,
                    timeout_ms=tb_timeout,
                    uia=uia,
                    cr=cr,
                    true_cond=true_cond,
                    overall_deadline=deadline,
                )
            fg_cap = max(1, max_nodes - len(taskbar_nodes))

            # Avoid walking Shell_TrayWnd twice when the taskbar itself has foreground focus.
            fg_is_taskbar = bool(fg_hwnd and tb_hwnd and fg_hwnd == tb_hwnd and taskbar_nodes)
            used_cached_fg = fg_is_taskbar
            if fg_is_taskbar:
                app_name = "Shell_TrayWnd"
                win_title = "Taskbar"
            elif uia is not None and cr is not None and true_cond is not None:
                try:
                    if fg_hwnd:
                        fg_nodes, app_name, win_title, truncated = _walk_uia_hwnd_cached(
                            uia,
                            fg_hwnd,
                            bounds,
                            cr=cr,
                            true_cond=true_cond,
                            max_nodes=fg_cap,
                            deadline=deadline,
                            max_depth=max_depth,
                            max_visited=max(200, fg_cap * 12),
                            taskbar_mode=False,
                            skip_own_titles=True,
                        )
                        elements.extend(fg_nodes)
                        used_cached_fg = True
                except Exception:
                    used_cached_fg = False

            if not used_cached_fg:
                root = auto.GetForegroundControl()
                if root is not None:
                    win_title = _clean_label(getattr(root, "Name", ""), 48)
                    app_name = _clean_label(getattr(root, "ClassName", ""), 32) or win_title
                    # Skip SkyDuplex's own floating bar controls, but still return taskbar icons!
                    if win_title.lower() not in ("skyduplex", "miniskydive"):
                        queue: collections.deque[tuple[Any, int]] = collections.deque([(root, 0)])
                        visited = 0
                        max_visited = max(200, fg_cap * 12)

                        while queue and len(elements) < fg_cap:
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

            if taskbar_nodes:
                elements.extend(taskbar_nodes)
        finally:
            # Release per-call COM wrappers BEFORE CoUninitialize() runs in ctx.__exit__().
            root = None
            cr = None
            true_cond = None
            uia = None
            if ctx is not None and ctx_entered:
                try:
                    ctx.__exit__(None, None, None)
                except Exception:
                    pass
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
