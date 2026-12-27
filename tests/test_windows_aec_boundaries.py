"""Windows 系统级 AEC（`windows_aec.py`）核心 DSP、重采样与 WASAPI 生命周期边界测试。

覆盖三大核心维度：
1. 重采样边界：空输入、单样本/奇数长度对齐、同采样率直通、48k<->16k / 44.1k<->16k 升降采样、极端幅值饱和防溢出、非法采样率防御
2. 回声消除核心 DSP（`WindowsAecFilterProcessor` / `CLSID_CWMAudioAEC` Filter Mode）：
   - 强回声静音近端高 ERLE 收敛
   - 双讲（Double-Talk）保留近端人声基频与能量不吞字
   - 参考信号全零/缺失时近端语音无失真直通
   - 短/中/长回声延迟边界（10ms / 80ms / 180ms）与短帧/非对齐输入截断
   - 参考流能量阶跃突变与满幅极端输入下的数值稳定性（无 NaN/Inf/发散）
3. WASAPI / 系统级 AEC 捕获生命周期：
   - `_ComMediaBuffer` 缓冲区溢出截断与 `E_INVALIDARG` 保护
   - `_WasapiSilentRenderKeepalive` 空闲静音保活（初始化失败降级、`pump` 静音帧写入与满缓冲跳过、幂等关闭）
   - `WindowsSystemAecCapture` 初始化失败/超时、设备切换与流中断重连（含重连临时失败时不调用空指针 `proc_out` 的回归验证）、回调异常隔离与幂等关闭
   - `iter_windows_system_aec_pcm16` 异步队列溢出丢旧保新与取消清理，以及多声道 WAV 混单声道验证
"""
from __future__ import annotations

import asyncio
import ctypes
import math
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import numpy as np
import pytest

from skydive_agent.audio import mic as mic_mod
from skydive_agent.audio import windows_aec as aec_mod
from skydive_agent.audio.windows_aec import (
    WindowsAecConfig,
    WindowsAecFilterProcessor,
    WindowsSystemAecCapture,
    is_windows_system_aec_available,
    iter_windows_system_aec_pcm16,
    resample_pcm16_mono,
)


