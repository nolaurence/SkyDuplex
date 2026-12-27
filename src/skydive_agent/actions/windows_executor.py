"""Native Windows 10/11 executor (`WindowsExecutor`) and GDI/MSS screen capture.

Zero mandatory extra C extensions beyond standard Python `ctypes` (`user32`, `gdi32`, `shcore`) + `Pillow`:
  - Per-Monitor DPI Awareness v2 (`SetProcessDpiAwarenessContext`) so 125%/150%/200% displays have 0px drift
  - Fast GDI `BitBlt` + `CreateDIBSection` capture (with optional `mss` fast path when installed)
  - 64-bit safe Win32 `SendInput` mouse & keyboard injection (virtual-desktop multi-monitor normalized 0..65535)
  - Direct UTF-16LE `KEYEVENTF_UNICODE` text injection (Chinese/CJK, emoji surrogate pairs, and code symbols)
  - Cross-platform shortcut normalization (`cmd+c` -> `ctrl+c` on Windows) with guaranteed modifier release
  - Start Menu `.lnk` + Program Files + URI scheme app launcher (`open_app`, `open_url`)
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

SYNTHETIC_WIN_TAG = 0x534B5944  # "SKYD"
_LAST_SYNTHETIC_ESC_AT: float = 0.0

# Win32 constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0

WHEEL_DELTA = 120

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

WINDOWS_APP_ALIASES: dict[str, str] = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "谷歌浏览器": "chrome",
    "浏览器": "msedge",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "notepad": "notepad.exe",
    "记事本": "notepad.exe",
    "备忘录": "notepad.exe",
    "notes": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "计算器": "calc.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "画图": "mspaint.exe",
    "画板": "mspaint.exe",
    "白板": "mspaint.exe",
    "freeform": "mspaint.exe",
    "explorer": "explorer.exe",
    "finder": "explorer.exe",
    "访达": "explorer.exe",
    "文件资源管理器": "explorer.exe",
    "文件管理器": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "终端": "wt.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "code": "code",
    "task manager": "taskmgr.exe",
    "任务管理器": "taskmgr.exe",
    "settings": "ms-settings:",
    "system settings": "ms-settings:",
    "系统设置": "ms-settings:",
    "设置": "ms-settings:",
    "control panel": "control.exe",
    "控制面板": "control.exe",
    "wechat": "WeChat",
    "微信": "WeChat",
    "qq": "QQ",
    "feishu": "Feishu",
    "lark": "Feishu",
    "飞书": "Feishu",
    "dingtalk": "DingTalk",
    "钉钉": "DingTalk",
    "网易云音乐": "cloudmusic",
    "netease music": "cloudmusic",
}

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _INPUT_UNION),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hwndActive", ctypes.c_void_p),
        ("hwndFocus", ctypes.c_void_p),
        ("hwndCapture", ctypes.c_void_p),
        ("hwndMenuOwner", ctypes.c_void_p),
        ("hwndMoveSize", ctypes.c_void_p),
        ("hwndCaret", ctypes.c_void_p),
        ("rcCaret", _RECT),
    ]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_uint32)]


class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", _SID_AND_ATTRIBUTES)]


class WindowsUIPIError(RuntimeError):
    """Raised before calling `SendInput` when Windows UIPI would silently drop input to a higher-integrity window."""


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_INFORMATION_INTEGRITY_LEVEL = 25
TOKEN_INFORMATION_UIACCESS = 26
GA_ROOT = 2
ERROR_ACCESS_DENIED = 5
SECURITY_MANDATORY_LOW_RID = 0x1000
SECURITY_MANDATORY_MEDIUM_RID = 0x2000
SECURITY_MANDATORY_HIGH_RID = 0x3000
SECURITY_MANDATORY_SYSTEM_RID = 0x4000


def _integrity_label(rid: int | None) -> str:
    if rid is None:
        return "Unknown"
    if rid >= SECURITY_MANDATORY_SYSTEM_RID:
        return f"System ({rid})"
    if rid >= SECURITY_MANDATORY_HIGH_RID:
        return f"High/Admin ({rid})"
    if rid >= SECURITY_MANDATORY_MEDIUM_RID:
        return f"Medium ({rid})"
    if rid >= SECURITY_MANDATORY_LOW_RID:
        return f"Low ({rid})"
    return f"Untrusted ({rid})"


_UIPI_DLL_CACHE: tuple[Any, Any, Any, Any] | None = None


def _configure_uipi_dll_prototypes(kernel32: Any, advapi32: Any, user32: Any, shell32: Any) -> None:
    """Declare explicit 64-bit safe argtypes/restype on private WinDLL instances (Issue #24)."""
    if hasattr(kernel32, "GetCurrentProcess"):
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    if hasattr(kernel32, "GetCurrentThreadId"):
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = ctypes.c_uint32
    if hasattr(kernel32, "OpenProcess"):
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
    if hasattr(kernel32, "CloseHandle"):
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
    if hasattr(kernel32, "QueryFullProcessImageNameW"):
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int

    if hasattr(advapi32, "OpenProcessToken"):
        advapi32.OpenProcessToken.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi32.OpenProcessToken.restype = ctypes.c_int
    if hasattr(advapi32, "GetTokenInformation"):
        advapi32.GetTokenInformation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        advapi32.GetTokenInformation.restype = ctypes.c_int
    if hasattr(advapi32, "GetSidSubAuthorityCount"):
        advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
        advapi32.GetSidSubAuthorityCount.restype = ctypes.c_void_p
    if hasattr(advapi32, "GetSidSubAuthority"):
        advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        advapi32.GetSidSubAuthority.restype = ctypes.c_void_p

    if hasattr(user32, "WindowFromPoint"):
        user32.WindowFromPoint.argtypes = [_POINT]
        user32.WindowFromPoint.restype = ctypes.c_void_p
    if hasattr(user32, "GetForegroundWindow"):
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = ctypes.c_void_p
    if hasattr(user32, "GetAncestor"):
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        user32.GetAncestor.restype = ctypes.c_void_p
    if hasattr(user32, "GetWindowThreadProcessId"):
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    if hasattr(user32, "GetWindowTextW"):
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
    if hasattr(user32, "GetClassNameW"):
        user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
    if hasattr(user32, "GetWindow"):
        user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        user32.GetWindow.restype = ctypes.c_void_p
    if hasattr(user32, "IsWindowVisible"):
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_int
    if hasattr(user32, "IsIconic"):
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = ctypes.c_int
    if hasattr(user32, "SetForegroundWindow"):
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
    if hasattr(user32, "BringWindowToTop"):
        user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
        user32.BringWindowToTop.restype = ctypes.c_int
    if hasattr(user32, "AttachThreadInput"):
        user32.AttachThreadInput.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
        user32.AttachThreadInput.restype = ctypes.c_int
    if hasattr(user32, "GetGUIThreadInfo"):
        user32.GetGUIThreadInfo.argtypes = [ctypes.c_uint32, ctypes.POINTER(_GUITHREADINFO)]
        user32.GetGUIThreadInfo.restype = ctypes.c_int
    if hasattr(user32, "GetWindowLongW"):
        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long

    if hasattr(shell32, "ShellExecuteW"):
        shell32.ShellExecuteW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p


def _get_uipi_dlls() -> tuple[Any, Any, Any, Any, bool]:
    """Return `(kernel32, advapi32, user32, shell32, use_ctypes_last_error)`.

    On real Windows, lazily creates private `ctypes.WinDLL(..., use_last_error=True)`
    instances with explicit 64-bit safe `argtypes`/`restype` so `HANDLE`/`HWND`/`PSID`
    pointers are never truncated to 32-bit `c_int`. In unit tests where `ctypes.windll`
    is monkeypatched to a fake object, transparently uses that fake object.
    """
    global _UIPI_DLL_CACHE
    windll = getattr(ctypes, "windll", None)
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    lib_loader_cls = getattr(ctypes, "LibraryLoader", None)
    is_real_windll = (
        win_dll_cls is not None
        and lib_loader_cls is not None
        and isinstance(windll, lib_loader_cls)
    )
    if is_real_windll:
        if _UIPI_DLL_CACHE is None:
            k32 = win_dll_cls("kernel32", use_last_error=True)
            a32 = win_dll_cls("advapi32", use_last_error=True)
            u32 = win_dll_cls("user32", use_last_error=True)
            s32 = win_dll_cls("shell32", use_last_error=True)
            _configure_uipi_dll_prototypes(k32, a32, u32, s32)
            _UIPI_DLL_CACHE = (k32, a32, u32, s32)
        k32, a32, u32, s32 = _UIPI_DLL_CACHE
        return (k32, a32, u32, s32, True)

    return (
        getattr(windll, "kernel32", None),
        getattr(windll, "advapi32", None),
        getattr(windll, "user32", None),
        getattr(windll, "shell32", None),
        False,
    )


def _last_win32_error(kernel32: Any, use_ctypes_last_error: bool, default: int = 0) -> int:
    if use_ctypes_last_error and hasattr(ctypes, "get_last_error"):
        return int(ctypes.get_last_error())
    if kernel32 is not None and hasattr(kernel32, "GetLastError"):
        return int(kernel32.GetLastError())
    return default


def _read_token_integrity_and_uiaccess(
    token_handle: int,
    *,
    kernel32: Any = None,
    advapi32: Any = None,
    use_ctypes_last_error: bool | None = None,
) -> tuple[int | None, bool, int]:
    """Return `(integrity_rid, uiaccess, last_error)` for an open Win32 process token."""
    if kernel32 is None or advapi32 is None or use_ctypes_last_error is None:
        k32, a32, _, _, use_le = _get_uipi_dlls()
        kernel32 = k32 if kernel32 is None else kernel32
        advapi32 = a32 if advapi32 is None else advapi32
        use_ctypes_last_error = use_le if use_ctypes_last_error is None else use_ctypes_last_error
    if advapi32 is None or kernel32 is None or not hasattr(advapi32, "GetTokenInformation"):
        return (None, False, 0)

    rid: int | None = None
    uiaccess = False
    needed = ctypes.c_uint32(0)
    advapi32.GetTokenInformation(token_handle, TOKEN_INFORMATION_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
    if needed.value > 0:
        buf = ctypes.create_string_buffer(needed.value)
        ok = advapi32.GetTokenInformation(token_handle, TOKEN_INFORMATION_INTEGRITY_LEVEL, buf, needed.value, ctypes.byref(needed))
        if ok:
            label = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
            sid_ptr = label.Label.Sid
            if sid_ptr and hasattr(advapi32, "GetSidSubAuthorityCount") and hasattr(advapi32, "GetSidSubAuthority"):
                cnt_ptr = advapi32.GetSidSubAuthorityCount(sid_ptr)
                if cnt_ptr:
                    cnt = ctypes.cast(cnt_ptr, ctypes.POINTER(ctypes.c_ubyte)).contents.value
                    if cnt > 0:
                        rid_ptr = advapi32.GetSidSubAuthority(sid_ptr, cnt - 1)
                        if rid_ptr:
                            rid = int(ctypes.cast(rid_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value)
        else:
            err = _last_win32_error(kernel32, use_ctypes_last_error, 0)
            if err:
                return (None, False, err)
    else:
        err = _last_win32_error(kernel32, use_ctypes_last_error, 0)
        if err:
            return (None, False, err)

    ui_val = ctypes.c_uint32(0)
    ui_len = ctypes.c_uint32(ctypes.sizeof(ui_val))
    if advapi32.GetTokenInformation(
        token_handle,
        TOKEN_INFORMATION_UIACCESS,
        ctypes.byref(ui_val),
        ui_len,
        ctypes.byref(ui_len),
    ):
        uiaccess = bool(ui_val.value)
    return (rid, uiaccess, 0)


def get_process_integrity_info(pid: int | None = None) -> tuple[int | None, bool, int, str]:
    """Return `(integrity_rid, uiaccess, win32_err, exe_basename)` for `pid` (or current process when `pid is None`)."""
    if sys.platform != "win32":
        return (None, False, 0, "")
    kernel32, advapi32, _, _, use_le = _get_uipi_dlls()
    if kernel32 is None or advapi32 is None:
        return (None, False, 0, "")
    if not all(hasattr(kernel32, fn) for fn in ("OpenProcess", "CloseHandle", "GetCurrentProcess")) or not hasattr(advapi32, "OpenProcessToken"):
        return (None, False, 0, "")

    close_proc = False
    if pid is None:
        hproc = kernel32.GetCurrentProcess()
    else:
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not hproc:
            err = _last_win32_error(kernel32, use_le, ERROR_ACCESS_DENIED)
            return (None, False, err, "")
        close_proc = True

    exe_name = ""
    htok = ctypes.c_void_p(0)
    try:
        if hasattr(kernel32, "QueryFullProcessImageNameW"):
            buf_len = ctypes.c_uint32(260)
            name_buf = ctypes.create_unicode_buffer(260)
            if kernel32.QueryFullProcessImageNameW(hproc, 0, name_buf, ctypes.byref(buf_len)):
                raw_path = name_buf.value.strip()
                if raw_path:
                    exe_name = raw_path.replace("\\", "/").rsplit("/", 1)[-1]
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htok)):
            err = _last_win32_error(kernel32, use_le, ERROR_ACCESS_DENIED)
            return (None, False, err, exe_name)
        rid, uiaccess, err = _read_token_integrity_and_uiaccess(
            htok.value,
            kernel32=kernel32,
            advapi32=advapi32,
            use_ctypes_last_error=use_le,
        )
        return (rid, uiaccess, err, exe_name)
    finally:
        if htok.value:
            kernel32.CloseHandle(htok.value)
        if close_proc and hproc:
            kernel32.CloseHandle(hproc)


def is_windows_admin_or_high_integrity() -> bool:
    """Return True when running on Windows at High/System integrity (or with UIAccess=1)."""
    if sys.platform != "win32":
        return False
    rid, uiaccess, _, _ = get_process_integrity_info(None)
    if uiaccess:
        return True
    return rid is not None and rid >= SECURITY_MANDATORY_HIGH_RID


def relaunch_windows_as_admin(executable: str | None = None, args: list[str] | None = None) -> bool:
    """Prompt Windows UAC (`ShellExecuteW(..., 'runas', ...)`) to relaunch SkyDuplex elevated."""
    if sys.platform != "win32":
        return False
    _, _, _, shell32, _ = _get_uipi_dlls()
    if shell32 is None or not hasattr(shell32, "ShellExecuteW"):
        return False
    exe = executable or sys.executable
    arg_list = list(sys.argv) if args is None else list(args)
    params = subprocess.list2cmdline(arg_list) if arg_list else ""
    rc = int(shell32.ShellExecuteW(None, "runas", exe, params, None, 1) or 0)
    return rc > 32


_OWN_SHELL_EXES = frozenset({"skyduplex.exe", "miniskydive.exe", "electron.exe"})
_SHELL_IGNORE_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})
_GW_HWNDNEXT = 2
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000


