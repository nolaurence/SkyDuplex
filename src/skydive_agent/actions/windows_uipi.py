"""Windows UIPI 权限预检、进程完整性检测、UAC 提权重启与窗口焦点管理模块。

本模块负责：
- 查询当前或目标进程的 Mandatory Integrity Level（RID）及 UIAccess 权限位
- 在调用 `SendInput` 前对目标坐标命中窗口或前景窗口执行 UIPI 预检，防止高权限窗口静默吞掉输入
- 提供 UAC 管理员提权重启（`ShellExecuteW(..., "runas", ...)`）
- 快速检测焦点是否在非 SkyDuplex 的可编辑文本框内，并在键盘动作前将焦点从自身浮窗让渡给下方用户窗口
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from typing import Any

from .windows_win32 import (
    ERROR_ACCESS_DENIED,
    GA_ROOT,
    PROCESS_QUERY_LIMITED_INFORMATION,
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_LOW_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    SECURITY_MANDATORY_SYSTEM_RID,
    TOKEN_INFORMATION_INTEGRITY_LEVEL,
    TOKEN_INFORMATION_UIACCESS,
    TOKEN_QUERY,
    _GUITHREADINFO,
    _POINT,
    _TOKEN_MANDATORY_LABEL,
    _get_uipi_dlls as _win32_get_uipi_dlls,
    _last_win32_error,
    _resolve_hook,
)

_ORIG_SYS = sys
_ORIG_GET_UIPI_DLLS = _win32_get_uipi_dlls
_get_uipi_dlls = _win32_get_uipi_dlls


class WindowsUIPIError(RuntimeError):
    """在调用 `SendInput` 前检测到 Windows UIPI 会静默丢弃高完整性目标窗口输入时抛出。"""


# SkyDuplex 自身壳层可执行文件及桌面外壳忽略类名
_OWN_SHELL_EXES = frozenset({"skyduplex.exe", "miniskydive.exe", "electron.exe"})
_SHELL_IGNORE_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})
_GW_HWNDNEXT = 2
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000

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


def _integrity_label(rid: int | None) -> str:
    """将 Windows 强制完整性级别 RID 格式化为可读标签。"""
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


def _read_token_integrity_and_uiaccess(
    token_handle: int,
    *,
    kernel32: Any = None,
    advapi32: Any = None,
    use_ctypes_last_error: bool | None = None,
) -> tuple[int | None, bool, int]:
    """从已打开的 Win32 进程令牌句柄读取 `(integrity_rid, uiaccess, last_error)`。"""
    if kernel32 is None or advapi32 is None or use_ctypes_last_error is None:
        get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
        k32, a32, _, _, use_le = get_dlls()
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
        ok = advapi32.GetTokenInformation(
            token_handle,
            TOKEN_INFORMATION_INTEGRITY_LEVEL,
            buf,
            needed.value,
            ctypes.byref(needed),
        )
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


_ORIG_READ_TOKEN_INTEGRITY = _read_token_integrity_and_uiaccess


def get_process_integrity_info(pid: int | None = None) -> tuple[int | None, bool, int, str]:
    """查询指定 `pid`（`None` 表示当前进程）的 `(integrity_rid, uiaccess, win32_err, exe_basename)`。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return (None, False, 0, "")
    get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
    kernel32, advapi32, _, _, use_le = get_dlls()
    if kernel32 is None or advapi32 is None:
        return (None, False, 0, "")
    if not all(hasattr(kernel32, fn) for fn in ("OpenProcess", "CloseHandle", "GetCurrentProcess")) or not hasattr(
        advapi32, "OpenProcessToken"
    ):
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
        read_fn = _resolve_hook(
            "_read_token_integrity_and_uiaccess",
            _read_token_integrity_and_uiaccess,
            _ORIG_READ_TOKEN_INTEGRITY,
        )
        rid, uiaccess, err = read_fn(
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


_ORIG_GET_PROCESS_INTEGRITY_INFO = get_process_integrity_info


def is_windows_admin_or_high_integrity() -> bool:
    """判断当前进程是否运行在 Windows High/System 完整性级别或持有 UIAccess=1。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return False
    info_fn = _resolve_hook(
        "get_process_integrity_info",
        get_process_integrity_info,
        _ORIG_GET_PROCESS_INTEGRITY_INFO,
    )
    rid, uiaccess, _, _ = info_fn(None)
    if uiaccess:
        return True
    return rid is not None and rid >= SECURITY_MANDATORY_HIGH_RID


def relaunch_windows_as_admin(executable: str | None = None, args: list[str] | None = None) -> bool:
    """调用 Windows UAC（`ShellExecuteW(..., 'runas', ...)`）以管理员权限重新启动进程。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return False
    get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
    _, _, _, shell32, _ = get_dlls()
    if shell32 is None or not hasattr(shell32, "ShellExecuteW"):
        return False
    exe = executable or getattr(s, "executable", sys.executable)
    arg_list = list(getattr(s, "argv", [])) if args is None else list(args)
    params = subprocess.list2cmdline(arg_list) if arg_list else ""
    rc = int(shell32.ShellExecuteW(None, "runas", exe, params, None, 1) or 0)
    return rc > 32


def _activate_window_reliably(
    user32: Any,
    kernel32: Any,
    h_fg: int,
    h_target: int,
) -> bool:
    """通过 `AttachThreadInput` 绕过前台焦点锁，将前台焦点可靠切换至目标窗口 `h_target`。"""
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
        # 即使 SetForegroundWindow 返回 0，若 BringWindowToTop 已使目标成为前景窗口仍视为成功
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


_ORIG_ACTIVATE_WINDOW_RELIABLY = _activate_window_reliably


def has_windows_focused_text_input() -> bool:
    """快速检测当前是否有一个非 SkyDuplex 的可编辑文本输入框持有 Windows 键盘焦点。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return False
    try:
        get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
        _, _, user32, _, _ = get_dlls()
        if user32 is None or not hasattr(user32, "GetForegroundWindow"):
            return False
        h_fg = int(user32.GetForegroundWindow() or 0)
        if not h_fg:
            return False
        fg_pid_val = ctypes.c_uint32(0)
        fg_tid = int(user32.GetWindowThreadProcessId(h_fg, ctypes.byref(fg_pid_val)) or 0)
        fg_pid = int(fg_pid_val.value)
        if fg_pid:
            info_fn = _resolve_hook(
                "get_process_integrity_info",
                get_process_integrity_info,
                _ORIG_GET_PROCESS_INTEGRITY_INFO,
            )
            _, _, _, fg_exe = info_fn(fg_pid)
            if fg_exe.lower() in _OWN_SHELL_EXES:
                return False

        # 1. 快速 Win32 GetGUIThreadInfo 检测（~0.1ms）：覆盖原生 Win32/RichEdit/Scintilla 插入符与焦点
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

        # 2. 可选 UIA GetFocusedControl 检测：覆盖 Chromium / Electron / WinUI / WPF / 微信输入框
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
    """若 SkyDuplex 自身浮窗持有键盘焦点，则自动将焦点让渡给 Z 序中其下方的首个可见用户窗口。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return False
    get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
    kernel32, _, user32, _, _ = get_dlls()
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
    info_fn = _resolve_hook(
        "get_process_integrity_info",
        get_process_integrity_info,
        _ORIG_GET_PROCESS_INTEGRITY_INFO,
    )
    _, _, _, fg_exe = info_fn(fg_pid)
    if fg_exe.lower() not in _OWN_SHELL_EXES:
        return False

    # 若用户显式聚焦在设置或确认对话框上，则不抢夺焦点
    if hasattr(user32, "GetWindowTextW"):
        tbuf = ctypes.create_unicode_buffer(128)
        if user32.GetWindowTextW(h_fg, tbuf, 128) > 0:
            fg_title = tbuf.value.strip()
            if "设置" in fg_title or "确认" in fg_title:
                return False

    activate_fn = _resolve_hook(
        "_activate_window_reliably",
        _activate_window_reliably,
        _ORIG_ACTIVATE_WINDOW_RELIABLY,
    )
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
            _, _, _, cand_exe = info_fn(cand_pid)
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
            if activate_fn(user32, kernel32, h_fg, cur):
                return True
        except Exception:
            pass
        cur = int(user32.GetWindow(cur, _GW_HWNDNEXT) or 0)
    return False


def check_windows_uipi_target(px: int | None = None, py: int | None = None) -> tuple[bool, str]:
    """检查目标窗口是否因 Windows UIPI 而拦截 `SendInput`。

    当提供 `(px, py)` 时同时检查命中子窗口（`WindowFromPoint`）与顶层根窗口（`GetAncestor(..., GA_ROOT)`）；
    纯键盘输入（未提供坐标）时检查当前前景窗口。
    """
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return (True, "")
    get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
    _, _, user32, _, _ = get_dlls()
    if user32 is None or not hasattr(user32, "GetWindowThreadProcessId"):
        return (True, "")

    info_fn = _resolve_hook(
        "get_process_integrity_info",
        get_process_integrity_info,
        _ORIG_GET_PROCESS_INTEGRITY_INFO,
    )
    self_rid, self_uiaccess, _, _ = info_fn(None)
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
        t_rid, _, err, exe_name = info_fn(pid)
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
