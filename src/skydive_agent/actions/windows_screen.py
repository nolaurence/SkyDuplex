"""Windows DPI 感知、多屏几何与虚拟桌面坐标映射及截屏管线模块。

本模块负责：
- Per-Monitor DPI Awareness v2 初始化、DPI 缩放系数查询与多显示器拓扑枚举
- 获取活动前景窗口上下文（应用名、窗口标题、PID、DPI 与主屏/虚拟桌面边界）
- 模型坐标（`pixel` / `1000`）到主屏物理像素的映射，以及虚拟桌面坐标向 Win32 `0..65535` 绝对坐标的归一化
- DXGI（`bettercam`/`dxcam`）-> 线程本地复用 `mss` -> GDI `BitBlt` + `CreateDIBSection` 三级容错截屏管线
"""
from __future__ import annotations

import ctypes
import io
import os
import sys
import threading
from typing import Any

from PIL import Image

from ..types import ScreenFrame
from .windows_uipi import get_process_integrity_info as _uipi_get_process_integrity_info
from .windows_win32 import (
    BI_RGB,
    CAPTUREBLT,
    DIB_RGB_COLORS,
    SM_CXSCREEN,
    SM_CXVIRTUALSCREEN,
    SM_CYSCREEN,
    SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
    SRCCOPY,
    _BITMAPINFO,
    _BITMAPINFOHEADER,
    _facade_get,
    _facade_set,
    _get_uipi_dlls as _win32_get_uipi_dlls,
    _resolve_hook,
)

_ORIG_SYS = sys
_ORIG_CTYPES = ctypes
_ORIG_GET_UIPI_DLLS = _win32_get_uipi_dlls
_ORIG_GET_PROCESS_INTEGRITY_INFO = _uipi_get_process_integrity_info
_get_uipi_dlls = _win32_get_uipi_dlls
get_process_integrity_info = _uipi_get_process_integrity_info

_DPI_INITIALIZED = False
_DPI_MODE = "per_monitor_v2"

_TLS_CAPTURE = threading.local()
_DXGI_CAMERA: Any | None = None
_DXGI_INIT_ATTEMPTED: bool = False


def set_windows_dpi_mode(mode: str) -> str:
    """配置 Windows DPI 感知模式（`per_monitor_v2` | `system` | `auto`）并重新触发初始化。"""
    global _DPI_MODE, _DPI_INITIALIZED
    normalized = (mode or "per_monitor_v2").strip().lower()
    if normalized not in ("per_monitor_v2", "system", "auto"):
        normalized = "per_monitor_v2"
    _DPI_MODE = normalized
    _DPI_INITIALIZED = False
    _facade_set("_DPI_MODE", normalized)
    _facade_set("_DPI_INITIALIZED", False)
    enable_fn = _resolve_hook(
        "enable_windows_dpi_awareness",
        enable_windows_dpi_awareness,
        _ORIG_ENABLE_WINDOWS_DPI_AWARENESS,
    )
    enable_fn()
    return _DPI_MODE


def enable_windows_dpi_awareness() -> None:
    """开启 Per-Monitor DPI Awareness v2，使物理像素与 `SendInput` 坐标保持 0 像素漂移。"""
    global _DPI_INITIALIZED
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    already_init = bool(_DPI_INITIALIZED) and bool(_facade_get("_DPI_INITIALIZED", True))
    if already_init or s.platform != "win32":
        return
    _DPI_INITIALIZED = True
    _facade_set("_DPI_INITIALIZED", True)
    dpi_mode = str(_facade_get("_DPI_MODE", _DPI_MODE))
    ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
    if dpi_mode in ("per_monitor_v2", "auto"):
        try:
            user32 = ct.windll.user32  # type: ignore[attr-defined]
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            if hasattr(user32, "SetProcessDpiAwarenessContext"):
                ctx_val = ct.c_void_p(-4 & ((1 << (ct.sizeof(ct.c_void_p) * 8)) - 1))
                if user32.SetProcessDpiAwarenessContext(ctx_val):
                    return
        except Exception:
            pass
        try:
            ct.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
            return
        except Exception:
            pass
    try:
        ct.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
    except Exception:
        pass


_ORIG_ENABLE_WINDOWS_DPI_AWARENESS = enable_windows_dpi_awareness