def _activate_window_reliably(
    user32: Any,
    kernel32: Any,
    h_fg: int,
    h_target: int,
) -> bool:
    """Transfer foreground focus to `h_target`, bypassing Windows foreground lock via AttachThreadInput."""
    attached: list[tuple[int, int]] = []
    try:
        can_attach = (
            kernel32 is not None
            and hasattr(kernel32, "GetCurrentThreadId")
            and hasattr(user32, "AttachThreadInput")
            and hasattr(user32, "GetWindowThreadProcessId")
        )
        if can_attach:
            cur_tid = int(kernel32.GetCurrentThreadId() or 0)
            dummy_pid = ctypes.c_uint32(0)
            fg_tid = int(user32.GetWindowThreadProcessId(h_fg, ctypes.byref(dummy_pid)) or 0) if h_fg else 0
            tgt_tid = int(user32.GetWindowThreadProcessId(h_target, ctypes.byref(dummy_pid)) or 0)
            if cur_tid and fg_tid and fg_tid != cur_tid:
                if user32.AttachThreadInput(cur_tid, fg_tid, 1):
                    attached.append((cur_tid, fg_tid))
            if cur_tid and tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
                if user32.AttachThreadInput(cur_tid, tgt_tid, 1):
                    attached.append((cur_tid, tgt_tid))
        if hasattr(user32, "BringWindowToTop"):
            user32.BringWindowToTop(h_target)
        ok = bool(user32.SetForegroundWindow(h_target))
        if ok:
            time.sleep(0.03)
            return True
        # Re-check foreground in case BringWindowToTop succeeded even if SetForegroundWindow returned 0
        if hasattr(user32, "GetForegroundWindow") and int(user32.GetForegroundWindow() or 0) == int(h_target):
            time.sleep(0.025)
            return True
        return False
    finally:
        for t1, t2 in reversed(attached):
            try:
                user32.AttachThreadInput(t1, t2, 0)
            except Exception:
                pass


