"""Windows 执行器（`windows_executor` 及其拆分子模块）关键边界单元测试。

覆盖三大核心高风险场景：
1. 多屏高 DPI 坐标映射与 `MOUSEEVENTF_VIRTUALDESK` 归一化精度边界
2. Windows UIPI 权限拦截、降级判断、`SendInput` 返回 0 诊断与 UAC 管理员提权重启
3. 锁屏 / 切屏 / 安全桌面恢复、GDI/MSS 异常降级、显示拓扑热切换与异常防卡键安全退出
4. 拆解后门面模块（`windows_executor`）的 100% 符号重导出与 monkeypatch 穿透兼容性
"""
from __future__ import annotations

import asyncio
import ctypes
import io
import os
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from skydive_agent.actions import (
    windows_apps,
    windows_executor as win_mod,
    windows_input,
    windows_screen,
    windows_uipi,
    windows_win32,
)
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.actions.windows_executor import (
    ERROR_ACCESS_DENIED,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_KEYUP,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_VIRTUALDESK,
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
    WindowsExecutor,
    WindowsUIPIError,
    _INPUT,
    capture_windows_screen,
    check_windows_permissions,
    check_windows_uipi_target,
    enable_windows_dpi_awareness,
    get_process_integrity_info,
    get_windows_active_window_context,
    get_windows_dpi_scale,
    get_windows_monitors,
    get_windows_primary_bounds,
    get_windows_virtual_bounds,
    has_windows_focused_text_input,
    is_windows_admin_or_high_integrity,
    map_windows_coords,
    normalize_to_win32_absolute,
    relaunch_windows_as_admin,
    set_windows_dpi_mode,
)
from skydive_agent.types import ActionCommand, ScreenFrame