def get_windows_dpi_scale(hwnd: int | None = None) -> float:
    """获取当前 Windows 显示器或指定窗口的 DPI 缩放系数（如 1.0、1.25、1.5、1.75、2.0）。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return 1.0
    enable_fn = _resolve_hook(
        "enable_windows_dpi_awareness",
        enable_windows_dpi_awareness,
        _ORIG_ENABLE_WINDOWS_DPI_AWARENESS,
    )
    enable_fn()
    try:
        ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
        user32 = ct.windll.user32  # type: ignore[attr-defined]
        dpi = 0
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            dpi = int(user32.GetDpiForWindow(ct.c_void_p(int(hwnd))) or 0)
        if dpi <= 0 and hasattr(user32, "GetDpiForSystem"):
            dpi = int(user32.GetDpiForSystem() or 0)
        if dpi > 40:
            return round(max(1.0, min(4.0, dpi / 96.0)), 2)
    except Exception:
        pass
    return 1.0


_ORIG_GET_WINDOWS_DPI_SCALE = get_windows_dpi_scale


def get_windows_primary_bounds() -> tuple[int, int, int, int]:
    """返回 Windows 主显示器的物理像素区域 `(0, 0, width, height)`。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        sim = os.environ.get("MINISKYDIVE_PRIMARY_BOUNDS", "").strip().lower()
        if "x" in sim:
            try:
                sw, sh = (int(p) for p in sim.split("x", 1))
                if sw > 0 and sh > 0:
                    return (0, 0, sw, sh)
            except Exception:
                pass
        return (0, 0, 1920, 1080)
    enable_fn = _resolve_hook(
        "enable_windows_dpi_awareness",
        enable_windows_dpi_awareness,
        _ORIG_ENABLE_WINDOWS_DPI_AWARENESS,
    )
    enable_fn()
    ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
    user32 = ct.windll.user32  # type: ignore[attr-defined]
    w = max(1, int(user32.GetSystemMetrics(SM_CXSCREEN)))
    h = max(1, int(user32.GetSystemMetrics(SM_CYSCREEN)))
    return (0, 0, w, h)


_ORIG_GET_WINDOWS_PRIMARY_BOUNDS = get_windows_primary_bounds


def get_windows_virtual_bounds() -> tuple[int, int, int, int]:
    """返回覆盖全部显示器的 Windows 虚拟桌面边界 `(vx, vy, vw, vh)`。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return (0, 0, 1920, 1080)
    enable_fn = _resolve_hook(
        "enable_windows_dpi_awareness",
        enable_windows_dpi_awareness,
        _ORIG_ENABLE_WINDOWS_DPI_AWARENESS,
    )
    enable_fn()
    ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
    user32 = ct.windll.user32  # type: ignore[attr-defined]
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if vw <= 0 or vh <= 0:
        primary_fn = _resolve_hook(
            "get_windows_primary_bounds",
            get_windows_primary_bounds,
            _ORIG_GET_WINDOWS_PRIMARY_BOUNDS,
        )
        return primary_fn()
    return (vx, vy, vw, vh)


_ORIG_GET_WINDOWS_VIRTUAL_BOUNDS = get_windows_virtual_bounds


def get_windows_monitors() -> list[dict[str, Any]]:
    """返回 Windows 多显示器物理几何信息列表，用于多屏与高 DPI 对齐。"""
    enable_fn = _resolve_hook(
        "enable_windows_dpi_awareness",
        enable_windows_dpi_awareness,
        _ORIG_ENABLE_WINDOWS_DPI_AWARENESS,
    )
    dpi_fn = _resolve_hook(
        "get_windows_dpi_scale",
        get_windows_dpi_scale,
        _ORIG_GET_WINDOWS_DPI_SCALE,
    )
    enable_fn()
    dpi_scale = dpi_fn(None)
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
    primary_fn = _resolve_hook(
        "get_windows_primary_bounds",
        get_windows_primary_bounds,
        _ORIG_GET_WINDOWS_PRIMARY_BOUNDS,
    )
    ox, oy, pw, ph = primary_fn()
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


_ORIG_GET_WINDOWS_MONITORS = get_windows_monitors


def get_windows_active_window_context(*, include_monitors: bool = True) -> dict[str, Any]:
    """收集当前前景窗口的应用名、窗口标题、PID、DPI 缩放以及主屏/虚拟桌面边界。"""
    primary_fn = _resolve_hook(
        "get_windows_primary_bounds",
        get_windows_primary_bounds,
        _ORIG_GET_WINDOWS_PRIMARY_BOUNDS,
    )
    virtual_fn = _resolve_hook(
        "get_windows_virtual_bounds",
        get_windows_virtual_bounds,
        _ORIG_GET_WINDOWS_VIRTUAL_BOUNDS,
    )
    dpi_fn = _resolve_hook(
        "get_windows_dpi_scale",
        get_windows_dpi_scale,
        _ORIG_GET_WINDOWS_DPI_SCALE,
    )
    mons_fn = _resolve_hook(
        "get_windows_monitors",
        get_windows_monitors,
        _ORIG_GET_WINDOWS_MONITORS,
    )
    pbounds = primary_fn()
    vbounds = virtual_fn()
    ctx: dict[str, Any] = {
        "activeApp": "",
        "windowTitle": "",
        "pid": 0,
        "dpiMode": str(_facade_get("_DPI_MODE", _DPI_MODE)),
        "dpiScale": dpi_fn(None),
        "primaryBounds": list(pbounds),
        "virtualBounds": list(vbounds),
        "monitors": mons_fn() if include_monitors else [],
    }
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return ctx
    try:
        get_dlls = _resolve_hook("_get_uipi_dlls", _get_uipi_dlls, _ORIG_GET_UIPI_DLLS)
        _, _, user32, _, _ = get_dlls()
        if user32 is None or not hasattr(user32, "GetForegroundWindow"):
            return ctx
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return ctx
        ctx["dpiScale"] = dpi_fn(hwnd)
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
                info_fn = _resolve_hook(
                    "get_process_integrity_info",
                    get_process_integrity_info,
                    _ORIG_GET_PROCESS_INTEGRITY_INFO,
                )
                _, _, _, exe_name = info_fn(pid)
                if exe_name:
                    ctx["activeApp"] = exe_name
        if not ctx["activeApp"] and ctx["windowTitle"]:
            ctx["activeApp"] = ctx["windowTitle"][:64]
    except Exception:
        pass
    return ctx


def check_windows_permissions() -> dict[str, Any]:
    """检查 Windows Win32 可用性与主屏幕物理分辨率。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    info: dict[str, Any] = {
        "platform": s.platform,
        "win32_available": s.platform == "win32",
        "screen_recording": False,
        "accessibility": False,
        "logical_width": None,
        "logical_height": None,
    }
    if s.platform != "win32":
        return info
    try:
        primary_fn = _resolve_hook(
            "get_windows_primary_bounds",
            get_windows_primary_bounds,
            _ORIG_GET_WINDOWS_PRIMARY_BOUNDS,
        )
        _, _, w, h = primary_fn()
        info["screen_recording"] = True
        info["accessibility"] = True
        info["logical_width"] = float(w)
        info["logical_height"] = float(h)
    except Exception as exc:
        info["win32_error"] = str(exc)
    return info


