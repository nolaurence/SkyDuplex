"""Windows Win32 底层常量、64 位安全 ctypes 结构体与 DLL 原型管理模块。

本模块负责：
- 集中定义 `SendInput`、虚拟桌面坐标、GDI 截屏、进程令牌与 UIPI 完整性级别相关 Win32 常量
- 定义 64 位安全的 `ctypes.Structure` / `ctypes.Union`（保证 64 位 Python 下 `sizeof(_INPUT) == 40`）
- 惰性初始化私有 `WinDLL(..., use_last_error=True)` 实例并声明显式 64 位 `argtypes`/`restype` 原型，避免句柄截断
- 提供与 `windows_executor` 门面协同的钩子解析工具，确保测试对门面模块的 monkeypatch 始终生效
"""
from __future__ import annotations

import ctypes
import sys
from typing import Any

_ORIG_SYS = sys
_ORIG_CTYPES = ctypes

# 用于标识 SkyDuplex 自身合成键鼠事件的附加标记（"SKYD"）
SYNTHETIC_WIN_TAG = 0x534B5944

# Win32 SendInput 输入类型常量
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

# Win32 鼠标事件标志位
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

# Win32 键盘事件标志位
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

# Win32 GetSystemMetrics 屏幕与虚拟桌面索引
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Win32 GDI 截屏常量
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0

# Win32 鼠标滚轮单刻度增量
WHEEL_DELTA = 120

# Win32 进程令牌与 UIPI 完整性级别常量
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

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    """Win32 MOUSEINPUT 结构体。"""

    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    """Win32 KEYBDINPUT 结构体。"""

    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    """Win32 HARDWAREINPUT 结构体。"""

    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    """Win32 INPUT 联合体。"""

    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    """Win32 INPUT 结构体（64 位下为 40 字节，32 位下为 28 字节）。"""

    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _INPUT_UNION),
    ]


class _POINT(ctypes.Structure):
    """Win32 POINT 坐标结构体。"""

    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    """Win32 RECT 矩形区域结构体。"""

    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _GUITHREADINFO(ctypes.Structure):
    """Win32 GUITHREADINFO 结构体，用于快速检测原生焦点与插入符状态。"""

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
    """Win32 SID_AND_ATTRIBUTES 结构体。"""

    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_uint32)]


class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
    """Win32 TOKEN_MANDATORY_LABEL 结构体。"""

    _fields_ = [("Label", _SID_AND_ATTRIBUTES)]


class _BITMAPINFOHEADER(ctypes.Structure):
    """Win32 BITMAPINFOHEADER 结构体，用于 DIB 截屏。"""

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
    """Win32 BITMAPINFO 结构体，用于 CreateDIBSection。"""

    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


_UIPI_DLL_CACHE: tuple[Any, Any, Any, Any] | None = None


def _facade_module() -> Any | None:
    """获取已加载的 `windows_executor` 门面模块对象。"""
    return _ORIG_SYS.modules.get("skydive_agent.actions.windows_executor")


def _facade_get(name: str, fallback: Any) -> Any:
    """优先从 `windows_executor` 门面读取同名属性，未加载时回退到 `fallback`。"""
    mod = _facade_module()
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def _facade_set(name: str, value: Any) -> None:
    """若 `windows_executor` 门面已加载，同步更新其上的状态属性。"""
    mod = _facade_module()
    if mod is not None:
        setattr(mod, name, value)


def _resolve_hook(name: str, current_local: Any, original: Any) -> Any:
    """解析可能被测试 monkeypatch 的函数或模块引用。

    - 若调用方直接 patch 了当前子模块中的对象，优先返回子模块当前绑定；
    - 否则若 `windows_executor` 门面上存在同名属性（含测试对门面的 patch），返回门面绑定。
    """
    if current_local is not original:
        return current_local
    return _facade_get(name, current_local)


def _configure_uipi_dll_prototypes(kernel32: Any, advapi32: Any, user32: Any, shell32: Any) -> None:
    """为私有 WinDLL 实例声明显式 64 位安全的 argtypes/restype 原型（避免 HANDLE/HWND/PSID 截断）。"""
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


_ORIG_CONFIGURE_UIPI_DLL_PROTOTYPES = _configure_uipi_dll_prototypes


def _get_uipi_dlls() -> tuple[Any, Any, Any, Any, bool]:
    """返回 `(kernel32, advapi32, user32, shell32, use_ctypes_last_error)`。

    在真实 Windows 环境下惰性创建带 `use_last_error=True` 和显式 64 位原型的私有 `WinDLL`；
    在单元测试中若 `ctypes.windll` 被替换为伪造对象，则自动透传该伪造对象。
    """
    global _UIPI_DLL_CACHE
    ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
    windll = getattr(ct, "windll", None)
    win_dll_cls = getattr(ct, "WinDLL", None)
    lib_loader_cls = getattr(ct, "LibraryLoader", None)
    is_real_windll = (
        win_dll_cls is not None
        and lib_loader_cls is not None
        and isinstance(windll, lib_loader_cls)
    )
    if is_real_windll:
        cache = _facade_get("_UIPI_DLL_CACHE", _UIPI_DLL_CACHE)
        if cache is None:
            k32 = win_dll_cls("kernel32", use_last_error=True)
            a32 = win_dll_cls("advapi32", use_last_error=True)
            u32 = win_dll_cls("user32", use_last_error=True)
            s32 = win_dll_cls("shell32", use_last_error=True)
            cfg_fn = _resolve_hook(
                "_configure_uipi_dll_prototypes",
                _configure_uipi_dll_prototypes,
                _ORIG_CONFIGURE_UIPI_DLL_PROTOTYPES,
            )
            cfg_fn(k32, a32, u32, s32)
            cache = (k32, a32, u32, s32)
            _UIPI_DLL_CACHE = cache
            _facade_set("_UIPI_DLL_CACHE", cache)
        k32, a32, u32, s32 = cache
        return (k32, a32, u32, s32, True)

    return (
        getattr(windll, "kernel32", None),
        getattr(windll, "advapi32", None),
        getattr(windll, "user32", None),
        getattr(windll, "shell32", None),
        False,
    )


def _last_win32_error(kernel32: Any, use_ctypes_last_error: bool, default: int = 0) -> int:
    """获取最近一次 Win32 API 错误码。"""
    ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
    if use_ctypes_last_error and hasattr(ct, "get_last_error"):
        return int(ct.get_last_error())
    if kernel32 is not None and hasattr(kernel32, "GetLastError"):
        return int(kernel32.GetLastError())
    return default