class _ConfigurableWin32Fake:
    """可编程 Win32 仿真环境，覆盖多屏几何、DPI、UIPI、GDI 截屏与 SendInput 失败注入。"""

    def __init__(
        self,
        *,
        primary_size: tuple[int, int] = (3840, 2160),
        virtual_bounds: tuple[int, int, int, int] = (0, 0, 3840, 2160),
        system_dpi: int = 144,
        window_dpis: dict[int, int] | None = None,
    ) -> None:
        self.primary_w, self.primary_h = primary_size
        self.vx, self.vy, self.vw, self.vh = virtual_bounds
        self.system_dpi = system_dpi
        self.window_dpis: dict[int, int] = dict(window_dpis or {})
        self.dpi_calls: list[str] = []

        self.hit_hwnd = 1001
        self.root_hwnd = 1000
        self.fg_hwnd = 1000
        self.hwnd_pids: dict[int, int] = {1001: 4242, 1000: 4242}
        self.hwnd_titles: dict[int, str] = {1001: "ElevatedChild", 1000: "ElevatedRoot"}

        self.sent_inputs: list[dict[str, Any]] = []
        self.send_input_return: int | None = None  # None 表示正常返回 count
        self.send_input_hook: Any = None  # 可选回调 (call_idx, count, items) -> int

        self.get_dc_ok = True
        self.create_compat_dc_ok = True
        self.create_dib_ok = True
        self.bitblt_ok = True
        self.gdi_allocs: list[str] = []
        self.gdi_releases: list[str] = []
        self._dib_buf = ctypes.create_string_buffer(max(4, self.primary_w * self.primary_h * 4))
        self.fill_dib_bgra((180, 120, 60, 255))

        self.shell_rc = 42
        self.shell_calls: list[tuple[Any, str, str, str, Any, int]] = []
        self._send_call_count = 0

        env = self

        class _User32:
            def SetProcessDpiAwarenessContext(self, _ctx: Any) -> int:
                env.dpi_calls.append("per_monitor_v2")
                return 1

            def SetProcessDPIAware(self) -> int:
                env.dpi_calls.append("system")
                return 1

            def GetDpiForSystem(self) -> int:
                return env.system_dpi

            def GetDpiForWindow(self, hwnd: Any) -> int:
                val = int(getattr(hwnd, "value", hwnd) or 0)
                return env.window_dpis.get(val, 0)

            def GetSystemMetrics(self, idx: int) -> int:
                if idx == SM_CXSCREEN:
                    return env.primary_w
                if idx == SM_CYSCREEN:
                    return env.primary_h
                if idx == SM_XVIRTUALSCREEN:
                    return env.vx
                if idx == SM_YVIRTUALSCREEN:
                    return env.vy
                if idx == SM_CXVIRTUALSCREEN:
                    return env.vw
                if idx == SM_CYVIRTUALSCREEN:
                    return env.vh
                return 0

            def WindowFromPoint(self, _pt: Any) -> int:
                return env.hit_hwnd

            def GetAncestor(self, _hwnd: int, _flags: int) -> int:
                return env.root_hwnd

            def GetForegroundWindow(self) -> int:
                return env.fg_hwnd

            def GetWindowThreadProcessId(self, hwnd: int, pid_ptr: Any) -> int:
                p = ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_uint32))
                p[0] = int(env.hwnd_pids.get(int(hwnd), 0))
                return 101 if int(hwnd) else 0

            def GetWindowTextW(self, hwnd: int, buf: Any, _n: int) -> int:
                t = str(env.hwnd_titles.get(int(hwnd), ""))
                buf.value = t
                return len(t)

            def GetDC(self, _hwnd: int) -> int:
                if not env.get_dc_ok:
                    return 0
                env.gdi_allocs.append("dc_screen")
                return 11

            def ReleaseDC(self, _hwnd: int, _hdc: int) -> int:
                env.gdi_releases.append("dc_screen")
                return 1

            def SendInput(self, count: int, arr: Any, cb_size: int) -> int:
                assert cb_size == ctypes.sizeof(_INPUT)
                env._send_call_count += 1
                items: list[dict[str, Any]] = []
                for i in range(count):
                    item = arr[i]
                    if item.type == INPUT_MOUSE:
                        items.append(
                            {
                                "type": "mouse",
                                "dx": item.u.mi.dx,
                                "dy": item.u.mi.dy,
                                "data": item.u.mi.mouseData,
                                "flags": item.u.mi.dwFlags,
                            }
                        )
                    elif item.type == INPUT_KEYBOARD:
                        items.append(
                            {
                                "type": "key",
                                "vk": item.u.ki.wVk,
                                "scan": item.u.ki.wScan,
                                "flags": item.u.ki.dwFlags,
                            }
                        )
                if env.send_input_hook is not None:
                    rc = int(env.send_input_hook(env._send_call_count, count, items))
                    env.sent_inputs.extend(items)
                    return rc
                if env.send_input_return is not None:
                    return env.send_input_return
                env.sent_inputs.extend(items)
                return count

        class _Gdi32:
            def CreateCompatibleDC(self, _hdc: int) -> int:
                if not env.create_compat_dc_ok:
                    return 0
                env.gdi_allocs.append("dc_mem")
                return 22

            def CreateDIBSection(
                self, _hdc: int, _bmi: Any, _usage: int, bits_ptr_ref: Any, _sec: Any, _off: int
            ) -> int:
                if not env.create_dib_ok:
                    return 0
                env.gdi_allocs.append("dib")
                ptr_obj = ctypes.cast(bits_ptr_ref, ctypes.POINTER(ctypes.c_void_p))
                ptr_obj[0] = ctypes.addressof(env._dib_buf)
                return 33

            def SelectObject(self, _hdc: int, obj: int) -> int:
                return obj

            def BitBlt(self, *_args: Any) -> int:
                return 1 if env.bitblt_ok else 0

            def DeleteObject(self, _obj: int) -> int:
                env.gdi_releases.append("dib")
                return 1

            def DeleteDC(self, _hdc: int) -> int:
                env.gdi_releases.append("dc_mem")
                return 1

        class _Shcore:
            def SetProcessDpiAwareness(self, _level: int) -> int:
                env.dpi_calls.append("shcore_per_monitor")
                return 0

        class _Shell32:
            def ShellExecuteW(
                self, hwnd: Any, op: str, file: str, params: str, directory: Any, show: int
            ) -> int:
                env.shell_calls.append((hwnd, op, file, params, directory, show))
                return env.shell_rc

        self.windll = SimpleNamespace(
            user32=_User32(),
            gdi32=_Gdi32(),
            shcore=_Shcore(),
            shell32=_Shell32(),
        )

    def fill_dib_bgra(self, bgra: tuple[int, int, int, int]) -> None:
        needed = max(4, self.primary_w * self.primary_h * 4)
        if len(self._dib_buf) < needed:
            self._dib_buf = ctypes.create_string_buffer(needed)
        raw = bytes(bgra) * max(1, self.primary_w * self.primary_h)
        ctypes.memmove(self._dib_buf, raw, len(raw))


# ===========================================================================
# 1. 多屏高 DPI 坐标映射与虚拟桌面归一化边界
# ===========================================================================


@pytest.mark.parametrize(
    ("dpi", "expected_scale"),
    [
        (96, 1.0),
        (120, 1.25),
        (144, 1.5),
        (168, 1.75),
        (192, 2.0),
        (480, 4.0),  # 超高 DPI 上限裁剪为 4.0
        (20, 1.0),   # 异常过小 DPI 回退为 1.0
    ],
)
def test_dpi_scale_and_mixed_monitor_per_window_dpi(monkeypatch: Any, dpi: int, expected_scale: float) -> None:
    """验证 100%~200%+ 缩放系数、越界 DPI 裁剪及跨屏混合 DPI（不同窗口句柄返回不同缩放）。"""
    fake = _ConfigurableWin32Fake(
        primary_size=(3840, 2160),
        virtual_bounds=(-1920, -200, 5760, 2360),
        system_dpi=dpi,
        window_dpis={101: 144, 202: 96, 303: 168},
    )
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    win_mod._DPI_INITIALIZED = False

    assert get_windows_dpi_scale(None) == expected_scale
    assert get_windows_dpi_scale(101) == 1.5
    assert get_windows_dpi_scale(202) == 1.0
    assert get_windows_dpi_scale(303) == 1.75