_EDITABLE_WIN32_CLASSES = frozenset({
    "edit",
    "richedit",
    "richedit20a",
    "richedit20w",
    "richedit50w",
    "richeditd2dpt",
    "scintilla",
    "combobox",
})
_UIA_TEXT_CONTROL_TYPES = frozenset({"EditControl", "DocumentControl", "ComboBoxControl"})


def has_windows_focused_text_input() -> bool:
    """Best-effort fast check whether a non-SkyDuplex editable text input currently holds Windows keyboard focus."""
    if sys.platform != "win32":
        return False
    try:
        _, _, user32, _, _ = _get_uipi_dlls()
        if user32 is None or not hasattr(user32, "GetForegroundWindow"):
            return False
        h_fg = int(user32.GetForegroundWindow() or 0)
        if not h_fg:
            return False
        fg_pid_val = ctypes.c_uint32(0)
        fg_tid = int(user32.GetWindowThreadProcessId(h_fg, ctypes.byref(fg_pid_val)) or 0)
        fg_pid = int(fg_pid_val.value)
        if fg_pid:
            _, _, _, fg_exe = get_process_integrity_info(fg_pid)
            if fg_exe.lower() in _OWN_SHELL_EXES:
                return False

        # 1. Fast Win32 GetGUIThreadInfo check (~0.1ms): detects native Win32/RichEdit/Scintilla carets & focus
        if fg_tid and hasattr(user32, "GetGUIThreadInfo"):
            gti = _GUITHREADINFO()
            gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
            if user32.GetGUIThreadInfo(fg_tid, ctypes.byref(gti)):
                if gti.hwndCaret:
                    return True
                h_focus = int(gti.hwndFocus or 0)
                if h_focus and hasattr(user32, "GetClassNameW"):
                    cbuf = ctypes.create_unicode_buffer(64)
                    if user32.GetClassNameW(h_focus, cbuf, 64) > 0:
                        if cbuf.value.strip().lower() in _EDITABLE_WIN32_CLASSES:
                            return True

        # 2. Optional UIA GetFocusedControl check for Chromium / Electron / WinUI / WPF / WeChat inputs
        try:
            import uiautomation as auto  # type: ignore[import-not-found]

            initializer = getattr(auto, "UIAutomationInitializerInThread", None)
            ctx = initializer(debug=False) if callable(initializer) else None
            if ctx is not None:
                ctx.__enter__()
            try:
                focused = auto.GetFocusedControl()
                if focused is not None:
                    ctype = str(getattr(focused, "ControlTypeName", "") or "")
                    if ctype in _UIA_TEXT_CONTROL_TYPES:
                        return True
            finally:
                if ctx is not None:
                    ctx.__exit__(None, None, None)
        except Exception:
            pass
    except Exception:
        return False
    return False


