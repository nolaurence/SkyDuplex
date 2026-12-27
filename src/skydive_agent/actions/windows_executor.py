"""Windows 10/11 原生桌面执行器门面（Facade）与 `WindowsExecutor` 主协调类。

本模块按高内聚职责将底层能力拆解至同目录子模块，并在此 100% 向后兼容重导出全部公开与内部符号：
- `windows_win32`：Win32 常量、64 位安全 ctypes 结构体与 UIPI DLL 64 位原型管理
- `windows_uipi`：进程完整性级别查询、UIPI 权限预检、UAC 管理员提权重启与窗口焦点让渡
- `windows_screen`：Per-Monitor DPI v2、多屏/虚拟桌面坐标映射与 DXGI / MSS / GDI 三级截屏管线
- `windows_input`：虚拟键码映射、滚轮换算、UTF-16LE Unicode 与键鼠 `SendInput` 注入原语
- `windows_apps`：中英文应用别名映射、开始菜单 `.lnk` 检索与应用/URL 启动
"""
from __future__ import annotations

import asyncio
import ctypes
import io
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from PIL import Image

from ..types import ActionCommand, ActionResult, ScreenFrame
from .windows_apps import (
    WINDOWS_APP_ALIASES,
    _find_windows_shortcut,
    open_windows_app,
    open_windows_url,
)
from .windows_input import (
    EXTENDED_VKS,
    WINDOWS_VK,
    _LAST_SYNTHETIC_ESC_AT,
    build_mouse_input,
    build_unicode_inputs,
    build_vk_input,
    recent_synthetic_esc,
    resolve_windows_vk,
    scroll_pixels_to_ticks,
    send_win32_inputs,
)
from .windows_screen import (
    _DPI_INITIALIZED,
    _DPI_MODE,
    _DXGI_CAMERA,
    _DXGI_INIT_ATTEMPTED,
    _TLS_CAPTURE,
    _get_thread_mss,
    _try_capture_dxgi,
    capture_windows_screen,
    check_windows_permissions,
    enable_windows_dpi_awareness,
    get_windows_active_window_context,
    get_windows_dpi_scale,
    get_windows_monitors,
    get_windows_primary_bounds,
    get_windows_virtual_bounds,
    map_windows_coords,
    normalize_to_win32_absolute,
    set_windows_dpi_mode,
)
from .windows_uipi import (
    _EDITABLE_WIN32_CLASSES,
    _GW_HWNDNEXT,
    _GWL_EXSTYLE,
    _OWN_SHELL_EXES,
    _SHELL_IGNORE_CLASSES,
    _UIA_TEXT_CONTROL_TYPES,
    _WS_EX_NOACTIVATE,
    _WS_EX_TOOLWINDOW,
    WindowsUIPIError,
    _activate_window_reliably,
    _integrity_label,
    _read_token_integrity_and_uiaccess,
    _yield_focus_if_own_floating_bar,
    check_windows_uipi_target,
    get_process_integrity_info,
    has_windows_focused_text_input,
    is_windows_admin_or_high_integrity,
    relaunch_windows_as_admin,
)
from .windows_win32 import (
    BI_RGB,
    CAPTUREBLT,
    DIB_RGB_COLORS,
    ERROR_ACCESS_DENIED,
    GA_ROOT,
    INPUT_HARDWARE,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    PROCESS_QUERY_LIMITED_INFORMATION,
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_LOW_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    SECURITY_MANDATORY_SYSTEM_RID,
    SM_CXSCREEN,
    SM_CXVIRTUALSCREEN,
    SM_CYSCREEN,
    SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
    SRCCOPY,
    SYNTHETIC_WIN_TAG,
    TOKEN_INFORMATION_INTEGRITY_LEVEL,
    TOKEN_INFORMATION_UIACCESS,
    TOKEN_QUERY,
    WHEEL_DELTA,
    _BITMAPINFO,
    _BITMAPINFOHEADER,
    _GUITHREADINFO,
    _HARDWAREINPUT,
    _INPUT,
    _INPUT_UNION,
    _KEYBDINPUT,
    _MOUSEINPUT,
    _POINT,
    _RECT,
    _SID_AND_ATTRIBUTES,
    _TOKEN_MANDATORY_LABEL,
    _UIPI_DLL_CACHE,
    _ULONG_PTR,
    _configure_uipi_dll_prototypes,
    _get_uipi_dlls,
    _last_win32_error,
)