def test_dpi_mode_switch_and_invalid_fallback(monkeypatch: Any) -> None:
    """验证 `set_windows_dpi_mode` 支持 `per_monitor_v2`/`system`/`auto` 与非法值安全回退。"""
    fake = _ConfigurableWin32Fake()
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)

    assert set_windows_dpi_mode("system") == "system"
    assert fake.dpi_calls[-1] == "system"

    assert set_windows_dpi_mode("invalid_mode") == "per_monitor_v2"
    assert fake.dpi_calls[-1] == "per_monitor_v2"

    # 已初始化时重复调用不重复触发底层 Win32 DPI API
    prev_len = len(fake.dpi_calls)
    enable_windows_dpi_awareness()
    assert len(fake.dpi_calls) == prev_len


def test_coord_mapping_4k_downsampled_corners_center_and_clamp() -> None:
    """验证 4K 主屏下 1280x720 降采样截图在 `pixel` 与 `1000` 空间中的四角、中心与越界裁剪。"""
    frame_720p = ScreenFrame(jpeg_bytes=b"", width=1280, height=720, seq=1)
    bounds_4k = (0, 0, 3840, 2160)

    # pixel 空间：四角精确对齐，中心无明显漂移，负值/越界稳定 clamp
    assert map_windows_coords(0, 0, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel") == (0, 0)
    assert map_windows_coords(1279, 0, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel") == (3839, 0)
    assert map_windows_coords(0, 719, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel") == (0, 2159)
    assert map_windows_coords(1279, 719, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel") == (3839, 2159)
    cx, cy = map_windows_coords(640, 360, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel")
    assert 1919 <= cx <= 1922 and 1079 <= cy <= 1082
    assert map_windows_coords(-500, -10, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel") == (0, 0)
    assert map_windows_coords(9999, 8888, frame=frame_720p, primary_bounds=bounds_4k, coord_space="pixel") == (3839, 2159)

    # 1000 归一化空间：四角、中心与越界 clamp
    assert map_windows_coords(0, 0, frame=frame_720p, primary_bounds=bounds_4k, coord_space="1000") == (0, 0)
    assert map_windows_coords(1000, 1000, frame=frame_720p, primary_bounds=bounds_4k, coord_space="1000") == (3839, 2159)
    assert map_windows_coords(500, 500, frame=frame_720p, primary_bounds=bounds_4k, coord_space="1000") == (1920, 1080)
    assert map_windows_coords(-20, 1500, frame=frame_720p, primary_bounds=bounds_4k, coord_space="1000") == (0, 2159)

    # frame=None 的 pixel 模式直接按主屏像素裁剪
    assert map_windows_coords(100.4, 200.6, frame=None, primary_bounds=bounds_4k, coord_space="pixel") == (100, 201)
    assert map_windows_coords(-5, 5000, frame=None, primary_bounds=bounds_4k, coord_space="pixel") == (0, 2159)


def test_negative_offset_secondary_monitor_and_virtualdesk_normalization() -> None:
    """验证左侧/上方负坐标副屏布局下 `MOUSEEVENTF_VIRTUALDESK` `0..65535` 归一化精度与边界。"""
    # 左副屏 1920x1080 在 (-1920, 0)，上偏移副屏顶部 Y=-200，主屏 4K (0, 0, 3840, 2160)
    # 虚拟桌面范围：X ∈ [-1920, 3839] (宽 5760)，Y ∈ [-200, 2159] (高 2360)
    vbounds = (-1920, -200, 5760, 2360)

    # 虚拟桌面左上角与右下角精确映射到 0 和 65535
    assert normalize_to_win32_absolute(-1920, -200, vbounds) == (0, 0)
    assert normalize_to_win32_absolute(3839, 2159, vbounds) == (65535, 65535)

    # 主屏原点 (0, 0) 精确对应 (1920/5759 * 65535, 200/2359 * 65535)
    ax0, ay0 = normalize_to_win32_absolute(0, 0, vbounds)
    assert ax0 == round((1920 * 65535.0) / 5759.0)
    assert ay0 == round((200 * 65535.0) / 2359.0)

    # 越界坐标（超出虚拟桌面最左/最上/最右/最下）安全 clamp 到 [0, 65535]
    assert normalize_to_win32_absolute(-5000, -1000, vbounds) == (0, 0)
    assert normalize_to_win32_absolute(20000, 10000, vbounds) == (65535, 65535)

    # 退化尺寸（vw=1, vh=1）不除零
    assert normalize_to_win32_absolute(0, 0, (0, 0, 1, 1)) == (0, 0)
    assert normalize_to_win32_absolute(1, 1, (0, 0, 1, 1)) == (65535, 65535)

    # 负偏移主屏边界映射同样正确
    neg_bounds = (-1920, -200, 1920, 1080)
    frame = ScreenFrame(jpeg_bytes=b"", width=960, height=540, seq=1)
    assert map_windows_coords(0, 0, frame=frame, primary_bounds=neg_bounds, coord_space="pixel") == (-1920, -200)
    assert map_windows_coords(959, 539, frame=frame, primary_bounds=neg_bounds, coord_space="pixel") == (-1, 879)


def test_display_xy_priority_and_clamping_for_click_and_drag(monkeypatch: Any) -> None:
    """验证 `display_x`/`display_y` 与 `drag` 的 `display_x1..y2` 优先于截图坐标并严格裁剪。"""
    vbounds = (-1920, -200, 5760, 2360)
    pbounds = (0, 0, 3840, 2160)
    fake = _ConfigurableWin32Fake(primary_size=(3840, 2160), virtual_bounds=vbounds)
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    monkeypatch.setattr(win_mod, "check_windows_uipi_target", lambda tx=None, ty=None: (True, ""))
    win_mod._DPI_INITIALIZED = False

    ex = WindowsExecutor(app_open_wait_ms=0, coord_space="pixel")
    frame = ScreenFrame(jpeg_bytes=b"", width=1280, height=720, seq=1)

    # 1. click：display_x/display_y 精准覆盖 x/y，且越界裁剪到 [0, 3839] x [0, 2159]
    cmd_click = ActionCommand(
        verb="click",
        args={"x": 10, "y": 10, "display_x": 3900.2, "display_y": -15.8},
        raw="click @e1",
    )
    res_click = asyncio.run(ex.execute(cmd_click, frame))
    assert res_click.ok is True
    move_events = [e for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_MOVE)]
    assert len(move_events) == 1
    expected_ax, expected_ay = normalize_to_win32_absolute(3839, 0, vbounds)
    assert (move_events[0]["dx"], move_events[0]["dy"]) == (expected_ax, expected_ay)
    assert move_events[0]["flags"] == (MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)

    # 2. drag：起止点分别按 display_x1/y1、display_x2/y2 优先并裁剪
    fake.sent_inputs.clear()
    cmd_drag = ActionCommand(
        verb="drag",
        args={
            "x1": 0,
            "y1": 0,
            "x2": 0,
            "y2": 0,
            "display_x1": 100.0,
            "display_y1": 200.0,
            "display_x2": 5000.0,
            "display_y2": 3000.0,
        },
        raw="drag @e1 @e2",
    )
    res_drag = asyncio.run(ex.execute(cmd_drag, frame))
    assert res_drag.ok is True
    drag_moves = [e for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_MOVE)]
    assert (drag_moves[0]["dx"], drag_moves[0]["dy"]) == normalize_to_win32_absolute(100, 200, vbounds)
    assert (drag_moves[-1]["dx"], drag_moves[-1]["dy"]) == normalize_to_win32_absolute(3839, 2159, vbounds)
    assert pbounds == get_windows_primary_bounds()


# ===========================================================================
# 2. UIPI 权限拦截、降级与 UAC 管理员提权重启边界
# ===========================================================================


def test_uipi_blocks_high_and_system_root_or_child_without_sendinput(monkeypatch: Any) -> None:
    """验证目标子窗口或顶层根窗口为 High/System 且当前进程 Medium+UIAccess=0 时阻断且 0 次 SendInput。"""
    fake = _ConfigurableWin32Fake(primary_size=(1920, 1080), virtual_bounds=(0, 0, 1920, 1080))
    # 模拟子窗口（hwnd=1001, pid=5001）为 Medium，但顶层根窗口（hwnd=1000, pid=5002）为 System
    fake.hit_hwnd = 1001
    fake.root_hwnd = 1000
    fake.hwnd_pids = {1001: 5001, 1000: 5002}
    fake.hwnd_titles = {1001: "Child", 1000: "Task Manager"}

    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    win_mod._DPI_INITIALIZED = False

    integrity_map: dict[int | None, tuple[int | None, bool, int, str]] = {
        None: (SECURITY_MANDATORY_MEDIUM_RID, False, 0, "SkyDuplex.exe"),
        5001: (SECURITY_MANDATORY_MEDIUM_RID, False, 0, "helper.exe"),
        5002: (SECURITY_MANDATORY_SYSTEM_RID, False, 0, "Taskmgr.exe"),
    }
    monkeypatch.setattr(win_mod, "get_process_integrity_info", lambda pid=None: integrity_map[pid])

    # 1. 直接调用 check_windows_uipi_target 应因顶层 System 根窗口而阻断
    allowed, reason = check_windows_uipi_target(400, 300)
    assert allowed is False
    assert "Windows UIPI blocked" in reason
    assert "Taskmgr.exe" in reason and "System" in reason

    # 2. 通过 WindowsExecutor 执行 click：直接返回失败且 0 次调用 SendInput
    ex = WindowsExecutor(app_open_wait_ms=0)
    frame = ScreenFrame(jpeg_bytes=b"", width=1920, height=1080, seq=1)
    res = asyncio.run(ex.execute(parse_action_line("click 400 300"), frame))  # type: ignore[arg-type]
    assert res.ok is False and res.error and "Windows UIPI blocked" in res.error
    assert fake.sent_inputs == []

    # 3. UIAccess=1 时（即使当前进程仍是 Medium）必须放行
    integrity_map[None] = (SECURITY_MANDATORY_MEDIUM_RID, True, 0, "SkyDuplex.exe")
    assert is_windows_admin_or_high_integrity() is True
    assert check_windows_uipi_target(400, 300) == (True, "")
    res_uiaccess = asyncio.run(ex.execute(parse_action_line("click 400 300"), frame))  # type: ignore[arg-type]
    assert res_uiaccess.ok is True and len(fake.sent_inputs) > 0

    # 4. 当前进程为 High/Admin 时，目标为 High 应放行，但目标为 System 仍放行（源码逻辑 >= HIGH 即直接放行）
    fake.sent_inputs.clear()
    integrity_map[None] = (SECURITY_MANDATORY_HIGH_RID, False, 0, "SkyDuplex.exe")
    assert is_windows_admin_or_high_integrity() is True
    assert check_windows_uipi_target(400, 300) == (True, "")

    # 5. 目标进程为当前自身 PID 时绝不误拦
    integrity_map[None] = (SECURITY_MANDATORY_MEDIUM_RID, False, 0, "SkyDuplex.exe")
    fake.hwnd_pids = {1001: os.getpid(), 1000: os.getpid()}
    assert check_windows_uipi_target(400, 300) == (True, "")


def test_uipi_open_process_access_denied_degradation(monkeypatch: Any) -> None:
    """验证目标进程 `OpenProcess` 返回 0 且错误码为 `ERROR_ACCESS_DENIED` 时正确降级为 UIPI 阻断。"""
    state = {"last_err": 0}

    class _FakeK32:
        def GetCurrentProcess(self) -> int:
            return 0x100

        def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> int:
            state["last_err"] = ERROR_ACCESS_DENIED
            return 0

        def CloseHandle(self, _h: int) -> int:
            return 1

        def GetLastError(self) -> int:
            return state["last_err"]

    class _FakeA32:
        def OpenProcessToken(self, _hproc: int, _access: int, out_tok: Any) -> int:
            out_tok._obj.value = 0x200
            return 1

        def GetTokenInformation(self, *_a: Any) -> int:
            return 0

    class _FakeU32:
        def GetForegroundWindow(self) -> int:
            return 9001

        def GetAncestor(self, hwnd: int, _flags: int) -> int:
            return hwnd

        def GetWindowThreadProcessId(self, _hwnd: int, pid_ptr: Any) -> int:
            p = ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_uint32))
            p[0] = 7777
            return 1

        def GetWindowTextW(self, _hwnd: int, buf: Any, _n: int) -> int:
            buf.value = "Admin Console"
            return len(buf.value)

    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(win_mod, "_get_uipi_dlls", lambda: (_FakeK32(), _FakeA32(), _FakeU32(), None, False))

    # 验证 get_process_integrity_info(7777) 精准返回 ERROR_ACCESS_DENIED
    rid, uiaccess, err, exe = get_process_integrity_info(7777)
    assert (rid, uiaccess, err, exe) == (None, False, ERROR_ACCESS_DENIED, "")

    # 自身 Medium、目标 OpenProcess 拒绝 -> check_windows_uipi_target 阻断并提示 access denied
    orig_info = win_mod.get_process_integrity_info

    def _wrapped_info(pid: int | None = None) -> tuple[int | None, bool, int, str]:
        if pid is None:
            return (SECURITY_MANDATORY_MEDIUM_RID, False, 0, "SkyDuplex.exe")
        return orig_info(pid)

    monkeypatch.setattr(win_mod, "get_process_integrity_info", _wrapped_info)
    allowed, reason = check_windows_uipi_target(None, None)
    assert allowed is False
    assert "Windows UIPI blocked" in reason
    assert "access denied" in reason
    assert "Admin Console" in reason


def test_sendinput_returns_zero_reports_uipi_diagnostic_error(monkeypatch: Any) -> None:
    """验证 `SendInput` 返回 0 时绝不静默成功，而是返回包含 UIPI/Administrator 的诊断错误。"""
    fake = _ConfigurableWin32Fake(primary_size=(1920, 1080), virtual_bounds=(0, 0, 1920, 1080))
    fake.send_input_return = 0
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    monkeypatch.setattr(win_mod, "check_windows_uipi_target", lambda tx=None, ty=None: (True, ""))
    monkeypatch.setattr(win_mod, "_yield_focus_if_own_floating_bar", lambda: False)
    win_mod._DPI_INITIALIZED = False

    ex = WindowsExecutor(app_open_wait_ms=0)
    frame = ScreenFrame(jpeg_bytes=b"", width=1920, height=1080, seq=1)

    for raw in ("click 100 100", 'type "abc"', "hotkey ctrl+s", "scroll 100 100 0 120"):
        res = asyncio.run(ex.execute(parse_action_line(raw), frame))  # type: ignore[arg-type]
        assert res.ok is False, f"{raw} should fail when SendInput returns 0"
        assert res.error is not None
        assert "SendInput returned 0" in res.error
        assert "Administrator" in res.error or "UIPI" in res.error


def test_relaunch_windows_as_admin_boundaries(monkeypatch: Any) -> None:
    """验证 `relaunch_windows_as_admin` 在非 win32、UAC 取消（<=32）与成功（>32）时的行为。"""
    fake = _ConfigurableWin32Fake()
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)

    # 1. 非 Windows 平台直接返回 False，不调用 ShellExecuteW
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="linux", executable="/usr/bin/python", argv=[]))
    assert relaunch_windows_as_admin() is False
    assert fake.shell_calls == []

    # 2. Windows 平台下 UAC 用户取消 / 失败（rc <= 32 含边界值 0, 5, 32）返回 False
    monkeypatch.setattr(
        win_mod,
        "sys",
        SimpleNamespace(platform="win32", executable=r"C:\SkyDuplex\SkyDuplex.exe", argv=["--sidecar"]),
    )
    for rc in (0, 5, 31, 32):
        fake.shell_rc = rc
        assert relaunch_windows_as_admin() is False

    # 3. Windows 平台下 rc > 32（边界值 33 与常见值 42）返回 True，且传递 runas 与命令行参数
    fake.shell_calls.clear()
    fake.shell_rc = 33
    assert relaunch_windows_as_admin(args=["--port", "8790"]) is True
    assert len(fake.shell_calls) == 1
    _hwnd, op, exe, params, _dir, show = fake.shell_calls[0]
    assert op == "runas"
    assert exe == r"C:\SkyDuplex\SkyDuplex.exe"
    assert "--port" in params and "8790" in params
    assert show == 1