def _yield_focus_if_own_floating_bar() -> bool:
    """If SkyDuplex's own floating bar holds keyboard focus, hand focus back to the top user window below it.

    Prevents keyboard-only actions like `hotkey ctrl+w` or `type` from landing on SkyDuplex itself
    right after the user clicks the floating bar's mic button or submits text.
    """
    if sys.platform != "win32":
        return False
    kernel32, _, user32, _, _ = _get_uipi_dlls()
    if user32 is None or not all(
        hasattr(user32, fn)
        for fn in ("GetForegroundWindow", "GetWindowThreadProcessId", "GetWindow", "IsWindowVisible", "SetForegroundWindow")
    ):
        return False

    h_fg = int(user32.GetForegroundWindow() or 0)
    if not h_fg:
        return False
    fg_pid_val = ctypes.c_uint32(0)
    user32.GetWindowThreadProcessId(h_fg, ctypes.byref(fg_pid_val))
    fg_pid = int(fg_pid_val.value)
    if not fg_pid:
        return False
    _, _, _, fg_exe = get_process_integrity_info(fg_pid)
    if fg_exe.lower() not in _OWN_SHELL_EXES:
        return False

    # Do not steal focus if the user explicitly focused Settings or Confirm dialog
    if hasattr(user32, "GetWindowTextW"):
        tbuf = ctypes.create_unicode_buffer(128)
        if user32.GetWindowTextW(h_fg, tbuf, 128) > 0:
            fg_title = tbuf.value.strip()
            if "设置" in fg_title or "确认" in fg_title:
                return False

    cur = int(user32.GetWindow(h_fg, _GW_HWNDNEXT) or 0)
    steps = 0
    while cur and steps < 200:
        steps += 1
        try:
            if not user32.IsWindowVisible(cur):
                cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                continue
            if hasattr(user32, "IsIconic") and user32.IsIconic(cur):
                cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                continue
            if hasattr(user32, "GetWindowLongW"):
                ex_style = int(user32.GetWindowLongW(cur, _GWL_EXSTYLE) or 0)
                if ex_style & (_WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE):
                    cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                    continue
            pid_val = ctypes.c_uint32(0)
            user32.GetWindowThreadProcessId(cur, ctypes.byref(pid_val))
            cand_pid = int(pid_val.value)
            if not cand_pid or cand_pid == fg_pid:
                cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                continue
            _, _, _, cand_exe = get_process_integrity_info(cand_pid)
            if cand_exe.lower() in _OWN_SHELL_EXES:
                cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                continue
            if hasattr(user32, "GetClassNameW"):
                cbuf = ctypes.create_unicode_buffer(64)
                if user32.GetClassNameW(cur, cbuf, 64) > 0 and cbuf.value in _SHELL_IGNORE_CLASSES:
                    cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                    continue
            if hasattr(user32, "GetWindowTextW"):
                tbuf = ctypes.create_unicode_buffer(128)
                if user32.GetWindowTextW(cur, tbuf, 128) <= 0 or not tbuf.value.strip():
                    cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
                    continue
            if _activate_window_reliably(user32, kernel32, h_fg, cur):
                return True
        except Exception:
            pass
        cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
    return False