def _try_capture_dxgi() -> Image.Image | None:
    """可选 DXGI Desktop Duplication 高速截屏路径（依赖已安装的 `bettercam` 或 `dxcam`）。"""
    global _DXGI_CAMERA, _DXGI_INIT_ATTEMPTED
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32":
        return None
    backend = os.environ.get("SKYDIVE_WIN_CAPTURE_BACKEND", "auto").strip().lower()
    if backend in ("mss", "gdi"):
        return None
    attempted = bool(_facade_get("_DXGI_INIT_ATTEMPTED", _DXGI_INIT_ATTEMPTED))
    cam = _facade_get("_DXGI_CAMERA", _DXGI_CAMERA)
    if not attempted:
        _DXGI_INIT_ATTEMPTED = True
        _facade_set("_DXGI_INIT_ATTEMPTED", True)
        for mod_name in ("bettercam", "dxcam"):
            try:
                mod = __import__(mod_name)
                created = mod.create(output_color="RGB")
                if created is not None:
                    cam = created
                    _DXGI_CAMERA = cam
                    _facade_set("_DXGI_CAMERA", cam)
                    break
            except Exception:
                continue
    if cam is None:
        return None
    try:
        arr = cam.grab()
        if arr is not None:
            img = Image.fromarray(arr, mode="RGB")
            if img.size[0] > 0 and img.size[1] > 0:
                return img
    except Exception:
        return None
    return None


_ORIG_TRY_CAPTURE_DXGI = _try_capture_dxgi


def _get_thread_mss(mss_ctor: Any) -> Any:
    """按线程复用 `mss` 采集句柄（测试替换构造器时自动重建）。"""
    tls = _facade_get("_TLS_CAPTURE", _TLS_CAPTURE)
    cached_id = getattr(tls, "mss_ctor_id", None)
    cached_sct = getattr(tls, "mss_sct", None)
    if cached_sct is not None and cached_id == id(mss_ctor):
        return cached_sct
    if cached_sct is not None:
        try:
            cached_sct.close()
        except Exception:
            pass
    sct = mss_ctor()
    tls.mss_ctor_id = id(mss_ctor)
    tls.mss_sct = sct
    return sct


_ORIG_GET_THREAD_MSS = _get_thread_mss