# ===========================================================================
# 3. 锁屏 / 切屏 / 安全桌面恢复与显示拓扑热切换
# ===========================================================================


def test_lock_screen_zero_foreground_hwnd_safe_degradation(monkeypatch: Any) -> None:
    """验证锁屏或 UAC 安全桌面下 `GetForegroundWindow() == 0` 时各检测函数安全降级且不崩溃。"""
    fake = _ConfigurableWin32Fake(primary_size=(1920, 1080), virtual_bounds=(0, 0, 1920, 1080))
    fake.fg_hwnd = 0
    fake.hit_hwnd = 0
    fake.root_hwnd = 0
    fake.send_input_return = 0

    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    monkeypatch.setattr(
        win_mod,
        "get_process_integrity_info",
        lambda pid=None: (SECURITY_MANDATORY_MEDIUM_RID, False, 0, "SkyDuplex.exe"),
    )
    win_mod._DPI_INITIALIZED = False

    assert check_windows_uipi_target(None, None) == (True, "")
    assert check_windows_uipi_target(100, 100) == (True, "")
    assert has_windows_focused_text_input() is False
    assert win_mod._yield_focus_if_own_floating_bar() is False

    ctx = get_windows_active_window_context(include_monitors=False)
    assert ctx["activeApp"] == "" and ctx["windowTitle"] == "" and ctx["pid"] == 0

    # 在安全桌面状态下执行按键输入，SendInput 返回 0 -> 返回失败 ActionResult 而不崩溃
    ex = WindowsExecutor(app_open_wait_ms=0)
    res = asyncio.run(ex.execute(parse_action_line('type "hello"'), None))  # type: ignore[arg-type]
    assert res.ok is False and res.error and "SendInput returned 0" in res.error


