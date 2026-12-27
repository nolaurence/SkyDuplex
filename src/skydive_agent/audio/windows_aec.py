"""Windows System-Wide Acoustic Echo Cancellation (AEC) via Voice Capture DSP (`CLSID_CWMAudioAEC`).

Why this exists:
  Electron/Chromium's `getUserMedia({ audio: { echoCancellation: true } })` only cancels audio
  played inside Electron's own AudioService (e.g. assistant TTS). It has NO loopback reference for
  external Windows audio playback (Chrome/Edge/Bilibili/YouTube/VLC/PotPlayer videos), so video
  sound from speakers or 3.5mm headset crosstalk leaks directly into MiniCPM-o 4.5 and ASR.

  Windows ships a built-in COM Voice Capture DSP (`CLSID_CWMAudioAEC`) that taps BOTH the active
  Windows microphone AND the Windows system render loopback (`eMultimedia` / `eConsole`) with
  hardware-synchronized WASAPI clocks and performs ~45+ dB system-wide AEC + residual echo
  suppression (AES) + noise suppression (NS) at 16 kHz mono PCM16, with zero third-party deps.
"""
from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from typing import AsyncIterator, Callable

import numpy as np

_IS_WIN = sys.platform == "win32"

if _IS_WIN:
    from ctypes import wintypes

    _ole32 = ctypes.windll.ole32
    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None
    _ole32.CoCreateInstance.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long
    _ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    _ole32.CoTaskMemFree.restype = None

    _COINIT_MULTITHREADED = 0x0
    _CLSCTX_INPROC_SERVER = 0x1
    _CLSCTX_ALL = 0x17
    _VT_I4 = 3
    _VT_BOOL = 11
    _VARIANT_TRUE = -1
    _VARIANT_FALSE = 0
    _DMO_OUTPUT_DATA_BUFFERF_INCOMPLETE = 0x01000000
    _DEVICE_STATE_ACTIVE = 0x00000001
    _E_RENDER = 0
    _E_CAPTURE = 1
    _E_CONSOLE = 0
    _E_MULTIMEDIA = 1
    _SINGLE_CHANNEL_AEC = 0

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> "_GUID":
            u = uuid.UUID(text)
            g = cls()
            g.Data1 = u.time_low
            g.Data2 = u.time_mid
            g.Data3 = u.time_hi_version
            for i, b in enumerate(u.bytes[8:]):
                g.Data4[i] = b
            return g

    class _PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]

    class _PROPVARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", wintypes.WORD),
            ("r1", wintypes.WORD),
            ("r2", wintypes.WORD),
            ("r3", wintypes.WORD),
            ("val", ctypes.c_int64),
            ("pad", ctypes.c_int64),
        ]

    class _WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    class _DMO_MEDIA_TYPE(ctypes.Structure):
        _fields_ = [
            ("majortype", _GUID),
            ("subtype", _GUID),
            ("bFixedSizeSamples", wintypes.BOOL),
            ("bTemporalCompression", wintypes.BOOL),
            ("lSampleSize", wintypes.ULONG),
            ("formattype", _GUID),
            ("pUnk", ctypes.c_void_p),
            ("cbFormat", wintypes.ULONG),
            ("pbFormat", ctypes.c_void_p),
        ]

    class _DMO_OUTPUT_DATA_BUFFER(ctypes.Structure):
        _fields_ = [
            ("pBuffer", ctypes.c_void_p),
            ("dwStatus", wintypes.DWORD),
            ("rtTimestamp", ctypes.c_int64),
            ("rtTimelength", ctypes.c_int64),
        ]

    _CLSID_CWMAudioAEC = _GUID.from_str("{745057C7-F353-4F2D-A7EE-58434477730E}")
    _IID_IMediaObject = _GUID.from_str("{D8AD0F58-5494-4102-97C5-EC798E59BCF4}")
    _IID_IPropertyStore = _GUID.from_str("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")
    _CLSID_MMDeviceEnumerator = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    _IID_IMMDeviceEnumerator = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _IID_IAudioClient = _GUID.from_str("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
    _IID_IAudioRenderClient = _GUID.from_str("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
    _AUDCLNT_SHAREMODE_SHARED = 0
    _AUDCLNT_BUFFERFLAGS_SILENT = 0x2
    _MEDIATYPE_Audio = _GUID.from_str("{73647561-0000-0010-8000-00AA00389B71}")
    _MEDIASUBTYPE_PCM = _GUID.from_str("{00000001-0000-0010-8000-00AA00389B71}")
    _FORMAT_WaveFormatEx = _GUID.from_str("{05589F81-C356-11CE-BF01-00AA0055595A}")
    _FMTID_WMAAECMA = _GUID.from_str("{6f52c567-0360-4bd2-9617-ccbf1421c939}")

    # Official PIDs from Windows SDK wmcodecdsp.h (PID_FIRST_USABLE = 2)
    _PID_SYSTEM_MODE = 2
    _PID_DMO_SOURCE_MODE = 3
    _PID_DEVICE_INDEXES = 4
    _PID_FEATURE_MODE = 5
    _PID_FEATR_ECHO_LENGTH = 7
    _PID_FEATR_NS = 8
    _PID_FEATR_AGC = 9
    _PID_FEATR_AES = 10
    _PID_FEATR_CENTER_CLIP = 12
    _PID_MIC_GAIN_BOUNDER = 21

    class _ComMediaBuffer:
        """Minimal in-process COM `IMediaBuffer` implementation backed by a ctypes byte array."""

        def __init__(self, capacity: int) -> None:
            self.capacity = int(capacity)
            self.length = 0
            self.buf = (ctypes.c_ubyte * self.capacity)()
            self._ref = 1

            self._cb_qi = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
            )(self._on_qi)
            self._cb_addref = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(self._on_addref)
            self._cb_release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(self._on_release)
            self._cb_setlen = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)(self._on_setlen)
            self._cb_getmax = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)
            )(self._on_getmax)
            self._cb_getbuf = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(wintypes.DWORD),
            )(self._on_getbuf)

            self._vtbl = (ctypes.c_void_p * 6)(
                ctypes.cast(self._cb_qi, ctypes.c_void_p),
                ctypes.cast(self._cb_addref, ctypes.c_void_p),
                ctypes.cast(self._cb_release, ctypes.c_void_p),
                ctypes.cast(self._cb_setlen, ctypes.c_void_p),
                ctypes.cast(self._cb_getmax, ctypes.c_void_p),
                ctypes.cast(self._cb_getbuf, ctypes.c_void_p),
            )
            self._obj = ctypes.c_void_p(ctypes.addressof(self._vtbl))
            self.ptr = ctypes.addressof(self._obj)

        def _on_qi(self, _this: int, _riid: object, ppv: object) -> int:
            ppv[0] = self.ptr  # type: ignore[index]
            self._ref += 1
            return 0

        def _on_addref(self, _this: int) -> int:
            self._ref += 1
            return self._ref

        def _on_release(self, _this: int) -> int:
            self._ref = max(0, self._ref - 1)
            return self._ref

        def _on_setlen(self, _this: int, cb: int) -> int:
            if cb > self.capacity:
                return -2147024809  # E_INVALIDARG
            self.length = int(cb)
            return 0

        def _on_getmax(self, _this: int, pcb: object) -> int:
            pcb[0] = self.capacity  # type: ignore[index]
            return 0

        def _on_getbuf(self, _this: int, ppbuf: object, pcb: object) -> int:
            if ppbuf:
                ppbuf[0] = ctypes.addressof(self.buf)  # type: ignore[index]
            if pcb:
                pcb[0] = self.length  # type: ignore[index]
            return 0

        def write_bytes(self, data: bytes) -> None:
            n = min(len(data), self.capacity)
            ctypes.memmove(self.buf, data, n)
            self.length = n

        def read_bytes(self) -> bytes:
            if self.length <= 0:
                return b""
            return bytes(self.buf[: self.length])

    def _vtable(ptr: ctypes.c_void_p):
        return ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents

    def _com_release(ptr: ctypes.c_void_p | None) -> None:
        if not ptr or not ptr.value:
            return
        try:
            vt = _vtable(ptr)
            rel = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])
            rel(ptr)
        except Exception:
            pass

    def _get_device_id(dev_ptr: ctypes.c_void_p) -> str:
        vt = _vtable(dev_ptr)
        get_id = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))(vt[5])
        raw_id = wintypes.LPWSTR()
        hr = get_id(dev_ptr, ctypes.byref(raw_id))
        if hr != 0 or not raw_id.value:
            return ""
        try:
            return str(raw_id.value)
        finally:
            ptr_val = ctypes.cast(raw_id, ctypes.c_void_p).value
            if ptr_val:
                _ole32.CoTaskMemFree(ptr_val)

    def _resolve_flow_default(enum_ptr: ctypes.c_void_p, flow: int) -> tuple[int, str]:
        """Return `(endpoint_index, device_id)` for Windows default multimedia/console endpoint."""
        vt = _vtable(enum_ptr)
        enum_endpoints = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.UINT, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
        )(vt[3])
        get_default = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
        )(vt[4])

        default_id = ""
        # Prefer eMultimedia (what browsers & video players use), fallback to eConsole
        for role in (_E_MULTIMEDIA, _E_CONSOLE):
            dev = ctypes.c_void_p()
            hr = get_default(enum_ptr, flow, role, ctypes.byref(dev))
            if hr == 0 and dev.value:
                try:
                    default_id = _get_device_id(dev)
                finally:
                    _com_release(dev)
                if default_id:
                    break

        if not default_id:
            return -1, ""

        coll = ctypes.c_void_p()
        hr = enum_endpoints(enum_ptr, flow, _DEVICE_STATE_ACTIVE, ctypes.byref(coll))
        if hr != 0 or not coll.value:
            return -1, default_id

        try:
            cvt = _vtable(coll)
            get_count = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT))(cvt[3])
            get_item = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
            )(cvt[4])
            cnt = wintypes.UINT(0)
            if get_count(coll, ctypes.byref(cnt)) != 0:
                return -1, default_id
            for idx in range(cnt.value):
                item = ctypes.c_void_p()
                if get_item(coll, idx, ctypes.byref(item)) == 0 and item.value:
                    try:
                        if _get_device_id(item) == default_id:
                            return idx, default_id
                    finally:
                        _com_release(item)
            return -1, default_id
        finally:
            _com_release(coll)

    def _query_default_endpoints_in_com() -> tuple[int, int, str, str]:
        enum = ctypes.c_void_p()
        hr = _ole32.CoCreateInstance(
            ctypes.byref(_CLSID_MMDeviceEnumerator),
            None,
            _CLSCTX_ALL,
            ctypes.byref(_IID_IMMDeviceEnumerator),
            ctypes.byref(enum),
        )
        if hr != 0 or not enum.value:
            return -1, -1, "", ""
        try:
            spk_idx, spk_id = _resolve_flow_default(enum, _E_RENDER)
            mic_idx, mic_id = _resolve_flow_default(enum, _E_CAPTURE)
            return spk_idx, mic_idx, spk_id, mic_id
        finally:
            _com_release(enum)

    def _pack_device_indexes(spk_idx: int, mic_idx: int) -> int:
        packed = ((spk_idx & 0xFFFF) << 16) | (mic_idx & 0xFFFF)
        return int(ctypes.c_int32(packed).value)

    def _set_prop_i4(ps_ptr: ctypes.c_void_p, pid: int, value: int) -> int:
        vt = _vtable(ps_ptr)
        set_value = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )(vt[6])
        pk = _PROPERTYKEY(_FMTID_WMAAECMA, pid)
        pv = _PROPVARIANT(vt=_VT_I4, val=int(value))
        return int(set_value(ps_ptr, ctypes.byref(pk), ctypes.byref(pv)))

    def _set_prop_bool(ps_ptr: ctypes.c_void_p, pid: int, enabled: bool) -> int:
        vt = _vtable(ps_ptr)
        set_value = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )(vt[6])
        pk = _PROPERTYKEY(_FMTID_WMAAECMA, pid)
        pv = _PROPVARIANT(vt=_VT_BOOL, val=_VARIANT_TRUE if enabled else _VARIANT_FALSE)
        return int(set_value(ps_ptr, ctypes.byref(pk), ctypes.byref(pv)))

    class _WasapiSilentRenderKeepalive:
        """Keep the Windows default render endpoint's WASAPI loopback clock ticking with silent frames.

        Without an active render stream on the speaker/headphone endpoint, Windows WASAPI loopback
        delivers zero packets when no video/music is playing, causing `CWMAudioAEC::ProcessOutput`
        in Source Mode to return `S_FALSE` (0 bytes) and silence the microphone completely.
        """

        def __init__(self) -> None:
            self._client: ctypes.c_void_p | None = None
            self._render: ctypes.c_void_p | None = None
            self._buf_frames: int = 0
            self._fn_padding = None
            self._fn_getbuf = None
            self._fn_relbuf = None

        def start(self) -> bool:
            self.close()
            enum = ctypes.c_void_p()
            dev = ctypes.c_void_p()
            client = ctypes.c_void_p()
            render = ctypes.c_void_p()
            mix_fmt = ctypes.c_void_p()
            try:
                hr = _ole32.CoCreateInstance(
                    ctypes.byref(_CLSID_MMDeviceEnumerator),
                    None,
                    _CLSCTX_ALL,
                    ctypes.byref(_IID_IMMDeviceEnumerator),
                    ctypes.byref(enum),
                )
                if hr != 0 or not enum.value:
                    return False

                evt = _vtable(enum)
                get_default = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
                )(evt[4])
                for role in (_E_MULTIMEDIA, _E_CONSOLE):
                    hr = get_default(enum, _E_RENDER, role, ctypes.byref(dev))
                    if hr == 0 and dev.value:
                        break
                if not dev.value:
                    return False

                dvt = _vtable(dev)
                activate = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(_GUID),
                    wintypes.DWORD,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )(dvt[3])
                hr = activate(dev, ctypes.byref(_IID_IAudioClient), _CLSCTX_ALL, None, ctypes.byref(client))
                if hr != 0 or not client.value:
                    return False

                cvt = _vtable(client)
                fn_init = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    wintypes.UINT,
                    wintypes.DWORD,
                    ctypes.c_int64,
                    ctypes.c_int64,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                )(cvt[3])
                fn_bufsize = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT)
                )(cvt[4])
                fn_padding = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT)
                )(cvt[6])
                fn_mixfmt = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
                )(cvt[8])
                fn_start = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(cvt[10])
                fn_getsvc = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(_GUID),
                    ctypes.POINTER(ctypes.c_void_p),
                )(cvt[14])

                hr = fn_mixfmt(client, ctypes.byref(mix_fmt))
                if hr != 0 or not mix_fmt.value:
                    return False

                # 200ms shared-mode render buffer
                hr = fn_init(client, _AUDCLNT_SHAREMODE_SHARED, 0, 2_000_000, 0, mix_fmt, None)
                if hr != 0:
                    return False

                buf_frames = wintypes.UINT(0)
                if fn_bufsize(client, ctypes.byref(buf_frames)) != 0 or buf_frames.value == 0:
                    return False

                hr = fn_getsvc(client, ctypes.byref(_IID_IAudioRenderClient), ctypes.byref(render))
                if hr != 0 or not render.value:
                    return False

                rvt = _vtable(render)
                fn_getbuf = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)
                )(rvt[3])
                fn_relbuf = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, wintypes.UINT, wintypes.DWORD
                )(rvt[4])

                data_ptr = ctypes.c_void_p()
                if fn_getbuf(render, buf_frames.value, ctypes.byref(data_ptr)) == 0:
                    fn_relbuf(render, buf_frames.value, _AUDCLNT_BUFFERFLAGS_SILENT)

                if fn_start(client) != 0:
                    return False

                self._client = client
                self._render = render
                self._buf_frames = int(buf_frames.value)
                self._fn_padding = fn_padding
                self._fn_getbuf = fn_getbuf
                self._fn_relbuf = fn_relbuf
                client = ctypes.c_void_p()
                render = ctypes.c_void_p()
                return True
            except Exception:
                return False
            finally:
                if mix_fmt.value:
                    _ole32.CoTaskMemFree(mix_fmt)
                _com_release(render)
                _com_release(client)
                _com_release(dev)
                _com_release(enum)

        def pump(self) -> None:
            if not self._client or not self._render or self._buf_frames <= 0:
                return
            try:
                pad = wintypes.UINT(0)
                if self._fn_padding(self._client, ctypes.byref(pad)) != 0:
                    return
                avail = self._buf_frames - int(pad.value)
                if avail <= 0:
                    return
                data_ptr = ctypes.c_void_p()
                if self._fn_getbuf(self._render, avail, ctypes.byref(data_ptr)) == 0:
                    self._fn_relbuf(self._render, avail, _AUDCLNT_BUFFERFLAGS_SILENT)
            except Exception:
                pass

        def close(self) -> None:
            if self._client and self._client.value:
                try:
                    cvt = _vtable(self._client)
                    fn_stop = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(cvt[11])
                    fn_stop(self._client)
                except Exception:
                    pass
            _com_release(self._render)
            _com_release(self._client)
            self._render = None
            self._client = None
            self._buf_frames = 0
            self._fn_padding = None
            self._fn_getbuf = None
            self._fn_relbuf = None