def check_windows_uipi_target(px: int | None = None, py: int | None = None) -> tuple[bool, str]:
    """Check whether Windows UIPI would silently block `SendInput` to the target child/root window.

    Checks both the hit child window (`WindowFromPoint`) and its top-level root window (`GetAncestor(..., GA_ROOT)`),
    or the active foreground window for pure keyboard input when `(px, py)` is omitted.
    """
    if sys.platform != "win32":
        return (True, "")
    _, _, user32, _, _ = _get_uipi_dlls()
    if user32 is None or not hasattr(user32, "GetWindowThreadProcessId"):
        return (True, "")

    self_rid, self_uiaccess, _, _ = get_process_integrity_info(None)
    if self_uiaccess or self_rid is None or self_rid >= SECURITY_MANDATORY_HIGH_RID:
        return (True, "")

    hwnds: list[int] = []
    if px is not None and py is not None and hasattr(user32, "WindowFromPoint"):
        h_hit = int(user32.WindowFromPoint(_POINT(int(px), int(py))) or 0)
        if h_hit:
            hwnds.append(h_hit)
    elif hasattr(user32, "GetForegroundWindow"):
        h_fg = int(user32.GetForegroundWindow() or 0)
        if h_fg:
            hwnds.append(h_fg)

    if hwnds and hasattr(user32, "GetAncestor"):
        h_root = int(user32.GetAncestor(hwnds[0], GA_ROOT) or 0)
        if h_root and h_root not in hwnds:
            hwnds.append(h_root)

    my_pid = os.getpid()
    seen_pids: set[int] = set()
    for hwnd in hwnds:
        pid_val = ctypes.c_uint32(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if not pid or pid == my_pid or pid in seen_pids:
            continue
        seen_pids.add(pid)
        t_rid, _, err, exe_name = get_process_integrity_info(pid)
        blocked = (err == ERROR_ACCESS_DENIED) or (t_rid is not None and t_rid > self_rid)
        if blocked:
            title = ""
            if hasattr(user32, "GetWindowTextW"):
                tbuf = ctypes.create_unicode_buffer(128)
                if user32.GetWindowTextW(hwnd, tbuf, 128) > 0:
                    title = tbuf.value.strip()
            target_desc = exe_name or title or f"pid={pid}"
            if exe_name and title and exe_name.lower() not in title.lower():
                target_desc = f"{exe_name} ({title})"
            t_lbl = "High/Admin (access denied)" if err == ERROR_ACCESS_DENIED and t_rid is None else _integrity_label(t_rid)
            return (
                False,
                f"Windows UIPI blocked: target window '{target_desc}' runs at {t_lbl}, "
                f"higher than SkyDuplex ({_integrity_label(self_rid)}, UIAccess=0). "
                "Please take over this step manually or click 'Restart as Admin' in Settings.",
            )
    return (True, "")


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


_DPI_INITIALIZED = False
_DPI_MODE = "per_monitor_v2"


def set_windows_dpi_mode(mode: str) -> str:
    """Configure Windows DPI awareness mode (`per_monitor_v2` | `system` | `auto`)."""
    global _DPI_MODE, _DPI_INITIALIZED
    normalized = (mode or "per_monitor_v2").strip().lower()
    if normalized not in ("per_monitor_v2", "system", "auto"):
        normalized = "per_monitor_v2"
    _DPI_MODE = normalized
    _DPI_INITIALIZED = False
    enable_windows_dpi_awareness()
    return _DPI_MODE


def enable_windows_dpi_awareness() -> None:
    """Enable Per-Monitor DPI Awareness v2 on Windows so physical pixels == SendInput coordinates."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    if _DPI_MODE in ("per_monitor_v2", "auto"):
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            if hasattr(user32, "SetProcessDpiAwarenessContext"):
                if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4 & ((1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1))):
                    return
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
            return
        except Exception:
            pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
    except Exception:
        pass


def get_windows_dpi_scale(hwnd: int | None = None) -> float:
    """Return active Windows DPI scale factor (e.g. 1.0, 1.25, 1.5, 2.0)."""
    if sys.platform != "win32":
        return 1.0
    enable_windows_dpi_awareness()
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        dpi = 0
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            dpi = int(user32.GetDpiForWindow(ctypes.c_void_p(int(hwnd))) or 0)
        if dpi <= 0 and hasattr(user32, "GetDpiForSystem"):
            dpi = int(user32.GetDpiForSystem() or 0)
        if dpi > 40:
            return round(max(1.0, min(4.0, dpi / 96.0)), 2)
    except Exception:
        pass
    return 1.0


def get_windows_monitors() -> list[dict[str, Any]]:
    """Return physical monitor geometries on Windows for multi-monitor & high-DPI alignment."""
    enable_windows_dpi_awareness()
    dpi_scale = get_windows_dpi_scale(None)
    try:
        import mss  # type: ignore[import-not-found]

        mss_ctor = getattr(mss, "MSS", mss.mss)
        with mss_ctor() as sct:
            mons: list[dict[str, Any]] = []
            for idx, mon in enumerate(sct.monitors[1:], start=1):
                left = int(mon.get("left", 0))
                top = int(mon.get("top", 0))
                width = int(mon.get("width", 0))
                height = int(mon.get("height", 0))
                mons.append(
                    {
                        "index": idx,
                        "left": left,
                        "top": top,
                        "width": width,
                        "height": height,
                        "isPrimary": left == 0 and top == 0,
                        "dpiScale": dpi_scale,
                    }
                )
            if mons:
                return mons
    except Exception:
        pass
    ox, oy, pw, ph = get_windows_primary_bounds()
    return [
        {
            "index": 1,
            "left": ox,
            "top": oy,
            "width": pw,
            "height": ph,
            "isPrimary": True,
            "dpiScale": dpi_scale,
        }
    ]


def get_windows_active_window_context(*, include_monitors: bool = True) -> dict[str, Any]:
    """Inspect active foreground window, executable name, DPI scale, and virtual display bounds."""
    pbounds = get_windows_primary_bounds()
    vbounds = get_windows_virtual_bounds()
    ctx: dict[str, Any] = {
        "activeApp": "",
        "windowTitle": "",
        "pid": 0,
        "dpiMode": _DPI_MODE,
        "dpiScale": get_windows_dpi_scale(None),
        "primaryBounds": list(pbounds),
        "virtualBounds": list(vbounds),
        "monitors": get_windows_monitors() if include_monitors else [],
    }
    if sys.platform != "win32":
        return ctx
    try:
        _, _, user32, _, _ = _get_uipi_dlls()
        if user32 is None or not hasattr(user32, "GetForegroundWindow"):
            return ctx
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return ctx
        ctx["dpiScale"] = get_windows_dpi_scale(hwnd)
        if hasattr(user32, "GetWindowTextW"):
            buf = ctypes.create_unicode_buffer(256)
            if user32.GetWindowTextW(hwnd, buf, 256) > 0:
                ctx["windowTitle"] = buf.value.strip()
        if hasattr(user32, "GetWindowThreadProcessId"):
            pid_val = ctypes.c_uint32(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            ctx["pid"] = pid
            if pid > 0:
                _, _, _, exe_name = get_process_integrity_info(pid)
                if exe_name:
                    ctx["activeApp"] = exe_name
        if not ctx["activeApp"] and ctx["windowTitle"]:
            ctx["activeApp"] = ctx["windowTitle"][:64]
    except Exception:
        pass
    return ctx


def get_windows_primary_bounds() -> tuple[int, int, int, int]:
    """Return `(0, 0, width, height)` of the primary Windows display in physical pixels."""
    if sys.platform != "win32":
        sim = os.environ.get("MINISKYDIVE_PRIMARY_BOUNDS", "").strip().lower()
        if "x" in sim:
            try:
                sw, sh = (int(p) for p in sim.split("x", 1))
                if sw > 0 and sh > 0:
                    return (0, 0, sw, sh)
            except Exception:
                pass
        return (0, 0, 1920, 1080)
    enable_windows_dpi_awareness()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    w = max(1, int(user32.GetSystemMetrics(SM_CXSCREEN)))
    h = max(1, int(user32.GetSystemMetrics(SM_CYSCREEN)))
    return (0, 0, w, h)


def get_windows_virtual_bounds() -> tuple[int, int, int, int]:
    """Return `(vx, vy, vw, vh)` across the entire Windows virtual desktop."""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    enable_windows_dpi_awareness()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if vw <= 0 or vh <= 0:
        return get_windows_primary_bounds()
    return (vx, vy, vw, vh)


def check_windows_permissions() -> dict[str, Any]:
    """Report Windows Win32 availability and primary screen dimensions."""
    info: dict[str, Any] = {
        "platform": sys.platform,
        "win32_available": sys.platform == "win32",
        "screen_recording": False,
        "accessibility": False,
        "logical_width": None,
        "logical_height": None,
    }
    if sys.platform != "win32":
        return info
    try:
        _, _, w, h = get_windows_primary_bounds()
        info["screen_recording"] = True
        info["accessibility"] = True
        info["logical_width"] = float(w)
        info["logical_height"] = float(h)
    except Exception as exc:
        info["win32_error"] = str(exc)
    return info


def recent_synthetic_esc(window_s: float = 0.20) -> bool:
    return (time.monotonic() - _LAST_SYNTHETIC_ESC_AT) <= window_s


_TLS_CAPTURE = threading.local()
_DXGI_CAMERA: Any | None = None
_DXGI_INIT_ATTEMPTED: bool = False


def _try_capture_dxgi() -> Image.Image | None:
    """Optional DXGI Desktop Duplication fast path (~2–5ms) via `bettercam` or `dxcam` when installed."""
    global _DXGI_CAMERA, _DXGI_INIT_ATTEMPTED
    if sys.platform != "win32":
        return None
    backend = os.environ.get("SKYDIVE_WIN_CAPTURE_BACKEND", "auto").strip().lower()
    if backend in ("mss", "gdi"):
        return None
    if not _DXGI_INIT_ATTEMPTED:
        _DXGI_INIT_ATTEMPTED = True
        for mod_name in ("bettercam", "dxcam"):
            try:
                mod = __import__(mod_name)
                cam = mod.create(output_color="RGB")
                if cam is not None:
                    _DXGI_CAMERA = cam
                    break
            except Exception:
                continue
    if _DXGI_CAMERA is None:
        return None
    try:
        arr = _DXGI_CAMERA.grab()
        if arr is not None:
            return Image.fromarray(arr, mode="RGB")
    except Exception:
        return None
    return None


def _get_thread_mss(mss_ctor: Any) -> Any:
    """Reuse one `mss` capture context per thread (auto-invalidates if `mss_ctor` changes in tests)."""
    cached_id = getattr(_TLS_CAPTURE, "mss_ctor_id", None)
    cached_sct = getattr(_TLS_CAPTURE, "mss_sct", None)
    if cached_sct is not None and cached_id == id(mss_ctor):
        return cached_sct
    if cached_sct is not None:
        try:
            cached_sct.close()
        except Exception:
            pass
    sct = mss_ctor()
    _TLS_CAPTURE.mss_ctor_id = id(mss_ctor)
    _TLS_CAPTURE.mss_sct = sct
    return sct


def capture_windows_screen(*, max_edge: int = 1280, jpeg_quality: int = 65, seq: int = 0) -> ScreenFrame:
    """Capture the primary Windows display via optional DXGI (`bettercam`/`dxcam`), cached `mss`, or GDI `BitBlt`."""
    if sys.platform != "win32" and os.environ.get("MINISKYDIVE_ALLOW_MSS_SIM") != "1":
        raise RuntimeError("capture_windows_screen is only available on Windows")
    enable_windows_dpi_awareness()

    rgb: Image.Image | None = _try_capture_dxgi()
    if rgb is None:
        try:
            import mss  # type: ignore[import-not-found]

            mss_ctor = getattr(mss, "MSS", mss.mss)
            sct = _get_thread_mss(mss_ctor)
            if len(sct.monitors) > 1:
                mon = next(
                    (m for m in sct.monitors[1:] if int(m.get("left", 0)) == 0 and int(m.get("top", 0)) == 0),
                    sct.monitors[1],
                )
            else:
                mon = sct.monitors[0]
            raw = sct.grab(mon)
            rgb = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception:
            # Invalidate cached handle on transient display/session change so next call recovers cleanly
            _TLS_CAPTURE.mss_sct = None
            _TLS_CAPTURE.mss_ctor_id = None
            rgb = None

    if rgb is None:
        _, _, w, h = get_windows_primary_bounds()
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            raise RuntimeError("Win32 GetDC(0) failed (desktop may be locked / UAC secure desktop active)")
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # negative = top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits_ptr = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(
            hdc_mem,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbmp or not bits_ptr.value:
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(0, hdc_screen)
            raise RuntimeError("Win32 CreateDIBSection failed")
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, 0, 0, SRCCOPY | CAPTUREBLT)
            if not ok:
                raise RuntimeError("Win32 BitBlt failed")
            buf_bytes = ctypes.string_at(bits_ptr.value, w * h * 4)
            rgb = Image.frombuffer("RGBA", (w, h), buf_bytes, "raw", "BGRA", 0, 1).convert("RGB")
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(0, hdc_screen)

    pw, ph = rgb.size
    longest = max(pw, ph)
    if max_edge > 0 and longest > max_edge:
        scale = max_edge / float(longest)
        out_w = max(2, int(round(pw * scale)))
        out_h = max(2, int(round(ph * scale)))
        rgb = rgb.resize((out_w, out_h), Image.Resampling.BILINEAR)
    else:
        out_w, out_h = pw, ph

    out_buf = io.BytesIO()
    # Single-pass JPEG (skip `optimize=True` two-pass Huffman scan) cuts encode time ~2x
    rgb.save(out_buf, format="JPEG", quality=max(20, min(95, int(jpeg_quality))))
    return ScreenFrame(jpeg_bytes=out_buf.getvalue(), width=out_w, height=out_h, seq=seq)


def map_windows_coords(
    x: int | float,
    y: int | float,
    *,
    frame: ScreenFrame | None,
    primary_bounds: tuple[int, int, int, int],
    coord_space: str = "pixel",
) -> tuple[int, int]:
    """Map model coordinates (`0..frame.width` or `0..1000`) to primary Windows display pixels."""
    ox, oy, pw, ph = primary_bounds
    pw, ph = max(1, pw), max(1, ph)
    if coord_space == "pixel" and frame is not None and frame.width > 0 and frame.height > 0:
        # The wire protocol maps 1000 to the last pixel, not the frame extent.
        # Use the same inclusive interval on both sides so 1:1 maps are exact.
        nx = max(0.0, min(1.0, float(x) / max(1, frame.width - 1)))
        ny = max(0.0, min(1.0, float(y) / max(1, frame.height - 1)))
    elif coord_space == "pixel":
        return (
            ox + max(0, min(pw - 1, int(round(float(x))))),
            oy + max(0, min(ph - 1, int(round(float(y))))),
        )
    else:
        nx = max(0.0, min(1.0, float(x) / 1000.0))
        ny = max(0.0, min(1.0, float(y) / 1000.0))
    return (
        ox + max(0, min(pw - 1, int(round(nx * (pw - 1))))),
        oy + max(0, min(ph - 1, int(round(ny * (ph - 1))))),
    )


def normalize_to_win32_absolute(
    px: int,
    py: int,
    virtual_bounds: tuple[int, int, int, int],
) -> tuple[int, int]:
    """Convert virtual-desktop pixel `(px, py)` into `0..65535` `MOUSEEVENTF_VIRTUALDESK` coordinates."""
    vx, vy, vw, vh = virtual_bounds
    vw, vh = max(2, vw), max(2, vh)
    ax = int(round(((px - vx) * 65535.0) / float(vw - 1)))
    ay = int(round(((py - vy) * 65535.0) / float(vh - 1)))
    return (max(0, min(65535, ax)), max(0, min(65535, ay)))


def scroll_pixels_to_ticks(delta_pixels: int) -> int:
    """Convert a protocol pixel scroll delta into Windows wheel notches (1..20).

    Mirrors the Linux executor's pixel->tick mapping (`agent/prompts.py` defines `scroll X Y DX DY`
    in pixels). Small deltas (<= 20) are treated as one notch per unit; larger pixel deltas are
    converted at ~60 px per notch and capped at 20 notches per event.
    """
    n = abs(int(delta_pixels))
    if n == 0:
        return 0
    return max(1, min(20, n if n <= 20 else max(1, n // 60)))


def resolve_windows_vk(key_name: str, *, in_combo: bool = False) -> int | None:
    """Resolve a key name into a Win32 Virtual-Key code (`VK_*`)."""
    k = key_name.strip().lower()
    if not k:
        return None
    # On Windows, models often emit `cmd+c`/`cmd+v`/`cmd+a` out of habit; map `cmd`/`command` in combos
    # to `VK_CONTROL` unless it is a Windows-shell shortcut (`cmd+d`, `cmd+e`), while standalone `cmd` opens Start.
    if k in ("cmd", "command"):
        return 0x11 if in_combo else 0x5B
    if k in WINDOWS_VK:
        return WINDOWS_VK[k]
    if len(k) == 1 and "a" <= k <= "z":
        return ord(k.upper())
    if len(k) == 1 and "0" <= k <= "9":
        return ord(k)
    return None


def _find_windows_shortcut(name: str) -> str | None:
    """Search Windows Start Menu `.lnk` entries and common Program Files directories."""
    target_low = name.strip().lower()
    if not target_low:
        return None
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
    ]
    best_partial: str | None = None
    for root in roots:
        if not str(root) or not root.is_dir():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                stem = lnk.stem.lower()
                if stem == target_low:
                    return str(lnk)
                if best_partial is None and target_low in stem:
                    best_partial = str(lnk)
        except OSError:
            continue
    return best_partial


class WindowsExecutor:
    """Real Windows 10/11 desktop executor via Win32 `SendInput`."""

    def __init__(self, *, app_open_wait_ms: int = 200, coord_space: str = "pixel") -> None:
        self.app_open_wait_ms = app_open_wait_ms
        self.coord_space = coord_space

    def _send_inputs(self, items: list[_INPUT]) -> None:
        if not items or sys.platform != "win32":
            return
        arr = (_INPUT * len(items))(*items)
        sent = ctypes.windll.user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT))  # type: ignore[attr-defined]
        if sent == 0:
            raise RuntimeError("Win32 SendInput returned 0 (target window may be running elevated as Administrator)")

    def _mouse_input(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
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

    def _vk_input(self, vk: int, *, up: bool = False) -> _INPUT:
        global _LAST_SYNTHETIC_ESC_AT
        if vk == 0x1B:
            _LAST_SYNTHETIC_ESC_AT = time.monotonic()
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

    def _unicode_inputs(self, text: str) -> list[_INPUT]:
        """Encode arbitrary Unicode (including CJK & surrogate-pair emoji) into `KEYEVENTF_UNICODE` events."""
        events: list[_INPUT] = []
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                events.append(self._vk_input(0x0D, up=False))
                events.append(self._vk_input(0x0D, up=True))
                continue
            if ch == "\t":
                events.append(self._vk_input(0x09, up=False))
                events.append(self._vk_input(0x09, up=True))
                continue
            utf16 = ch.encode("utf-16-le")
            for i in range(0, len(utf16), 2):
                unit = int.from_bytes(utf16[i : i + 2], "little")
                down = _INPUT()
                down.type = INPUT_KEYBOARD
                down.u.ki = _KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=SYNTHETIC_WIN_TAG)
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

    def _move_abs(self, px: int, py: int) -> None:
        ax, ay = normalize_to_win32_absolute(px, py, get_windows_virtual_bounds())
        self._send_inputs([self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)])

    def _exec_win32_sync(self, cmd: ActionCommand, frame: ScreenFrame | None) -> None:
        enable_windows_dpi_awareness()
        verb = cmd.verb.lower()
        pbounds = get_windows_primary_bounds()
        vbounds = get_windows_virtual_bounds()

        def _pt(rx: Any, ry: Any) -> tuple[int, int]:
            return map_windows_coords(rx, ry, frame=frame, primary_bounds=pbounds, coord_space=self.coord_space)

        def _cmd_pt(x_key: str = "x", y_key: str = "y", dx_key: str = "display_x", dy_key: str = "display_y") -> tuple[int, int]:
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
            try:
                steps = 14
                for i in range(1, steps + 1):
                    t = i / float(steps)
                    ix = int(round(x1 + (x2 - x1) * t))
                    iy = int(round(y1 + (y2 - y1) * t))
                    ax, ay = normalize_to_win32_absolute(ix, iy, vbounds)
                    self._send_inputs([self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)])
                    time.sleep(0.01)
            finally:
                self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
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
                pts = [(cx + r * math.cos(2 * math.pi * i / segs), cy + r * math.sin(2 * math.pi * i / segs)) for i in range(segs + 1)]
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
                try:
                    for fx, fy in pts[1:]:
                        ax, ay = normalize_to_win32_absolute(int(round(fx)), int(round(fy)), vbounds)
                        self._send_inputs([self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)])
                        time.sleep(0.006)
                finally:
                    self._send_inputs([self._mouse_input(MOUSEEVENTF_LEFTUP)])
            return

        if verb == "scroll":
            px, py = _cmd_pt()
            _guard_uipi(px, py)
            self._move_abs(px, py)
            dx = int(cmd.args.get("dx", 0))
            dy = int(cmd.args.get("dy", 0))
            events: list[_INPUT] = []
            # Protocol convention (agent/prompts.py): DY>0 scrolls DOWN, DY<0 scrolls UP, DX>0 scrolls RIGHT
            # (pixels). Windows wheel deltas are positive for "rotated forward, away from the user"
            # (= scroll UP), so the vertical sign is flipped; MOUSEEVENTF_HWHEEL positive = tilted right.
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
            # Pace Unicode key events in small batches (16 events = 8 UTF-16 units) so Electron /
            # Chromium contenteditable editors & Chinese IME pipelines never drop rapid bursts.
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
            try:
                for vk in vks:
                    self._send_inputs([self._vk_input(vk, up=False)])
                    pressed.append(vk)
                    time.sleep(0.006)
            finally:
                for vk in reversed(pressed):
                    self._send_inputs([self._vk_input(vk, up=True)])
            return

    async def _open_app(self, raw_name: str) -> None:
        cleaned = raw_name.strip().strip('"').strip("'")
        if not cleaned:
            return
        mapped = WINDOWS_APP_ALIASES.get(cleaned.lower(), WINDOWS_APP_ALIASES.get(cleaned, cleaned))
        # Direct URI scheme (e.g. `ms-settings:`)
        if mapped.endswith(":") or "://" in mapped:
            os.startfile(mapped)  # type: ignore[attr-defined]
            if self.app_open_wait_ms > 0:
                await asyncio.sleep(self.app_open_wait_ms / 1000.0)
            return

        target: str | None = shutil.which(mapped)
        if not target and not mapped.lower().endswith(".exe"):
            target = shutil.which(mapped + ".exe")
        if not target:
            target = _find_windows_shortcut(mapped) or _find_windows_shortcut(cleaned)

        if target:
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            proc = await asyncio.create_subprocess_exec(
                "cmd.exe",
                "/c",
                "start",
                "",
                mapped,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            rc = await proc.wait()
            if rc != 0:
                raise RuntimeError(f"Failed to open Windows application {raw_name!r}")
        if self.app_open_wait_ms > 0:
            await asyncio.sleep(self.app_open_wait_ms / 1000.0)

    async def _open_url(self, raw_url: str) -> None:
        url = raw_url.strip()
        if not url:
            return
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
            url = "https://" + url
        if hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            webbrowser.open(url)
        if self.app_open_wait_ms > 0:
            await asyncio.sleep(self.app_open_wait_ms / 1000.0)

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