def test_capture_screen_secure_desktop_gdi_failures_and_resource_cleanup(monkeypatch: Any) -> None:
    """验证锁屏/安全桌面导致 `GetDC` / `CreateCompatibleDC` / `CreateDIBSection` / `BitBlt` 失败时的错误上报与资源释放。"""
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SKYDIVE_WIN_CAPTURE_BACKEND", "gdi")
    monkeypatch.setitem(sys.modules, "mss", None)
    win_mod._DPI_INITIALIZED = False

    # 1. GetDC(0) 返回 0（典型锁屏 / UAC 安全桌面场景）
    fake_no_dc = _ConfigurableWin32Fake(primary_size=(320, 180), virtual_bounds=(0, 0, 320, 180))
    fake_no_dc.get_dc_ok = False
    monkeypatch.setattr(ctypes, "windll", fake_no_dc.windll, raising=False)
    with pytest.raises(RuntimeError, match="GetDC\\(0\\) failed"):
        capture_windows_screen(max_edge=320)

    # 2. CreateCompatibleDC 返回 0：必须释放已申请的 dc_screen
    fake_no_memdc = _ConfigurableWin32Fake(primary_size=(320, 180), virtual_bounds=(0, 0, 320, 180))
    fake_no_memdc.create_compat_dc_ok = False
    monkeypatch.setattr(ctypes, "windll", fake_no_memdc.windll, raising=False)
    with pytest.raises(RuntimeError, match="CreateCompatibleDC failed"):
        capture_windows_screen(max_edge=320)
    assert fake_no_memdc.gdi_releases == ["dc_screen"]

    # 3. CreateDIBSection 返回 0：必须释放 dc_mem 与 dc_screen
    fake_no_dib = _ConfigurableWin32Fake(primary_size=(320, 180), virtual_bounds=(0, 0, 320, 180))
    fake_no_dib.create_dib_ok = False
    monkeypatch.setattr(ctypes, "windll", fake_no_dib.windll, raising=False)
    with pytest.raises(RuntimeError, match="CreateDIBSection failed"):
        capture_windows_screen(max_edge=320)
    assert set(fake_no_dib.gdi_releases) == {"dc_mem", "dc_screen"}

    # 4. BitBlt 返回 0：必须释放 dib、dc_mem、dc_screen 无泄漏
    fake_no_blt = _ConfigurableWin32Fake(primary_size=(320, 180), virtual_bounds=(0, 0, 320, 180))
    fake_no_blt.bitblt_ok = False
    monkeypatch.setattr(ctypes, "windll", fake_no_blt.windll, raising=False)
    with pytest.raises(RuntimeError, match="BitBlt failed"):
        capture_windows_screen(max_edge=320)
    assert set(fake_no_blt.gdi_releases) == {"dib", "dc_mem", "dc_screen"}