def capture_windows_screen(*, max_edge: int = 1280, jpeg_quality: int = 65, seq: int = 0) -> ScreenFrame:
    """抓取 Windows 主屏幕并编码为 JPEG `ScreenFrame`（依次尝试 DXGI -> 缓存 `mss` -> GDI `BitBlt`）。"""
    s = _resolve_hook("sys", sys, _ORIG_SYS)
    if s.platform != "win32" and os.environ.get("MINISKYDIVE_ALLOW_MSS_SIM") != "1":
        raise RuntimeError("capture_windows_screen is only available on Windows")
    enable_fn = _resolve_hook(
        "enable_windows_dpi_awareness",
        enable_windows_dpi_awareness,
        _ORIG_ENABLE_WINDOWS_DPI_AWARENESS,
    )
    enable_fn()

    dxgi_fn = _resolve_hook("_try_capture_dxgi", _try_capture_dxgi, _ORIG_TRY_CAPTURE_DXGI)
    rgb: Image.Image | None = dxgi_fn()
    if rgb is None:
        tls = _facade_get("_TLS_CAPTURE", _TLS_CAPTURE)
        try:
            import mss  # type: ignore[import-not-found]

            mss_ctor = getattr(mss, "MSS", mss.mss)
            get_mss_fn = _resolve_hook("_get_thread_mss", _get_thread_mss, _ORIG_GET_THREAD_MSS)
            sct = get_mss_fn(mss_ctor)
            if len(sct.monitors) > 1:
                mon = next(
                    (m for m in sct.monitors[1:] if int(m.get("left", 0)) == 0 and int(m.get("top", 0)) == 0),
                    sct.monitors[1],
                )
            else:
                mon = sct.monitors[0]
            raw = sct.grab(mon)
            raw_size = getattr(raw, "size", None)
            if not raw_size or raw_size[0] <= 0 or raw_size[1] <= 0 or not getattr(raw, "bgra", b""):
                raise RuntimeError("mss returned empty capture")
            rgb = Image.frombytes("RGB", raw_size, raw.bgra, "raw", "BGRX")
        except Exception:
            # 切屏/锁屏或瞬态显示拓扑变更时主动清空缓存句柄，便于下次恢复
            tls.mss_sct = None
            tls.mss_ctor_id = None
            rgb = None

    if rgb is None:
        primary_fn = _resolve_hook(
            "get_windows_primary_bounds",
            get_windows_primary_bounds,
            _ORIG_GET_WINDOWS_PRIMARY_BOUNDS,
        )
        _, _, w, h = primary_fn()
        if w <= 0 or h <= 0:
            raise RuntimeError(f"Invalid Windows screen dimensions: {w}x{h}")
        ct = _resolve_hook("ctypes", ctypes, _ORIG_CTYPES)
        user32 = ct.windll.user32  # type: ignore[attr-defined]
        gdi32 = ct.windll.gdi32  # type: ignore[attr-defined]
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            raise RuntimeError("Win32 GetDC(0) failed (desktop may be locked / UAC secure desktop active)")
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            user32.ReleaseDC(0, hdc_screen)
            raise RuntimeError("Win32 CreateCompatibleDC failed")
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # 负高度表示自顶向下的 DIB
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
    if pw <= 0 or ph <= 0:
        raise RuntimeError(f"Captured Windows screen has invalid dimensions: {pw}x{ph}")
    longest = max(pw, ph)
    if max_edge > 0 and longest > max_edge:
        scale = max_edge / float(longest)
        out_w = max(2, int(round(pw * scale)))
        out_h = max(2, int(round(ph * scale)))
        rgb = rgb.resize((out_w, out_h), Image.Resampling.BILINEAR)
    else:
        out_w, out_h = pw, ph

    out_buf = io.BytesIO()
    # 单遍 JPEG 编码（不启用两遍 optimize Huffman 扫描）可将编码耗时减半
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
    """将模型坐标（`0..frame.width` 或 `0..1000`）映射到 Windows 主屏物理像素坐标。"""
    ox, oy, pw, ph = primary_bounds
    pw, ph = max(1, pw), max(1, ph)
    if coord_space == "pixel" and frame is not None and frame.width > 0 and frame.height > 0:
        # 使用两端闭区间比例，保证 1:1 帧与屏幕四角/像素坐标精确对齐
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
    """将虚拟桌面像素 `(px, py)` 归一化到 `MOUSEEVENTF_VIRTUALDESK` 所需的 `0..65535` 区间。"""
    vx, vy, vw, vh = virtual_bounds
    vw, vh = max(2, vw), max(2, vh)
    ax = int(round(((px - vx) * 65535.0) / float(vw - 1)))
    ay = int(round(((py - vy) * 65535.0) / float(vh - 1)))
    return (max(0, min(65535, ax)), max(0, min(65535, ay)))