class WindowsExecutor:
    """基于 Win32 `SendInput` 的 Windows 10/11 原生桌面动作执行器。"""

    def __init__(self, *, app_open_wait_ms: int = 200, coord_space: str = "pixel") -> None:
        self.app_open_wait_ms = app_open_wait_ms
        self.coord_space = coord_space

    def _send_inputs(self, items: list[_INPUT]) -> None:
        if not items or sys.platform != "win32":
            return
        send_win32_inputs(items)

    def _mouse_input(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
        return build_mouse_input(flags, dx=dx, dy=dy, data=data)

    def _vk_input(self, vk: int, *, up: bool = False) -> _INPUT:
        return build_vk_input(vk, up=up)

    def _unicode_inputs(self, text: str) -> list[_INPUT]:
        """将任意 Unicode 文本（含中文与 emoji 代理对）编码为 `KEYEVENTF_UNICODE` 事件序列。"""
        return build_unicode_inputs(text)

    def _move_abs(self, px: int, py: int) -> None:
        ax, ay = normalize_to_win32_absolute(px, py, get_windows_virtual_bounds())
        self._send_inputs(
            [self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)]
        )

    def _safe_release_left_button(self, primary_error: BaseException | None) -> None:
        """在拖拽或笔触结束后保证抬起鼠标左键，且不覆盖已发生的主异常。"""
        try:
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
        except Exception:
            if primary_error is None:
                raise

    def _safe_release_keys(self, pressed: list[int], primary_error: BaseException | None) -> None:
        """逆序释放已按下的所有修饰键/主键，单键释放失败时继续尝试释放剩余按键避免卡键。"""
        release_err: Exception | None = None
        for vk in reversed(pressed):
            try:
                self._send_inputs([self._vk_input(vk, up=True)])
            except Exception as exc:
                if release_err is None:
                    release_err = exc
        if primary_error is None and release_err is not None:
            raise release_err

    def _exec_win32_sync(self, cmd: ActionCommand, frame: ScreenFrame | None) -> None:
        enable_windows_dpi_awareness()
        verb = cmd.verb.lower()
        pbounds = get_windows_primary_bounds()
        vbounds = get_windows_virtual_bounds()

        def _pt(rx: Any, ry: Any) -> tuple[int, int]:
            return map_windows_coords(rx, ry, frame=frame, primary_bounds=pbounds, coord_space=self.coord_space)

        def _cmd_pt(
            x_key: str = "x",
            y_key: str = "y",
            dx_key: str = "display_x",
            dy_key: str = "display_y",
        ) -> tuple[int, int]:
            if dx_key in cmd.args and dy_key in cmd.args:
                ox, oy, pw, ph = pbounds
                return (
                    max(ox, min(ox + max(1, pw) - 1, int(round(float(cmd.args[dx_key]))))),
                    max(oy, min(oy + max(1, ph) - 1, int(round(float(cmd.args[dy_key]))))),
                )
            return _pt(cmd.args[x_key], cmd.args[y_key])

        def _guard_uipi(tx: int | None = None, ty: int | None = None) -> None:
            allowed, reason = check_windows_uipi_target(tx, ty)
            if not allowed:
                raise WindowsUIPIError(reason)

        if verb == "move":
            px, py = _cmd_pt()
            self._move_abs(px, py)
            return

        if verb in ("click", "right_click", "double_click"):
            px, py = _cmd_pt()
            _guard_uipi(px, py)
            self._move_abs(px, py)
            time.sleep(0.015)
            btn = "right" if verb == "right_click" else str(cmd.args.get("button", "left")).lower()
            if btn == "right":
                down_f, up_f = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
            elif btn == "middle":
                down_f, up_f = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
            else:
                down_f, up_f = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
            self._send_inputs([self._mouse_input(down_f)])
            time.sleep(0.018)
            self._send_inputs([self._mouse_input(up_f)])
            if verb == "double_click":
                time.sleep(0.035)
                self._send_inputs([self._mouse_input(down_f)])
                time.sleep(0.015)
                self._send_inputs([self._mouse_input(up_f)])
            return

        if verb == "mouse_down":
            px, py = _cmd_pt()
            _guard_uipi(px, py)
            self._move_abs(px, py)
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTDOWN)])
            return

        if verb == "mouse_up":
            px, py = _cmd_pt()
            _guard_uipi(px, py)
            self._move_abs(px, py)
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
            return

        if verb == "drag":
            x1, y1 = _cmd_pt("x1", "y1", "display_x1", "display_y1")
            x2, y2 = _cmd_pt("x2", "y2", "display_x2", "display_y2")
            _guard_uipi(x1, y1)
            self._move_abs(x1, y1)
            time.sleep(0.015)
            self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTDOWN)])
            primary_err: BaseException | None = None
            try:
                steps = 14
                for i in range(1, steps + 1):
                    t = i / float(steps)
                    ix = int(round(x1 + (x2 - x1) * t))
                    iy = int(round(y1 + (y2 - y1) * t))
                    ax, ay = normalize_to_win32_absolute(ix, iy, vbounds)
                    self._send_inputs(
                        [self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)]
                    )
                    time.sleep(0.01)
            except BaseException as exc:
                primary_err = exc
                raise
            finally:
                self._safe_release_left_button(primary_err)
            return

        if verb in ("stroke", "circle", "ellipse"):
            from .executor import _catmull_rom_smooth

            pts: list[tuple[float, float]] = []
            if verb == "stroke":
                raw_pts = [_pt(p[0], p[1]) for p in cmd.args.get("points", []) if len(p) >= 2]
                pts = _catmull_rom_smooth([(float(a), float(b)) for a, b in raw_pts])
            elif verb == "circle":
                cx, cy = _pt(cmd.args["cx"], cmd.args["cy"])
                rx_pt, _ = _pt(float(cmd.args["cx"]) + float(cmd.args["r"]), cmd.args["cy"])
                r = max(2.0, abs(float(rx_pt - cx)))
                segs = max(16, min(64, int(cmd.args.get("segments", 36))))
                pts = [
                    (cx + r * math.cos(2 * math.pi * i / segs), cy + r * math.sin(2 * math.pi * i / segs))
                    for i in range(segs + 1)
                ]
            elif verb == "ellipse":
                cx, cy = _pt(cmd.args["cx"], cmd.args["cy"])
                rx_pt, _ = _pt(float(cmd.args["cx"]) + float(cmd.args["rx"]), cmd.args["cy"])
                _, ry_pt = _pt(cmd.args["cx"], float(cmd.args["cy"]) + float(cmd.args["ry"]))
                rx, ry = max(2.0, abs(float(rx_pt - cx))), max(2.0, abs(float(ry_pt - cy)))
                rad = math.radians(float(cmd.args.get("angle", 0.0)))
                ca, sa = math.cos(rad), math.sin(rad)
                segs = max(16, min(64, int(cmd.args.get("segments", 36))))
                for i in range(segs + 1):
                    th = 2 * math.pi * i / segs
                    lx, ly = rx * math.cos(th), ry * math.sin(th)
                    pts.append((cx + lx * ca - ly * sa, cy + lx * sa + ly * ca))
            if len(pts) >= 2:
                _guard_uipi(int(round(pts[0][0])), int(round(pts[0][1])))
                self._move_abs(int(round(pts[0][0])), int(round(pts[0][1])))
                time.sleep(0.015)
                self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTDOWN)])
                primary_err = None
                try:
                    for fx, fy in pts[1:]:
                        ax, ay = normalize_to_win32_absolute(int(round(fx)), int(round(fy)), vbounds)
                        self._send_inputs(
                            [self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)]
                        )
                        time.sleep(0.006)
                except BaseException as exc:
                    primary_err = exc
                    raise
                finally:
                    self._safe_release_left_button(primary_err)
            return

        if verb == "scroll":
            px, py = _cmd_pt()
            _guard_uipi(px, py)
            self._move_abs(px, py)
            dx = int(cmd.args.get("dx", 0))
            dy = int(cmd.args.get("dy", 0))
            events: list[_INPUT] = []
            # 协议约定：DY>0 向下滚、DY<0 向上滚、DX>0 向右滚；Windows 垂直滚轮正值为向上滚，需取反
            if dy != 0:
                ticks = scroll_pixels_to_ticks(dy)
                events.append(self._mouse_input(MOUSEEVENTF_WHEEL, data=(-ticks if dy > 0 else ticks) * WHEEL_DELTA))
            if dx != 0:
                ticks = scroll_pixels_to_ticks(dx)
                events.append(self._mouse_input(MOUSEEVENTF_HWHEEL, data=(ticks if dx > 0 else -ticks) * WHEEL_DELTA))
            if events:
                self._send_inputs(events)
            return

        if verb == "type":
            _yield_focus_if_own_floating_bar()
            _guard_uipi(None, None)
            text = str(cmd.args.get("text", ""))
            events = self._unicode_inputs(text)
            # 按小批次（16 事件 = 8 个 UTF-16 单元）节流注入，避免 Electron/Chromium 与中文 IME 丢字
            for idx in range(0, len(events), 16):
                self._send_inputs(events[idx : idx + 16])
                if idx + 16 < len(events):
                    time.sleep(0.008)
            return

        if verb in ("press", "hotkey"):
            _yield_focus_if_own_floating_bar()
            _guard_uipi(None, None)
            raw_keys = [str(k).strip() for k in cmd.args.get("keys", []) if str(k).strip()]
            if not raw_keys:
                return
            in_combo = len(raw_keys) >= 2
            vks: list[int] = []
            for k in raw_keys:
                vk = resolve_windows_vk(k, in_combo=in_combo)
                if vk is not None:
                    vks.append(vk)
            if not vks and len(raw_keys) == 1:
                self._send_inputs(self._unicode_inputs(raw_keys[0]))
                return
            pressed: list[int] = []
            primary_err = None
            try:
                for vk in vks:
                    self._send_inputs([self._vk_input(vk, up=False)])
                    pressed.append(vk)
                    time.sleep(0.006)
            except BaseException as exc:
                primary_err = exc
                raise
            finally:
                self._safe_release_keys(pressed, primary_err)
            return

    async def _open_app(self, raw_name: str) -> None:
        await open_windows_app(raw_name, app_open_wait_ms=self.app_open_wait_ms)

    async def _open_url(self, raw_url: str) -> None:
        await open_windows_url(raw_url, app_open_wait_ms=self.app_open_wait_ms)

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        t0 = time.perf_counter()
        verb = cmd.verb.lower()
        if verb in ("noop", "done", "say", "escalate", "pen", "marker", "label", "caption", "clear"):
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
        if sys.platform != "win32":
            return ActionResult(
                command=cmd,
                ok=False,
                error="WindowsExecutor only runs on Windows",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                simulated=False,
            )
        try:
            if verb == "wait":
                ms = max(0, min(2_000, int(cmd.args.get("ms", 200))))
                await asyncio.sleep(ms / 1000.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            if verb == "open_app":
                await self._open_app(str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            if verb == "open_url":
                await self._open_url(str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            await asyncio.to_thread(self._exec_win32_sync, cmd, frame)
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            return ActionResult(
                command=cmd,
                ok=False,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )


__all__ = [
    "BI_RGB",
    "CAPTUREBLT",
    "DIB_RGB_COLORS",
    "ERROR_ACCESS_DENIED",
    "EXTENDED_VKS",
    "GA_ROOT",
    "INPUT_HARDWARE",
    "INPUT_KEYBOARD",
    "INPUT_MOUSE",
    "KEYEVENTF_EXTENDEDKEY",
    "KEYEVENTF_KEYUP",
    "KEYEVENTF_UNICODE",
    "MOUSEEVENTF_ABSOLUTE",
    "MOUSEEVENTF_HWHEEL",
    "MOUSEEVENTF_LEFTDOWN",
    "MOUSEEVENTF_LEFTUP",
    "MOUSEEVENTF_MIDDLEDOWN",
    "MOUSEEVENTF_MIDDLEUP",
    "MOUSEEVENTF_MOVE",
    "MOUSEEVENTF_RIGHTDOWN",
    "MOUSEEVENTF_RIGHTUP",
    "MOUSEEVENTF_VIRTUALDESK",
    "MOUSEEVENTF_WHEEL",
    "PROCESS_QUERY_LIMITED_INFORMATION",
    "SECURITY_MANDATORY_HIGH_RID",
    "SECURITY_MANDATORY_LOW_RID",
    "SECURITY_MANDATORY_MEDIUM_RID",
    "SECURITY_MANDATORY_SYSTEM_RID",
    "SM_CXSCREEN",
    "SM_CXVIRTUALSCREEN",
    "SM_CYSCREEN",
    "SM_CYVIRTUALSCREEN",
    "SM_XVIRTUALSCREEN",
    "SM_YVIRTUALSCREEN",
    "SRCCOPY",
    "SYNTHETIC_WIN_TAG",
    "TOKEN_INFORMATION_INTEGRITY_LEVEL",
    "TOKEN_INFORMATION_UIACCESS",
    "TOKEN_QUERY",
    "WHEEL_DELTA",
    "WINDOWS_APP_ALIASES",
    "WINDOWS_VK",
    "WindowsExecutor",
    "WindowsUIPIError",
    "build_mouse_input",
    "build_unicode_inputs",
    "build_vk_input",
    "capture_windows_screen",
    "check_windows_permissions",
    "check_windows_uipi_target",
    "enable_windows_dpi_awareness",
    "get_process_integrity_info",
    "get_windows_active_window_context",
    "get_windows_dpi_scale",
    "get_windows_monitors",
    "get_windows_primary_bounds",
    "get_windows_virtual_bounds",
    "has_windows_focused_text_input",
    "is_windows_admin_or_high_integrity",
    "map_windows_coords",
    "normalize_to_win32_absolute",
    "open_windows_app",
    "open_windows_url",
    "recent_synthetic_esc",
    "relaunch_windows_as_admin",
    "resolve_windows_vk",
    "scroll_pixels_to_ticks",
    "send_win32_inputs",
    "set_windows_dpi_mode",
]