def test_capture_screen_mss_empty_or_crash_invalidates_tls_and_recovers(monkeypatch: Any) -> None:
    """验证切屏/锁屏导致 `mss` 返回空尺寸或抛错时清空线程缓存并安全回退 GDI，切屏恢复后可重建。"""
    fake = _ConfigurableWin32Fake(primary_size=(320, 180), virtual_bounds=(0, 0, 320, 180))
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    monkeypatch.setenv("SKYDIVE_WIN_CAPTURE_BACKEND", "mss")
    win_mod._DPI_INITIALIZED = False
    win_mod._TLS_CAPTURE.mss_sct = None
    win_mod._TLS_CAPTURE.mss_ctor_id = None

    state = {"mode": "empty", "created": 0}

    class _FlakyMSS:
        def __init__(self) -> None:
            state["created"] += 1
            self.monitors = [
                {"left": 0, "top": 0, "width": 320, "height": 180},
                {"left": 0, "top": 0, "width": 320, "height": 180},
            ]

        def grab(self, _mon: Any) -> Any:
            if state["mode"] == "empty":
                return SimpleNamespace(size=(0, 0), bgra=b"")
            if state["mode"] == "error":
                raise RuntimeError("desktop switched")
            return SimpleNamespace(size=(320, 180), bgra=bytes([20, 200, 40, 255]) * (320 * 180))

        def close(self) -> None:
            return None

    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(mss=_FlakyMSS))

    # 1. mss 返回 (0, 0) 空帧 -> 清理 TLS 缓存并无缝回退到 GDI 截屏成功
    f_fallback = capture_windows_screen(max_edge=320, seq=1)
    assert (f_fallback.width, f_fallback.height) == (320, 180)
    assert win_mod._TLS_CAPTURE.mss_sct is None

    # 2. mss 抛出桌面切换异常 -> 再次清空缓存并回退 GDI
    state["mode"] = "error"
    f_fallback2 = capture_windows_screen(max_edge=320, seq=2)
    assert (f_fallback2.width, f_fallback2.height) == (320, 180)
    assert win_mod._TLS_CAPTURE.mss_sct is None

    # 3. 切屏恢复正常 -> 重新创建 mss 实例并返回 mss 新画面像素 RGB=(40, 200, 20)
    state["mode"] = "ok"
    f_recovered = capture_windows_screen(max_edge=320, jpeg_quality=95, seq=3)
    assert state["created"] == 3
    assert win_mod._TLS_CAPTURE.mss_sct is not None
    with Image.open(io.BytesIO(f_recovered.jpeg_bytes)) as im:
        r, g, b = im.convert("RGB").getpixel((160, 90))
        assert abs(r - 40) <= 10 and abs(g - 200) <= 10 and abs(b - 20) <= 10