def resample_pcm16_mono(pcm16_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linearly resample mono int16 PCM bytes when `dst_rate != src_rate`."""
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError(f"Invalid PCM sample rates: src_rate={src_rate}, dst_rate={dst_rate}")
    usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
    if src_rate == dst_rate or usable < 4:
        return pcm16_bytes[:usable]
    arr = np.frombuffer(pcm16_bytes[:usable], dtype=np.int16)
    if arr.size < 2:
        return pcm16_bytes[:usable]
    n_dst = max(1, int(round(arr.size * float(dst_rate) / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    out = np.clip(np.round(np.interp(x_new, x_old, arr.astype(np.float32))), -32768, 32767).astype(np.int16)
    return out.tobytes()


_AVAILABILITY_CACHE: bool | None = None


def is_windows_system_aec_available() -> bool:
    """Return True if Windows Voice Capture DSP (`CLSID_CWMAudioAEC`) is available."""
    global _AVAILABILITY_CACHE
    if not _IS_WIN:
        return False
    if _AVAILABILITY_CACHE is not None:
        return _AVAILABILITY_CACHE

    result = False

    def _probe() -> None:
        nonlocal result
        hr_ci = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        try:
            dmo = ctypes.c_void_p()
            hr = _ole32.CoCreateInstance(
                ctypes.byref(_CLSID_CWMAudioAEC),
                None,
                _CLSCTX_INPROC_SERVER,
                ctypes.byref(_IID_IMediaObject),
                ctypes.byref(dmo),
            )
            if hr == 0 and dmo.value:
                result = True
                _com_release(dmo)
        except Exception:
            result = False
        finally:
            if hr_ci in (0, 1):
                _ole32.CoUninitialize()

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout=3.0)
    _AVAILABILITY_CACHE = result
    return result


@dataclass(frozen=True)
class WindowsAecConfig:
    sample_rate: int = 16000
    chunk_ms: int = 40
    echo_length_ms: int = 256  # 128 | 256 | 512 | 1024; 256ms converges fast & cleanly cancels speaker/video echo
    noise_suppression: bool = False  # Off: do NOT over-filter microphone speech; only cancel system playback echo
    agc: bool = False  # Keep False so silent gaps never pump up residual video audio
    aes_level: int = 1  # 0..2; 1 = gentle playback-only residual echo suppression without crushing quiet speech
    center_clip: bool = False  # Off: prevents chopping quiet human voice onset & soft consonants
    device_poll_interval_s: float = 2.0


class WindowsSystemAecCapture:
    """Real-time Windows microphone capture with system-wide WASAPI loopback echo cancellation.

    Captures at native 16 kHz mono PCM16 inside a dedicated COM MTA thread using Microsoft's
    `CLSID_CWMAudioAEC` (Source Mode) locked to the active default `eMultimedia` render & capture
    endpoints, and automatically re-binds if the user switches default playback/mic devices.
    """

    NATIVE_RATE = 16000

    def __init__(self, cfg: WindowsAecConfig | None = None) -> None:
        if not _IS_WIN:
            raise RuntimeError("WindowsSystemAecCapture is only supported on Windows")
        self.cfg = cfg or WindowsAecConfig()
        self._stop_ev = threading.Event()
        self._ready_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._init_error: str | None = None
        self._on_chunk: Callable[[bytes], None] | None = None
        self._active_devices: tuple[str, str] = ("", "")

    @property
    def active_devices(self) -> tuple[str, str]:
        """Return `(render_device_id, capture_device_id)` currently bound to AEC."""
        return self._active_devices

    def start(self, on_chunk: Callable[[bytes], None], *, timeout_s: float = 3.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._ready_ev.clear()
        self._init_error = None
        self._on_chunk = on_chunk
        self._thread = threading.Thread(target=self._run_thread, name="skydive-win-aec", daemon=True)
        self._thread.start()
        if not self._ready_ev.wait(timeout=timeout_s):
            self.stop()
            raise RuntimeError("Windows 系统级回声消除（CWMAudioAEC）初始化超时")
        if self._init_error:
            err = self._init_error
            self.stop()
            raise RuntimeError(err)

    def stop(self) -> None:
        self._stop_ev.set()
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.5)

    def _create_source_dmo(self) -> tuple[ctypes.c_void_p, tuple[str, str]]:
        dmo = ctypes.c_void_p()
        hr = _ole32.CoCreateInstance(
            ctypes.byref(_CLSID_CWMAudioAEC),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(_IID_IMediaObject),
            ctypes.byref(dmo),
        )
        if hr != 0 or not dmo.value:
            raise RuntimeError(f"CoCreateInstance(CWMAudioAEC) failed: 0x{hr & 0xFFFFFFFF:08x}")

        ps = ctypes.c_void_p()
        try:
            vt = _vtable(dmo)
            qi = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
            )(vt[0])
            set_out = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DMO_MEDIA_TYPE), wintypes.DWORD
            )(vt[9])
            alloc_res = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vt[18])

            hr = qi(dmo, ctypes.byref(_IID_IPropertyStore), ctypes.byref(ps))
            if hr != 0 or not ps.value:
                raise RuntimeError(f"QueryInterface(IPropertyStore) failed: 0x{hr & 0xFFFFFFFF:08x}")

            spk_idx, mic_idx, spk_id, mic_id = _query_default_endpoints_in_com()

            hr = _set_prop_i4(ps, _PID_SYSTEM_MODE, _SINGLE_CHANNEL_AEC)
            if hr != 0:
                raise RuntimeError(f"SetValue(SYSTEM_MODE=SINGLE_CHANNEL_AEC) failed: 0x{hr & 0xFFFFFFFF:08x}")

            hr = _set_prop_bool(ps, _PID_DMO_SOURCE_MODE, True)
            if hr != 0:
                raise RuntimeError(f"SetValue(DMO_SOURCE_MODE=True) failed: 0x{hr & 0xFFFFFFFF:08x}")

            if spk_idx >= 0 or mic_idx >= 0:
                _set_prop_i4(ps, _PID_DEVICE_INDEXES, _pack_device_indexes(spk_idx, mic_idx))

            # Enable fine-grained AEC tuning (best-effort; ignore individual property failures)
            if _set_prop_bool(ps, _PID_FEATURE_MODE, True) == 0:
                _set_prop_i4(ps, _PID_FEATR_ECHO_LENGTH, int(self.cfg.echo_length_ms))
                _set_prop_i4(ps, _PID_FEATR_NS, 1 if self.cfg.noise_suppression else 0)
                _set_prop_bool(ps, _PID_FEATR_AGC, bool(self.cfg.agc))
                _set_prop_i4(ps, _PID_FEATR_AES, max(0, min(2, int(self.cfg.aes_level))))
                _set_prop_bool(ps, _PID_FEATR_CENTER_CLIP, bool(self.cfg.center_clip))
                _set_prop_bool(ps, _PID_MIC_GAIN_BOUNDER, False)

            wfx = _WAVEFORMATEX(1, 1, self.NATIVE_RATE, self.NATIVE_RATE * 2, 2, 16, 0)
            mt = _DMO_MEDIA_TYPE(
                _MEDIATYPE_Audio,
                _MEDIASUBTYPE_PCM,
                1,
                0,
                2,
                _FORMAT_WaveFormatEx,
                None,
                ctypes.sizeof(wfx),
                ctypes.addressof(wfx),
            )
            hr = set_out(dmo, 0, ctypes.byref(mt), 0)
            if hr != 0:
                raise RuntimeError(f"SetOutputType(16kHz PCM16) failed: 0x{hr & 0xFFFFFFFF:08x}")

            hr = alloc_res(dmo)
            if hr != 0:
                raise RuntimeError(f"AllocateStreamingResources failed: 0x{hr & 0xFFFFFFFF:08x}")

            return dmo, (spk_id, mic_id)
        except Exception:
            _com_release(dmo)
            raise
        finally:
            _com_release(ps)

    @staticmethod
    def _release_dmo(dmo: ctypes.c_void_p | None) -> None:
        if not dmo or not dmo.value:
            return
        try:
            vt = _vtable(dmo)
            free_res = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vt[19])
            free_res(dmo)
        except Exception:
            pass
        _com_release(dmo)

    def _run_thread(self) -> None:
        hr_ci = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        dmo: ctypes.c_void_p | None = None
        keepalive = _WasapiSilentRenderKeepalive()
        try:
            # Start silent WASAPI render stream BEFORE creating DMO so loopback clock ticks
            # even when no video/music is playing on Windows.
            keepalive.start()
            dmo, dev_pair = self._create_source_dmo()
            self._active_devices = dev_pair

            vt = _vtable(dmo)
            proc_out = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(_DMO_OUTPUT_DATA_BUFFER),
                ctypes.POINTER(wintypes.DWORD),
            )(vt[22])

            mb = _ComMediaBuffer(self.NATIVE_RATE * 2)  # 1s scratch buffer
            chunk_bytes = max(320, int(self.NATIVE_RATE * max(10, self.cfg.chunk_ms) / 1000) * 2)
            pending = bytearray()
            start_monotonic = time.monotonic()
            last_data_at = start_monotonic
            last_dev_poll = start_monotonic
            last_keepalive_pump = start_monotonic
            got_first_chunk = False
            target_sr = int(self.cfg.sample_rate)

            while not self._stop_ev.is_set():
                got_any = False
                need_reinit = False
                now = time.monotonic()
                if now - last_keepalive_pump >= 0.04:
                    keepalive.pump()
                    last_keepalive_pump = now

                if dmo is None or not getattr(dmo, "value", None):
                    # 设备重连失败后 DMO 仍为空，跳过 ProcessOutput 防止空指针解引用并继续重试
                    need_reinit = True
                else:
                    while not self._stop_ev.is_set():
                        mb.length = 0
                        odb = _DMO_OUTPUT_DATA_BUFFER(mb.ptr, 0, 0, 0)
                        status = wintypes.DWORD(0)
                        hr = proc_out(dmo, 0, 1, ctypes.byref(odb), ctypes.byref(status))
                        if hr < 0:
                            need_reinit = True
                            break
                        if mb.length > 0:
                            got_any = True
                            last_data_at = time.monotonic()
                            pending.extend(mb.read_bytes())
                            while len(pending) >= chunk_bytes:
                                raw = bytes(pending[:chunk_bytes])
                                del pending[:chunk_bytes]
                                out_bytes = (
                                    resample_pcm16_mono(raw, self.NATIVE_RATE, target_sr)
                                    if target_sr != self.NATIVE_RATE
                                    else raw
                                )
                                if not got_first_chunk:
                                    got_first_chunk = True
                                    self._ready_ev.set()
                                cb = self._on_chunk
                                if cb is not None:
                                    try:
                                        cb(out_bytes)
                                    except Exception:
                                        pass
                        if not (odb.dwStatus & _DMO_OUTPUT_DATA_BUFFERF_INCOMPLETE):
                            break

                now = time.monotonic()
                # Fail fast during startup if no real audio frames arrive so caller can fall back cleanly.
                if not got_first_chunk and (now - start_monotonic > 2.2):
                    self._init_error = "Windows AEC 未收到麦克风音频帧（将自动回退浏览器采集）"
                    self._ready_ev.set()
                    break

                # Detect default playback/mic device switch (e.g. headphones <-> monitor speakers)
                if not need_reinit and (now - last_dev_poll >= self.cfg.device_poll_interval_s):
                    last_dev_poll = now
                    try:
                        _, _, spk_id, mic_id = _query_default_endpoints_in_com()
                        if (spk_id or mic_id) and (spk_id, mic_id) != self._active_devices:
                            need_reinit = True
                    except Exception:
                        pass

                # Recover if device stalled (e.g. USB audio sleep/reset)
                if not need_reinit and got_first_chunk and (now - last_data_at > 2.0):
                    need_reinit = True

                if need_reinit and not self._stop_ev.is_set():
                    self._release_dmo(dmo)
                    dmo = None
                    keepalive.close()
                    pending.clear()
                    if self._stop_ev.wait(0.15):
                        break
                    try:
                        keepalive.start()
                        dmo, dev_pair = self._create_source_dmo()
                        self._active_devices = dev_pair
                        vt = _vtable(dmo)
                        proc_out = ctypes.WINFUNCTYPE(
                            ctypes.c_long,
                            ctypes.c_void_p,
                            wintypes.DWORD,
                            wintypes.DWORD,
                            ctypes.POINTER(_DMO_OUTPUT_DATA_BUFFER),
                            ctypes.POINTER(wintypes.DWORD),
                        )(vt[22])
                        last_data_at = time.monotonic()
                        last_dev_poll = last_data_at
                        last_keepalive_pump = last_data_at
                    except Exception:
                        self._stop_ev.wait(0.4)
                    continue

                if not got_any:
                    self._stop_ev.wait(0.008)
        except Exception as exc:
            self._init_error = str(exc)
            self._ready_ev.set()
        finally:
            self._release_dmo(dmo)
            keepalive.close()
            if hr_ci in (0, 1):
                _ole32.CoUninitialize()


class WindowsAecFilterProcessor:
    """Offline / unit-testable Filter Mode wrapper around `CLSID_CWMAudioAEC`.

    Accepts synchronized 16 kHz mono PCM16 `(mic_pcm16, speaker_ref_pcm16)` and returns
    echo-cancelled 16 kHz mono PCM16 without opening real OS audio hardware.
    """

    SAMPLE_RATE = 16000
    FRAME_SAMPLES = 160  # 10ms @ 16kHz
    FRAME_BYTES = FRAME_SAMPLES * 2

    def __init__(self, cfg: WindowsAecConfig | None = None) -> None:
        if not _IS_WIN:
            raise RuntimeError("WindowsAecFilterProcessor is only supported on Windows")
        self.cfg = cfg or WindowsAecConfig()

    def process(self, mic_pcm16: bytes, speaker_ref_pcm16: bytes) -> bytes:
        n_bytes = min(len(mic_pcm16), len(speaker_ref_pcm16))
        n_bytes -= n_bytes % self.FRAME_BYTES
        if n_bytes <= 0:
            return b""

        result_holder: list[bytes] = []
        err_holder: list[Exception] = []

        def _worker() -> None:
            hr_ci = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
            dmo = ctypes.c_void_p()
            ps = ctypes.c_void_p()
            try:
                hr = _ole32.CoCreateInstance(
                    ctypes.byref(_CLSID_CWMAudioAEC),
                    None,
                    _CLSCTX_INPROC_SERVER,
                    ctypes.byref(_IID_IMediaObject),
                    ctypes.byref(dmo),
                )
                if hr != 0 or not dmo.value:
                    raise RuntimeError(f"CoCreateInstance failed: 0x{hr & 0xFFFFFFFF:08x}")

                vt = _vtable(dmo)
                qi = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
                )(vt[0])
                set_in = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DMO_MEDIA_TYPE), wintypes.DWORD
                )(vt[8])
                set_out = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DMO_MEDIA_TYPE), wintypes.DWORD
                )(vt[9])
                alloc_res = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vt[18])
                free_res = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vt[19])
                proc_in = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                    ctypes.c_int64,
                    ctypes.c_int64,
                )(vt[21])
                proc_out = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    ctypes.POINTER(_DMO_OUTPUT_DATA_BUFFER),
                    ctypes.POINTER(wintypes.DWORD),
                )(vt[22])

                if qi(dmo, ctypes.byref(_IID_IPropertyStore), ctypes.byref(ps)) != 0:
                    raise RuntimeError("QueryInterface(IPropertyStore) failed")

                _set_prop_i4(ps, _PID_SYSTEM_MODE, _SINGLE_CHANNEL_AEC)
                _set_prop_bool(ps, _PID_DMO_SOURCE_MODE, False)
                if _set_prop_bool(ps, _PID_FEATURE_MODE, True) == 0:
                    _set_prop_i4(ps, _PID_FEATR_ECHO_LENGTH, int(self.cfg.echo_length_ms))
                    _set_prop_i4(ps, _PID_FEATR_NS, 1 if self.cfg.noise_suppression else 0)
                    _set_prop_bool(ps, _PID_FEATR_AGC, bool(self.cfg.agc))
                    _set_prop_i4(ps, _PID_FEATR_AES, max(0, min(2, int(self.cfg.aes_level))))
                    _set_prop_bool(ps, _PID_FEATR_CENTER_CLIP, bool(self.cfg.center_clip))

                wfx = _WAVEFORMATEX(1, 1, self.SAMPLE_RATE, self.SAMPLE_RATE * 2, 2, 16, 0)
                mt = _DMO_MEDIA_TYPE(
                    _MEDIATYPE_Audio,
                    _MEDIASUBTYPE_PCM,
                    1,
                    0,
                    2,
                    _FORMAT_WaveFormatEx,
                    None,
                    ctypes.sizeof(wfx),
                    ctypes.addressof(wfx),
                )
                for idx in (0, 1):
                    if set_in(dmo, idx, ctypes.byref(mt), 0) != 0:
                        raise RuntimeError(f"SetInputType({idx}) failed")
                if set_out(dmo, 0, ctypes.byref(mt), 0) != 0:
                    raise RuntimeError("SetOutputType(0) failed")
                if alloc_res(dmo) != 0:
                    raise RuntimeError("AllocateStreamingResources failed")

                mb_mic = _ComMediaBuffer(4096)
                mb_spk = _ComMediaBuffer(4096)
                mb_out = _ComMediaBuffer(4096)
                out_buf = bytearray()

                for off in range(0, n_bytes, self.FRAME_BYTES):
                    mb_mic.write_bytes(mic_pcm16[off : off + self.FRAME_BYTES])
                    mb_spk.write_bytes(speaker_ref_pcm16[off : off + self.FRAME_BYTES])
                    proc_in(dmo, 0, mb_mic.ptr, 0, 0, 0)
                    proc_in(dmo, 1, mb_spk.ptr, 0, 0, 0)
                    mb_out.length = 0
                    odb = _DMO_OUTPUT_DATA_BUFFER(mb_out.ptr, 0, 0, 0)
                    st = wintypes.DWORD(0)
                    if proc_out(dmo, 0, 1, ctypes.byref(odb), ctypes.byref(st)) == 0 and mb_out.length > 0:
                        out_buf.extend(mb_out.read_bytes())

                free_res(dmo)
                result_holder.append(bytes(out_buf))
            except Exception as exc:
                err_holder.append(exc)
            finally:
                _com_release(ps)
                _com_release(dmo)
                if hr_ci in (0, 1):
                    _ole32.CoUninitialize()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=15.0)
        if err_holder:
            raise err_holder[0]
        return result_holder[0] if result_holder else b""


async def iter_windows_system_aec_pcm16(
    *,
    sample_rate: int = 16000,
    chunk_ms: int = 40,
    echo_length_ms: int = 256,
) -> AsyncIterator[bytes]:
    """Async iterator yielding Windows system-wide echo-cancelled mono PCM16 audio chunks."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)

    def _enqueue(chunk: bytes) -> None:
        def _put() -> None:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(chunk)
            except asyncio.QueueFull:
                pass

        try:
            loop.call_soon_threadsafe(_put)
        except RuntimeError:
            pass

    cap = WindowsSystemAecCapture(
        WindowsAecConfig(
            sample_rate=sample_rate,
            chunk_ms=chunk_ms,
            echo_length_ms=echo_length_ms,
        )
    )
    await asyncio.to_thread(cap.start, _enqueue)
    try:
        while True:
            yield await q.get()
    finally:
        await asyncio.to_thread(cap.stop)
