"""Windows 虚拟键码映射、滚轮换算与 Win32 `SendInput` 键鼠/Unicode 注入模块。

本模块负责：
- 维护 Win32 虚拟键码映射表（`WINDOWS_VK` / `EXTENDED_VKS`）及跨平台快捷键归一化（`cmd+c` -> `ctrl+c`）
- 滚轮像素增量到 Windows 滚轮刻度的换算（`scroll_pixels_to_ticks`）
- 构造 64 位安全的鼠标、虚拟键及 UTF-16LE（含中文与 emoji 代理对）键盘 `INPUT` 事件
- 统一封装 `user32.SendInput` 调用与合成 Esc 防误触时间戳追踪
"""
from __future__ import annotations

import ctypes
import sys
import time

from .windows_win32 import (
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    SYNTHETIC_WIN_TAG,
    _INPUT,
    _KEYBDINPUT,
    _MOUSEINPUT,
    _facade_get,
    _facade_set,
    _resolve_hook,
)

_ORIG_SYS = sys
_ORIG_CTYPES = ctypes

_LAST_SYNTHETIC_ESC_AT: float = 0.0

WINDOWS_VK: dict[str, int] = {
    "backspace": 0x08,
    "bksp": 0x08,
    "tab": 0x09,
    "clear": 0x0C,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "opt": 0x12,
    "option": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "spacebar": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "arrowleft": 0x25,
    "up": 0x26,
    "arrowup": 0x26,
    "right": 0x27,
    "arrowright": 0x27,
    "down": 0x28,
    "arrowdown": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "forwarddelete": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "meta": 0x5B,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "volume_mute": 0xAD,
    "mute": 0xAD,
    "volume_down": 0xAE,
    "volumedown": 0xAE,
    "volume_up": 0xAF,
    "volumeup": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "play_pause": 0xB3,
    "media_play_pause": 0xB3,
    ";": 0xBA,
    "=": 0xBB,
    "+": 0xBB,
    ",": 0xBC,
    "-": 0xBD,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "[": 0xDB,
    "\\": 0xDC,
    "]": 0xDD,
    "'": 0xDE,
}

EXTENDED_VKS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D,
}


def recent_synthetic_esc(window_s: float = 0.20) -> bool:
    """判断最近 `window_s` 秒内是否刚注入过合成 Esc，供全局物理 Esc 监听器忽略自身事件。"""
    ts = float(_facade_get("_LAST_SYNTHETIC_ESC_AT", _LAST_SYNTHETIC_ESC_AT))
    return (time.monotonic() - ts) <= window_s


def scroll_pixels_to_ticks(delta_pixels: int) -> int:
    """将协议定义的像素滚轮增量换算为 Windows 滚轮刻度（1..20）。

    小增量（<=20）按每单位 1 刻度处理，较大像素增量按约 60px/刻度换算并封顶 20 刻度。
    """
    n = abs(int(delta_pixels))
    if n == 0:
        return 0
    return max(1, min(20, n if n <= 20 else max(1, n // 60)))


def resolve_windows_vk(key_name: str, *, in_combo: bool = False) -> int | None:
    """将按键名称解析为 Win32 虚拟键码（`VK_*`）。"""
    k = key_name.strip().lower()
    if not k:
        return None
    # 组合键中将 `cmd`/`command` 归一化为 `VK_CONTROL`（0x11），单按则映射为 `VK_LWIN`（0x5B）
    if k in ("cmd", "command"):
        return 0x11 if in_combo else 0x5B
    if k in WINDOWS_VK:
        return WINDOWS_VK[k]
    if len(k) == 1 and "a" <= k <= "z":
        return ord(k.upper())
    if len(k) == 1 and "0" <= k <= "9":
        return ord(k)
    return None


def build_mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
    """构造单条 Win32 鼠标 `INPUT` 事件结构体。"""
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi = _MOUSEINPUT(
        dx=dx,
        dy=dy,
        mouseData=ctypes.c_uint32(data & 0xFFFFFFFF).value,
        dwFlags=flags,
        time=0,
        dwExtraInfo=SYNTHETIC_WIN_TAG,
    )
    return inp


def build_vk_input(vk: int, *, up: bool = False) -> _INPUT:
    """构造单条 Win32 虚拟键 `INPUT` 事件结构体，并记录合成 Esc 时间戳。"""
    global _LAST_SYNTHETIC_ESC_AT
    if vk == 0x1B:
        now = time.monotonic()
        _LAST_SYNTHETIC_ESC_AT = now
        _facade_set("_LAST_SYNTHETIC_ESC_AT", now)
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = _KEYBDINPUT(
        wVk=vk,
        wScan=0,
        dwFlags=flags,
        time=0,
        dwExtraInfo=SYNTHETIC_WIN_TAG,
    )
    return inp


def build_unicode_inputs(text: str) -> list[_INPUT]:
    """将任意 Unicode 文本（含中文与 UTF-16 代理对 emoji）编码为 `KEYEVENTF_UNICODE` 事件序列。"""
    events: list[_INPUT] = []
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            events.append(build_vk_input(0x0D, up=False))
            events.append(build_vk_input(0x0D, up=True))
            continue
        if ch == "\t":
            events.append(build_vk_input(0x09, up=False))
            events.append(build_vk_input(0x09, up=True))
            continue
        utf16 = ch.encode("utf-16-le")
        for i in range(0, len(utf16), 2):
            unit = int.from_bytes(utf16[i : i + 2], "little")
            down = _INPUT()
            down.type = INPUT_KEYBOARD
            down.u.ki = _KEYBDINPUT(
                wVk=0,
                wScan=unit,
                dwFlags=KEYEVENTF_UNICODE,
                time=0,
                dwExtraInfo=SYNTHETIC_WIN_TAG,
            )
            up = _INPUT()
            up.type = INPUT_KEYBOARD
            up.u.ki = _KEYBDINPUT(
                wVk=0,
                wScan=unit,
                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=SYNTHETIC_WIN_TAG,
            )
            events.extend((down, up))
    return events


def send_win32_inputs(items: list[_INPUT]) -> None:
    """调用 `user32.SendInput` 批量注入输入事件；返回 0 时抛出明确的 UIPI/权限诊断异常。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if not items or s.platform != "win32":
        return
    ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
    arr = (_INPUT * len(items))(*items)
    sent = ct.windll.user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT))  # type: ignore[attr-defined]
    if sent == 0:
        raise RuntimeError(
            "Win32 SendInput returned 0 (target window may be running elevated as Administrator / UIPI blocked)"
        )