def test_display_topology_hot_switch_updates_bounds_without_stale_cache(monkeypatch: Any) -> None:
    """验证副屏热插拔与分辨率/缩放切换后，动作坐标立即按最新 `primary_bounds` / `virtual_bounds` 重新映射。"""
    fake = _ConfigurableWin32Fake(
        primary_size=(3840, 2160),
        virtual_bounds=(-1920, 0, 5760, 2160),
        system_dpi=144,
    )
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    monkeypatch.setattr(win_mod, "check_windows_uipi_target", lambda tx=None, ty=None: (True, ""))
    monkeypatch.setitem(sys.modules, "mss", None)
    win_mod._DPI_INITIALIZED = False

    ex = WindowsExecutor(app_open_wait_ms=0, coord_space="pixel")
    frame = ScreenFrame(jpeg_bytes=b"", width=1280, height=720, seq=1)

    # 阶段 1：双屏（左副屏 -1920 + 主屏 4K），点击帧原点 (0, 0) 对应虚拟桌面 X=0 -> ax > 20000
    assert asyncio.run(ex.execute(parse_action_line("move 0 0"), frame)).ok is True  # type: ignore[arg-type]
    first_ax = fake.sent_inputs[-1]["dx"]
    assert first_ax == normalize_to_win32_absolute(0, 0, (-1920, 0, 5760, 2160))[0]
    assert first_ax > 20000

    # 阶段 2：热拔除副屏且主屏分辨率降为 1920x1080 @ 100% DPI
    fake.primary_w, fake.primary_h = 1920, 1080
    fake.vx, fake.vy, fake.vw, fake.vh = 0, 0, 1920, 1080
    fake.system_dpi = 96

    assert get_windows_primary_bounds() == (0, 0, 1920, 1080)
    assert get_windows_virtual_bounds() == (0, 0, 1920, 1080)
    assert get_windows_dpi_scale() == 1.0
    mons = get_windows_monitors()
    assert len(mons) == 1 and mons[0]["width"] == 1920 and mons[0]["dpiScale"] == 1.0

    # 再次点击帧原点 (0, 0) 与右下角 (1279, 719) 应立即按新单屏边界映射到 0 与 65535
    fake.sent_inputs.clear()
    assert asyncio.run(ex.execute(parse_action_line("move 0 0"), frame)).ok is True  # type: ignore[arg-type]
    assert (fake.sent_inputs[-1]["dx"], fake.sent_inputs[-1]["dy"]) == (0, 0)

    assert asyncio.run(ex.execute(parse_action_line("move 1279 719"), frame)).ok is True  # type: ignore[arg-type]
    assert (fake.sent_inputs[-1]["dx"], fake.sent_inputs[-1]["dy"]) == (65535, 65535)