def _rms_db(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    val = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    return 20.0 * math.log10(max(1e-7, val))


def _to_pcm16_bytes(sig: np.ndarray) -> bytes:
    return np.clip(np.round(sig * 32767.0), -32768, 32767).astype(np.int16).tobytes()


def _from_pcm16_bytes(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, dtype=np.int16).astype(np.float64) / 32768.0


# ===========================================================================
# 1. 重采样边界测试（跨平台纯 DSP 验证）
# ===========================================================================


def test_resample_empty_short_odd_and_passthrough() -> None:
    """验证空输入、单样本、奇数未对齐字节、同采样率直通及非法采样率边界。"""
    # 空输入与 1 字节残缺输入返回空
    assert resample_pcm16_mono(b"", 48000, 16000) == b""
    assert resample_pcm16_mono(b"\x7f", 48000, 16000) == b""

    # 单样本（2 字节）与 3 字节奇数输入裁剪为 2 字节有效样本
    one_sample = np.array([12345], dtype=np.int16).tobytes()
    assert resample_pcm16_mono(one_sample, 48000, 16000) == one_sample
    assert resample_pcm16_mono(one_sample + b"\xff", 48000, 16000) == one_sample

    # 同采样率直通（偶数长度原样返回，奇数长度去除尾部残缺字节）
    samples = np.array([0, 1000, -1000, 32767, -32768], dtype=np.int16).tobytes()
    assert resample_pcm16_mono(samples, 16000, 16000) == samples
    assert resample_pcm16_mono(samples + b"\xaa", 16000, 16000) == samples

    # 非法采样率（0 或负数）抛出明确 ValueError 而非除零崩溃
    with pytest.raises(ValueError):
        resample_pcm16_mono(samples, 0, 16000)
    with pytest.raises(ValueError):
        resample_pcm16_mono(samples, 16000, -8000)


@pytest.mark.parametrize(
    ("src_rate", "dst_rate", "duration_s"),
    [
        (48000, 16000, 0.10),
        (16000, 48000, 0.10),
        (44100, 16000, 0.10),
        (16000, 44100, 0.10),
        (16000, 24000, 0.04),
    ],
)
def test_resample_rates_length_and_tone_fidelity(src_rate: int, dst_rate: int, duration_s: float) -> None:
    """验证 48k<->16k、44.1k<->16k、16k->24k 重采样长度精确、频谱主频保持且能量稳定。"""
    n_src = int(round(src_rate * duration_s))
    t = np.arange(n_src, dtype=np.float64) / src_rate
    freq = 440.0
    sig = np.sin(2.0 * np.pi * freq * t) * 0.5
    raw = _to_pcm16_bytes(sig)

    out_raw = resample_pcm16_mono(raw, src_rate, dst_rate)
    expected_n = max(1, int(round(n_src * float(dst_rate) / float(src_rate))))
    assert len(out_raw) == expected_n * 2

    out = _from_pcm16_bytes(out_raw)
    assert np.all(np.isfinite(out))
    # 检查主频峰值落在 440Hz 附近（容忍 FFT 分辨率误差）
    spec = np.abs(np.fft.rfft(out))
    freqs = np.fft.rfftfreq(out.size, d=1.0 / dst_rate)
    peak_freq = float(freqs[int(np.argmax(spec))])
    assert abs(peak_freq - freq) <= 30.0, f"主频漂移: {src_rate}->{dst_rate} 得到 {peak_freq:.1f}Hz"


def test_resample_extreme_amplitude_saturation_no_wraparound() -> None:
    """验证满幅边界值（-32768 / +32767）在升降采样时饱和防溢出，绝不发生 int16 符号回绕。"""
    # 交替极值与持续饱和阶跃
    pos_full = np.full(480, 32767, dtype=np.int16).tobytes()
    neg_full = np.full(480, -32768, dtype=np.int16).tobytes()

    out_pos = np.frombuffer(resample_pcm16_mono(pos_full, 48000, 16000), dtype=np.int16)
    out_neg = np.frombuffer(resample_pcm16_mono(neg_full, 48000, 16000), dtype=np.int16)
    assert out_pos.size == 160 and np.all(out_pos == 32767)
    assert out_neg.size == 160 and np.all(out_neg == -32768)

    # 极端满幅方波上采样（16k -> 44.1k）：所有插值点必须在 [-32768, 32767] 且无回绕跳变
    step = np.concatenate([np.full(80, -32768, dtype=np.int16), np.full(80, 32767, dtype=np.int16)]).tobytes()
    out_step = np.frombuffer(resample_pcm16_mono(step, 16000, 44100), dtype=np.int16)
    assert np.all(out_step[:200] == -32768)
    assert np.all(out_step[-200:] == 32767)


# ===========================================================================
# 2. 回声消除核心算法边界（Filter Mode 真实 DSP 验证）
# ===========================================================================


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP 仅在 Windows 可用")
def test_aec_filter_short_and_unaligned_inputs() -> None:
    """验证不足 10ms（<320 字节）输入返回空，非 10ms 对齐输入与不等长双流安全截断对齐。"""
    if not is_windows_system_aec_available():
        pytest.skip("CWMAudioAEC 在当前环境不可用")
    proc = WindowsAecFilterProcessor(WindowsAecConfig())

    # 空输入或不足 1 帧（320B）直接返回空字节
    assert proc.process(b"", b"") == b""
    assert proc.process(b"\x00" * 318, b"\x00" * 318) == b""

    # mic 与 ref 长度不等且非 320 字节整数倍：按较短流向下对齐 320 字节
    mic = b"\x00\x01" * (160 * 12 + 37)   # 12 帧 + 余数
    ref = b"\x00\x00" * (160 * 8 + 19)    # 8 帧 + 余数
    out = proc.process(mic, ref)
    assert len(out) % WindowsAecFilterProcessor.FRAME_BYTES == 0
    assert len(out) <= 8 * WindowsAecFilterProcessor.FRAME_BYTES


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP 仅在 Windows 可用")
def test_aec_filter_zero_reference_passthrough_preserves_near_end_speech() -> None:
    """验证参考信号全零（无外部播放声音）时，近端语音信号近乎无失真直通且无 NaN/Inf。"""
    if not is_windows_system_aec_available():
        pytest.skip("CWMAudioAEC 在当前环境不可用")
    sr = 16000
    n = sr * 2
    t = np.arange(n, dtype=np.float64) / sr
    # 模拟近端人声谐波（基频 200Hz + 400Hz + 800Hz）
    near_speech = 0.25 * np.sin(2.0 * np.pi * 200.0 * t) + 0.12 * np.sin(2.0 * np.pi * 400.0 * t) + 0.06 * np.sin(
        2.0 * np.pi * 800.0 * t
    )
    zero_ref = np.zeros(n, dtype=np.float64)

    proc = WindowsAecFilterProcessor(WindowsAecConfig())
    out = _from_pcm16_bytes(proc.process(_to_pcm16_bytes(near_speech), _to_pcm16_bytes(zero_ref)))
    assert out.size >= int(sr * 1.5)
    assert np.all(np.isfinite(out))

    # 后半段稳态能量损失不超过 6 dB，且主频 200Hz 清晰保持
    in_db = _rms_db(near_speech[sr // 2 :])
    out_db = _rms_db(out[sr // 2 :])
    assert (in_db - out_db) < 6.0, f"全零参考下近端人声被过度衰减: in={in_db:.1f}dB, out={out_db:.1f}dB"

    spec = np.abs(np.fft.rfft(out[sr // 2 :]))
    freqs = np.fft.rfftfreq(out[sr // 2 :].size, d=1.0 / sr)
    peak_freq = float(freqs[int(np.argmax(spec))])
    assert abs(peak_freq - 200.0) <= 15.0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP 仅在 Windows 可用")
@pytest.mark.parametrize(
    ("delay_ms", "echo_length_ms"),
    [
        (10, 256),
        (40, 256),
        (100, 256),
        (180, 512),
    ],
)
def test_aec_filter_delay_offset_boundaries_and_double_talk(delay_ms: int, echo_length_ms: int) -> None:
    """验证短/中/长回声延迟（10ms / 40ms / 100ms @ 256ms，180ms @ 512ms）下的回声抑制与双讲近端人声保留。"""
    if not is_windows_system_aec_available():
        pytest.skip("CWMAudioAEC 在当前环境不可用")
    sr = 16000
    n = sr * 4
    rng = np.random.default_rng(1000 + delay_ms)
    t = np.arange(n, dtype=np.float64) / sr

    # 宽带调制远端参考流
    far = 0.38 * rng.standard_normal(n) * (0.55 + 0.45 * np.sin(2.0 * np.pi * 2.5 * t))
    delay_samples = int(sr * delay_ms / 1000)
    echo = np.zeros(n, dtype=np.float64)
    echo[delay_samples:] = 0.65 * far[:-delay_samples]

    # 最后 1 秒（3.0s..4.0s）加入近端人声形成双讲（Double-Talk），确保 512ms 长尾滤波器充分收敛
    dt_start = sr * 3
    near = np.zeros(n, dtype=np.float64)
    near[dt_start:] = 0.26 * np.sin(2.0 * np.pi * 260.0 * t[dt_start:]) + 0.14 * np.sin(
        2.0 * np.pi * 520.0 * t[dt_start:]
    )
    mic = echo + near

    proc = WindowsAecFilterProcessor(WindowsAecConfig(echo_length_ms=echo_length_ms))
    out = _from_pcm16_bytes(proc.process(_to_pcm16_bytes(mic), _to_pcm16_bytes(far)))
    assert out.size >= int(sr * 3.5)
    assert np.all(np.isfinite(out))

    # 静音近端收敛区间（2.2s..3.0s）：期望回声衰减 > 20 dB
    s1, s2 = int(sr * 2.2), dt_start
    erle_db = _rms_db(mic[s1:s2]) - _rms_db(out[s1:s2])
    assert erle_db > 20.0, f"延迟 {delay_ms}ms (tail={echo_length_ms}ms) 下 ERLE 不足: {erle_db:.1f} dB"

    # 双讲区间（3.0s..4.0s）：近端人声保持清晰（> -22 dB 且主频 260Hz 存在）
    dt_seg = out[dt_start:]
    assert _rms_db(dt_seg) > -22.0, f"延迟 {delay_ms}ms 双讲阶段吞人声: {_rms_db(dt_seg):.1f} dB"
    spec = np.abs(np.fft.rfft(dt_seg))
    freqs = np.fft.rfftfreq(dt_seg.size, d=1.0 / sr)
    peak_freq = float(freqs[int(np.argmax(spec))])
    assert abs(peak_freq - 260.0) <= 20.0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP 仅在 Windows 可用")
def test_aec_filter_excessive_delay_outside_tail_remains_stable() -> None:
    """验证回声延迟超出滤波器尾长（400ms > 128ms）时滤波器仍数值稳定，不发散、无 NaN/Inf。"""
    if not is_windows_system_aec_available():
        pytest.skip("CWMAudioAEC 在当前环境不可用")
    sr = 16000
    n = sr * 2
    rng = np.random.default_rng(404)
    far = 0.35 * rng.standard_normal(n)
    delay = int(sr * 0.40)  # 400ms 远超 128ms 尾长
    echo = np.zeros(n, dtype=np.float64)
    echo[delay:] = 0.5 * far[:-delay]

    proc = WindowsAecFilterProcessor(WindowsAecConfig(echo_length_ms=128))
    out = _from_pcm16_bytes(proc.process(_to_pcm16_bytes(echo), _to_pcm16_bytes(far)))
    assert out.size >= int(sr * 1.5)
    assert np.all(np.isfinite(out))
    # 输出不得高于输入能量出现发散放大
    assert _rms_db(out[sr:]) <= _rms_db(echo[sr:]) + 3.0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP 仅在 Windows 可用")
def test_aec_filter_reference_energy_step_and_numerical_stability() -> None:
    """验证参考流能量剧烈突变（静音 -> 满幅突发 -> 静音）下滤波器数值稳定（无 NaN/Inf/持续振荡）。"""
    if not is_windows_system_aec_available():
        pytest.skip("CWMAudioAEC 在当前环境不可用")
    sr = 16000
    n = sr * 3
    rng = np.random.default_rng(77)

    far = np.zeros(n, dtype=np.float64)
    # 0.5s..1.5s 突发近满幅参考信号；1.5s..2.2s 骤降回静音；2.2s..3.0s 再次强突发
    far[sr // 2 : int(sr * 1.5)] = np.clip(0.95 * rng.standard_normal(sr), -0.99, 0.99)
    far[int(sr * 2.2) :] = np.clip(0.85 * rng.standard_normal(n - int(sr * 2.2)), -0.99, 0.99)

    echo = np.zeros(n, dtype=np.float64)
    echo[480:] = 0.7 * far[:-480]  # 30ms 强回声

    proc = WindowsAecFilterProcessor(WindowsAecConfig())
    out = _from_pcm16_bytes(proc.process(_to_pcm16_bytes(echo), _to_pcm16_bytes(far)))
    assert out.size >= int(sr * 2.5)
    assert np.all(np.isfinite(out))
    assert float(np.max(np.abs(out))) <= 1.0

    # 静音恢复段（1.7s..2.1s）：滤波器不得产生自激振荡或高能量残余底噪
    quiet_db = _rms_db(out[int(sr * 1.7) : int(sr * 2.1)])
    assert quiet_db < -40.0, f"能量突变回落静音后滤波器残留异常: {quiet_db:.1f} dB"


# ===========================================================================
# 3. WASAPI / COM 缓冲区与系统级 AEC 捕获生命周期边界
# ===========================================================================


@pytest.mark.skipif(sys.platform != "win32", reason="COM 结构体仅在 Windows 定义")
def test_com_media_buffer_overflow_truncation_and_device_index_packing() -> None:
    """验证 `_ComMediaBuffer` 缓冲区溢出截断保护、`E_INVALIDARG` 与 `_pack_device_indexes` 位打包边界。"""
    mb = aec_mod._ComMediaBuffer(capacity=16)
    assert mb.read_bytes() == b""

    # 写入超长数据时严格截断到 capacity，不发生内存越界
    mb.write_bytes(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    assert mb.length == 16
    assert mb.read_bytes() == b"0123456789ABCDEF"

    # SetLength 超过 capacity 返回 E_INVALIDARG (-2147024809)，不破坏现有 length
    assert mb._on_setlen(0, 17) == -2147024809
    assert mb.length == 16
    assert mb._on_setlen(0, 4) == 0
    assert mb.read_bytes() == b"0123"

    # COM 引用计数边界（Release 不得降为负数）
    assert mb._on_addref(0) == 2
    assert mb._on_release(0) == 1
    assert mb._on_release(0) == 0
    assert mb._on_release(0) == 0

    # 设备索引打包：高 16 位 spk_idx、低 16 位 mic_idx（含 -1 默认索引）
    assert aec_mod._pack_device_indexes(0, 0) == 0
    assert aec_mod._pack_device_indexes(2, 3) == ((2 << 16) | 3)
    assert aec_mod._pack_device_indexes(-1, -1) == -1


@pytest.mark.skipif(sys.platform != "win32", reason="WASAPI keepalive 类仅在 Windows 定义")
def test_wasapi_silent_render_keepalive_init_failure_pump_and_close(monkeypatch: Any) -> None:
    """验证 `_WasapiSilentRenderKeepalive` 设备初始化失败降级、`pump` 静音帧边界与幂等关闭。"""
    ka = aec_mod._WasapiSilentRenderKeepalive()

    # 1. CoCreateInstance 失败时安全返回 False，且 pump/close 均可安全空跑
    orig_ole32 = aec_mod._ole32
    fake_ole_fail = SimpleNamespace(
        CoCreateInstance=lambda *_a: -2147467259,  # E_FAIL
        CoTaskMemFree=lambda _p: None,
    )
    monkeypatch.setattr(aec_mod, "_ole32", fake_ole_fail)
    assert ka.start() is False
    ka.pump()
    ka.close()
    monkeypatch.setattr(aec_mod, "_ole32", orig_ole32)

    # 2. 注入伪造 IAudioClient / IAudioRenderClient 回调验证 pump 行为边界
    released_silent: list[tuple[int, int]] = []
    padding_val = {"pad": 120}

    def _fake_padding(_client: Any, out_pad: Any) -> int:
        out_pad._obj.value = padding_val["pad"]
        return 0

    def _fake_getbuf(_render: Any, frames: int, out_ptr: Any) -> int:
        out_ptr._obj.value = 0x1000
        return 0

    def _fake_relbuf(_render: Any, frames: int, flags: int) -> int:
        released_silent.append((int(frames), int(flags)))
        return 0

    ka._client = ctypes.c_void_p(0)  # close 时避免解引用假 vtable
    ka._render = ctypes.c_void_p(0)
    ka._buf_frames = 480
    ka._fn_padding = _fake_padding
    ka._fn_getbuf = _fake_getbuf
    ka._fn_relbuf = _fake_relbuf
    # _client 为空指针时 pump 应保护跳过
    ka.pump()
    assert released_silent == []

    # 模拟有效客户端与渲染器（跳过真实 close vtable 解引用）
    ka._client = SimpleNamespace(value=1)  # type: ignore[assignment]
    ka._render = SimpleNamespace(value=1)  # type: ignore[assignment]
    ka.pump()
    assert released_silent == [(360, aec_mod._AUDCLNT_BUFFERFLAGS_SILENT)]

    # 缓冲已满（pad >= buf_frames）时跳过写入
    padding_val["pad"] = 480
    ka.pump()
    assert len(released_silent) == 1

    # 清理假引用后验证幂等 close
    ka._client = None
    ka._render = None
    ka.close()
    ka.close()


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsSystemAecCapture 仅在 Windows 可用")
def test_system_aec_capture_init_failure_and_non_windows_guard(monkeypatch: Any) -> None:
    """验证设备初始化失败立即上报明确错误，以及非 Windows 平台的显式构造守卫。"""
    cap = WindowsSystemAecCapture(WindowsAecConfig(sample_rate=16000, chunk_ms=40))

    class _NoopKeepalive:
        def start(self) -> bool:
            return True

        def pump(self) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(aec_mod, "_WasapiSilentRenderKeepalive", _NoopKeepalive)
    monkeypatch.setattr(cap, "_create_source_dmo", lambda: (_ for _ in ()).throw(RuntimeError("mock audio device missing")))

    with pytest.raises(RuntimeError, match="mock audio device missing"):
        cap.start(lambda _b: None, timeout_s=2.0)
    cap.stop()

    # 非 Windows 平台禁止实例化 WindowsSystemAecCapture 与 WindowsAecFilterProcessor
    monkeypatch.setattr(aec_mod, "_IS_WIN", False)
    with pytest.raises(RuntimeError, match="only supported on Windows"):
        WindowsSystemAecCapture()
    with pytest.raises(RuntimeError, match="only supported on Windows"):
        WindowsAecFilterProcessor()


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsSystemAecCapture 仅在 Windows 可用")
def test_system_aec_capture_reconnect_survives_transient_dmo_failure_and_callback_error(monkeypatch: Any) -> None:
    """回归验证：流中断重连期间 `_create_source_dmo` 临时失败（dmo=None）时绝不空指针调用 `proc_out`，且设备恢复后自动续流。"""
    proc_out_calls: list[int] = []
    create_attempts = {"n": 0}
    chunks: list[bytes] = []
    chunk_ev = threading.Event()
    recovered_ev = threading.Event()
    phase = {"step": 0}

    # 构造真实的 ctypes WINFUNCTYPE 回调作为伪造 COM vtable，确保零真实硬件依赖且全链路跑通 `_run_thread`
    real_vtable = aec_mod._vtable
    dmo_handle_1 = ctypes.c_void_p(0x1001)
    dmo_handle_2 = ctypes.c_void_p(0x2002)
    sample_frame = (np.ones(640, dtype=np.int16) * 777).tobytes()

    proc_out_sig = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(aec_mod._DMO_OUTPUT_DATA_BUFFER),
        ctypes.POINTER(aec_mod._DMO_OUTPUT_DATA_BUFFER._fields_[1][1]),
    )
    free_res_sig = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
    release_sig = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

    def _fill_media_buffer(mb_ptr: int) -> None:
        mb_vt = real_vtable(ctypes.c_void_p(mb_ptr))
        fn_setlen = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.wintypes.DWORD)(mb_vt[3])
        fn_getbuf = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.wintypes.DWORD),
        )(mb_vt[5])
        buf_addr = ctypes.c_void_p()
        cur_len = ctypes.wintypes.DWORD(0)
        fn_getbuf(mb_ptr, ctypes.byref(buf_addr), ctypes.byref(cur_len))
        ctypes.memmove(buf_addr.value, sample_frame, len(sample_frame))
        fn_setlen(mb_ptr, len(sample_frame))

    def _on_proc_out(this_ptr: int, _flags: int, _count: int, p_odb: Any, _p_status: Any) -> int:
        # 绝不允许对 NULL 指针调用 ProcessOutput（回归检查！）
        assert this_ptr in (dmo_handle_1.value, dmo_handle_2.value), f"非法 DMO 指针调用: {this_ptr!r}"
        proc_out_calls.append(int(this_ptr))
        phase["step"] += 1
        if this_ptr == dmo_handle_1.value:
            if phase["step"] == 1:
                _fill_media_buffer(p_odb.contents.pBuffer)
                return 0
            # 第 2 次调用返回负 HRESULT，模拟 USB 麦克风掉线 / 音频流中断
            return -2004287484  # AUDCLNT_E_DEVICE_INVALIDATED
        # 重连成功后的新 DMO（dmo_handle_2）：恢复正常音频输出
        _fill_media_buffer(p_odb.contents.pBuffer)
        return 0

    cb_proc_out = proc_out_sig(_on_proc_out)
    cb_free_res = free_res_sig(lambda _this: 0)
    cb_release = release_sig(lambda _this: 0)
    fake_vtbl = (ctypes.c_void_p * 24)()
    fake_vtbl[2] = ctypes.cast(cb_release, ctypes.c_void_p)
    fake_vtbl[19] = ctypes.cast(cb_free_res, ctypes.c_void_p)
    fake_vtbl[22] = ctypes.cast(cb_proc_out, ctypes.c_void_p)

    class _NoopKeepalive:
        def start(self) -> bool:
            return True

        def pump(self) -> None:
            return None

        def close(self) -> None:
            return None

    cap = WindowsSystemAecCapture(WindowsAecConfig(sample_rate=24000, chunk_ms=40, device_poll_interval_s=99.0))

    def _fake_create_dmo() -> tuple[ctypes.c_void_p, tuple[str, str]]:
        create_attempts["n"] += 1
        if create_attempts["n"] == 1:
            return dmo_handle_1, ("spk-1", "mic-1")
        if create_attempts["n"] == 2:
            # 模拟设备重连瞬间尚未就绪而抛出异常（此前此处会导致下一轮 proc_out(None) 崩溃）
            raise RuntimeError("transient USB audio reconnect failure")
        return dmo_handle_2, ("spk-2", "mic-2")

    monkeypatch.setattr(aec_mod, "_WasapiSilentRenderKeepalive", _NoopKeepalive)
    monkeypatch.setattr(aec_mod, "_vtable", lambda _ptr: fake_vtbl)
    monkeypatch.setattr(aec_mod, "_com_release", lambda _ptr: None)
    monkeypatch.setattr(cap, "_create_source_dmo", _fake_create_dmo)

    def _on_chunk(data: bytes) -> None:
        chunks.append(data)
        chunk_ev.set()
        if len(chunks) == 1:
            # 验证回调抛异常不会杀死采集线程
            raise ValueError("transient consumer callback error")
        if cap.active_devices == ("spk-2", "mic-2"):
            recovered_ev.set()

    try:
        cap.start(_on_chunk, timeout_s=3.0)
        # 幂等重复 start 不启动第二个线程
        t_first = cap._thread
        cap.start(_on_chunk, timeout_s=1.0)
        assert cap._thread is t_first

        assert chunk_ev.wait(timeout=2.0)
        assert recovered_ev.wait(timeout=3.0), f"重连未成功恢复，create_attempts={create_attempts['n']}"
        assert create_attempts["n"] >= 3
        assert cap.active_devices == ("spk-2", "mic-2")
        # 16k -> 24k 40ms 重采样帧长应为 960 样本 = 1920 字节
        assert all(len(c) == 960 * 2 for c in chunks)
        assert dmo_handle_1.value in proc_out_calls and dmo_handle_2.value in proc_out_calls
    finally:
        t0 = time.monotonic()
        cap.stop()
        cap.stop()  # 幂等关闭
        assert (time.monotonic() - t0) < 1.5


def test_iter_windows_system_aec_queue_backpressure_and_graceful_cancel(monkeypatch: Any) -> None:
    """验证异步生成器队列满（>64 帧）时丢弃最旧帧防内存膨胀，且消费取消时优雅调用 `stop()`。"""
    stopped = threading.Event()
    on_chunk_holder: dict[str, Callable[[bytes], None]] = {}

    class _FakeCapture:
        def __init__(self, cfg: WindowsAecConfig) -> None:
            self.cfg = cfg

        def start(self, on_chunk: Callable[[bytes], None]) -> None:
            on_chunk_holder["cb"] = on_chunk
            # 启动阶段立即推送 80 个带序号标记的块（超过队列上限 64）
            for i in range(80):
                on_chunk(i.to_bytes(4, "little"))

        def stop(self) -> None:
            stopped.set()

    monkeypatch.setattr(aec_mod, "WindowsSystemAecCapture", _FakeCapture)

    async def _run() -> list[int]:
        got: list[int] = []
        agen = iter_windows_system_aec_pcm16(sample_rate=16000, chunk_ms=40)
        try:
            async for chunk in agen:
                got.append(int.from_bytes(chunk, "little"))
                if len(got) >= 5:
                    break
        finally:
            await agen.aclose()
        return got

    received_ids = asyncio.run(_run())
    assert stopped.is_set(), "异步生成器关闭时必须调用 cap.stop()"
    # 前 16 个最旧帧（0..15）在背压下被丢弃，首个读到的帧序号 >= 16（最新 64 帧窗口）
    assert received_ids[0] == 16
    assert received_ids == [16, 17, 18, 19, 20]


def test_stereo_to_mono_wav_downmix_and_resample_boundary(tmp_path: Path) -> None:
    """验证双声道（48kHz stereo）音频流混单声道并重采样至 16kHz PCM16 的边界正确性。"""
    wav_path = tmp_path / "stereo_48k.wav"
    sr = 48000
    n_frames = 4800  # 100ms
    left = np.full(n_frames, 12000, dtype=np.int16)
    right = np.full(n_frames, -4000, dtype=np.int16)
    interleaved = np.empty(n_frames * 2, dtype=np.int16)
    interleaved[0::2] = left
    interleaved[1::2] = right

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(interleaved.tobytes())

    async def _collect() -> bytes:
        buf = bytearray()
        async for chunk in mic_mod.iter_wav_pcm16(wav_path, chunk_ms=20, realtime=False):
            buf.extend(chunk)
        return bytes(buf)

    raw_mono_16k = asyncio.run(_collect())
    mono_samples = np.frombuffer(raw_mono_16k, dtype=np.int16)
    # 100ms @ 16kHz = 1600 样本，均值 (12000 + (-4000)) / 2 = 4000
    assert mono_samples.size == 1600
    assert np.all(np.abs(mono_samples.astype(np.int32) - 4000) <= 2)


@pytest.mark.skipif(sys.platform != "win32", reason="WindowsSystemAecCapture 仅在 Windows 可用")
def test_system_aec_capture_default_device_hot_switch_triggers_rebind(monkeypatch: Any) -> None:
    """验证默认播放/录音设备热切换（耳机 <-> 音箱）被周期轮询捕获并自动重绑新端点。"""
    real_vtable = aec_mod._vtable
    dmo_1 = ctypes.c_void_p(0x3001)
    dmo_2 = ctypes.c_void_p(0x3002)
    sample_frame = (np.ones(640, dtype=np.int16) * 512).tobytes()
    rebound_ev = threading.Event()
    endpoint_state = {"pair": ("spk-old", "mic-old")}
    create_n = {"n": 0}

    proc_out_sig = ctypes.WINFUNCTYPE(
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(aec_mod._DMO_OUTPUT_DATA_BUFFER),
        ctypes.POINTER(aec_mod._DMO_OUTPUT_DATA_BUFFER._fields_[1][1]),
    )
    free_res_sig = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
    release_sig = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

    def _on_proc_out(_this_ptr: int, _flags: int, _count: int, p_odb: Any, _p_status: Any) -> int:
        mb_ptr = p_odb.contents.pBuffer
        mb_vt = real_vtable(ctypes.c_void_p(mb_ptr))
        fn_setlen = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.wintypes.DWORD)(mb_vt[3])
        fn_getbuf = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.wintypes.DWORD),
        )(mb_vt[5])
        buf_addr = ctypes.c_void_p()
        cur_len = ctypes.wintypes.DWORD(0)
        fn_getbuf(mb_ptr, ctypes.byref(buf_addr), ctypes.byref(cur_len))
        ctypes.memmove(buf_addr.value, sample_frame, len(sample_frame))
        fn_setlen(mb_ptr, len(sample_frame))
        return 0

    cb_proc_out = proc_out_sig(_on_proc_out)
    cb_free_res = free_res_sig(lambda _this: 0)
    cb_release = release_sig(lambda _this: 0)
    fake_vtbl = (ctypes.c_void_p * 24)()
    fake_vtbl[2] = ctypes.cast(cb_release, ctypes.c_void_p)
    fake_vtbl[19] = ctypes.cast(cb_free_res, ctypes.c_void_p)
    fake_vtbl[22] = ctypes.cast(cb_proc_out, ctypes.c_void_p)

    class _NoopKeepalive:
        def start(self) -> bool:
            return True

        def pump(self) -> None:
            return None

        def close(self) -> None:
            return None

    cap = WindowsSystemAecCapture(WindowsAecConfig(sample_rate=16000, chunk_ms=40, device_poll_interval_s=0.05))

    def _fake_create_dmo() -> tuple[ctypes.c_void_p, tuple[str, str]]:
        create_n["n"] += 1
        if create_n["n"] == 1:
            return dmo_1, ("spk-old", "mic-old")
        return dmo_2, ("spk-new", "mic-new")

    monkeypatch.setattr(aec_mod, "_WasapiSilentRenderKeepalive", _NoopKeepalive)
    monkeypatch.setattr(aec_mod, "_vtable", lambda _ptr: fake_vtbl)
    monkeypatch.setattr(aec_mod, "_com_release", lambda _ptr: None)
    monkeypatch.setattr(
        aec_mod,
        "_query_default_endpoints_in_com",
        lambda: (0, 0, endpoint_state["pair"][0], endpoint_state["pair"][1]),
    )
    monkeypatch.setattr(cap, "_create_source_dmo", _fake_create_dmo)

    def _on_chunk(_data: bytes) -> None:
        if cap.active_devices == ("spk-new", "mic-new"):
            rebound_ev.set()

    try:
        cap.start(_on_chunk, timeout_s=2.0)
        assert cap.active_devices == ("spk-old", "mic-old")
        endpoint_state["pair"] = ("spk-new", "mic-new")
        assert rebound_ev.wait(timeout=2.5), f"设备热切换未触发重绑，active_devices={cap.active_devices}"
        assert create_n["n"] >= 2
    finally:
        cap.stop()