def test_keyboard_and_mouse_mid_action_failure_releases_stuck_inputs_safely(monkeypatch: Any) -> None:
    """验证拖拽与组合键中途触发 Win32 异常时不崩溃、尽力释放已按下键鼠并返回失败 `ActionResult`。"""
    fake = _ConfigurableWin32Fake(primary_size=(1920, 1080), virtual_bounds=(0, 0, 1920, 1080))
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", fake.windll, raising=False)
    monkeypatch.setattr(win_mod, "check_windows_uipi_target", lambda tx=None, ty=None: (True, ""))
    monkeypatch.setattr(win_mod, "_yield_focus_if_own_floating_bar", lambda: False)
    win_mod._DPI_INITIALIZED = False

    ex = WindowsExecutor(app_open_wait_ms=0)
    frame = ScreenFrame(jpeg_bytes=b"", width=1920, height=1080, seq=1)

    # 1. hotkey ctrl+shift+a：第 1、2 键按下成功，第 3 键返回 0 失败；finally 必须逆序释放 shift 和 ctrl！
    def _fail_third_key(call_idx: int, count: int, _items: list[dict[str, Any]]) -> int:
        return 0 if call_idx == 3 else count

    fake.send_input_hook = _fail_third_key
    res_hk = asyncio.run(ex.execute(parse_action_line("hotkey ctrl+shift+a"), frame))  # type: ignore[arg-type]
    assert res_hk.ok is False and res_hk.error and "SendInput returned 0" in res_hk.error
    released_vks = [e["vk"] for e in fake.sent_inputs if e["type"] == "key" and (e["flags"] & KEYEVENTF_KEYUP)]
    assert released_vks == [0x10, 0x11]  # 先释放 Shift(0x10)，再释放 Ctrl(0x11)

    # 2. drag：起手 move + left_down 成功，第 3 次（拖拽移动中）失败 -> 必须补发 left_up 并保留主异常
    fake.sent_inputs.clear()
    fake._send_call_count = 0

    def _fail_mid_drag(call_idx: int, count: int, _items: list[dict[str, Any]]) -> int:
        return 0 if call_idx == 3 else count

    fake.send_input_hook = _fail_mid_drag
    res_drag = asyncio.run(ex.execute(parse_action_line("drag 100 100 400 400"), frame))  # type: ignore[arg-type]
    assert res_drag.ok is False and res_drag.error and "SendInput returned 0" in res_drag.error
    left_downs = [e for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_LEFTDOWN)]
    left_ups = [e for e in fake.sent_inputs if e["type"] == "mouse" and (e["flags"] & MOUSEEVENTF_LEFTUP)]
    assert len(left_downs) == 1 and len(left_ups) == 1


# ===========================================================================
# 4. 拆解后门面兼容性与子模块边界自检
# ===========================================================================


def test_facade_reexports_and_monkeypatch_propagation(monkeypatch: Any) -> None:
    """验证拆分后的 5 个子模块职责边界清晰，且 `windows_executor` 门面 100% 向后兼容导出与透传 monkeypatch。"""
    # 核心符号均由对应子模块定义并被门面精确重导出
    assert win_mod.WindowsUIPIError is windows_uipi.WindowsUIPIError
    assert win_mod.check_windows_uipi_target is windows_uipi.check_windows_uipi_target
    assert win_mod.map_windows_coords is windows_screen.map_windows_coords
    assert win_mod.capture_windows_screen is windows_screen.capture_windows_screen
    assert win_mod.resolve_windows_vk is windows_input.resolve_windows_vk
    assert win_mod.WINDOWS_APP_ALIASES is windows_apps.WINDOWS_APP_ALIASES
    assert win_mod._INPUT is windows_win32._INPUT
    assert win_mod._TLS_CAPTURE is windows_screen._TLS_CAPTURE

    # 对门面上的 get_windows_primary_bounds 进行 monkeypatch，check_windows_permissions 等子模块函数必须感知
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(win_mod, "get_windows_primary_bounds", lambda: (0, 0, 2560, 1440))
    perms = check_windows_permissions()
    assert perms["win32_available"] is True
    assert perms["logical_width"] == 2560.0 and perms["logical_height"] == 1440.0

    # 非 Windows 平台上安全返回不可用且 WindowsExecutor.execute 返回清晰失败结果
    monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="darwin"))
    assert check_windows_permissions()["win32_available"] is False
    ex = WindowsExecutor()
    res = asyncio.run(ex.execute(parse_action_line("click 10 10"), None))  # type: ignore[arg-type]
    assert res.ok is False and res.error == "WindowsExecutor only runs on Windows"
