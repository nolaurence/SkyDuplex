"""Tests for Windows System-Wide AEC (`windows_aec.py`) and Sidecar `/v1/audio/mic` WebSocket."""
from __future__ import annotations

import math
import sys
import threading
import time
from typing import Callable

import numpy as np
import pytest
from starlette.testclient import TestClient

from skydive_agent.api.server import create_app
from skydive_agent.audio.windows_aec import (
    WindowsAecConfig,
    WindowsAecFilterProcessor,
    WindowsSystemAecCapture,
    is_windows_system_aec_available,
    resample_pcm16_mono,
)


def _rms_db(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    val = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    return 20.0 * math.log10(max(1e-7, val))


def test_resample_pcm16_mono() -> None:
    t = np.arange(1600, dtype=np.float32) / 16000.0
    pcm16 = np.clip(np.sin(2 * np.pi * 440.0 * t) * 16000, -32768, 32767).astype(np.int16).tobytes()
    assert resample_pcm16_mono(pcm16, 16000, 16000) == pcm16
    up = resample_pcm16_mono(pcm16, 16000, 24000)
    assert len(up) == 2400 * 2
    assert resample_pcm16_mono(b"", 16000, 24000) == b""


def test_audio_mic_ws_streams_binary_pcm16_and_stops_cleanly() -> None:
    stopped = threading.Event()
    started_cfg: list[WindowsAecConfig] = []

    class _FakeCapture:
        def __init__(self, cfg: WindowsAecConfig) -> None:
            self.cfg = cfg
            self._stop = threading.Event()
            self._thread: threading.Thread | None = None

        def start(self, on_chunk: Callable[[bytes], None]) -> None:
            started_cfg.append(self.cfg)
            frame = (np.ones(640, dtype=np.int16) * 1234).tobytes()

            def _emit() -> None:
                while not self._stop.is_set():
                    on_chunk(frame)
                    self._stop.wait(0.015)

            self._thread = threading.Thread(target=_emit, daemon=True)
            self._thread.start()

        def stop(self) -> None:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=1.0)
            stopped.set()

    app = create_app()
    app.state.system_aec_factory = _FakeCapture

    with TestClient(app) as client:
        with client.websocket_connect("/v1/audio/mic?sample_rate=16000&chunk_ms=40") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "mic.ready"
            assert ready["backend"] == "windows_system_aec"
            assert ready["sampleRate"] == 16000
            chunk1 = ws.receive_bytes()
            chunk2 = ws.receive_bytes()
            assert len(chunk1) == 640 * 2
            assert len(chunk2) == 640 * 2

    assert started_cfg and started_cfg[0].sample_rate == 16000
    assert stopped.wait(timeout=2.0), "Capture should stop cleanly on WS disconnect"


def test_audio_mic_ws_reports_unavailable_on_init_error() -> None:
    class _FailingCapture:
        def __init__(self, _cfg: WindowsAecConfig) -> None:
            pass

        def start(self, _on_chunk: Callable[[bytes], None]) -> None:
            raise RuntimeError("no audio device")

        def stop(self) -> None:
            pass

    app = create_app()
    app.state.system_aec_factory = _FailingCapture

    with TestClient(app) as client:
        with client.websocket_connect("/v1/audio/mic?sample_rate=16000") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "mic.unavailable"
            assert "no audio device" in msg["reason"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP only runs on Windows")
def test_windows_aec_cancels_video_echo_and_preserves_human_voice() -> None:
    assert is_windows_system_aec_available() is True

    sr = 16000
    n = sr * 3
    rng = np.random.default_rng(123)
    t = np.arange(n, dtype=np.float64) / sr
    # Simulated video playback audio (broadband speech-like modulated signal)
    video = 0.35 * rng.standard_normal(n) * (0.5 + 0.5 * np.sin(2.0 * np.pi * 3.0 * t))
    # Simulated speaker / headset echo (40ms delay + secondary reflection at 65ms)
    echo = np.zeros(n, dtype=np.float64)
    echo[640:] += 0.6 * video[:-640]
    echo[1040:] += 0.25 * video[:-1040]
    # Human speaks simultaneously only during the last second (2.0s..3.0s)
    human = np.zeros(n, dtype=np.float64)
    human[sr * 2 :] = 0.25 * np.sin(2.0 * np.pi * 220.0 * t[sr * 2 :]) + 0.15 * np.sin(
        2.0 * np.pi * 660.0 * t[sr * 2 :]
    )
    mic = echo + human

    spk_pcm = np.clip(video * 32767.0, -32768, 32767).astype(np.int16).tobytes()
    mic_pcm = np.clip(mic * 32767.0, -32768, 32767).astype(np.int16).tobytes()

    # Default config disables mic noise suppression & center clipping so human voice stays natural
    # while still cancelling playing video audio via WASAPI loopback reference.
    cfg = WindowsAecConfig()
    assert cfg.noise_suppression is False
    assert cfg.center_clip is False
    assert cfg.agc is False
    proc = WindowsAecFilterProcessor(cfg)
    out_bytes = proc.process(mic_pcm, spk_pcm)
    out = np.frombuffer(out_bytes, dtype=np.int16).astype(np.float64) / 32768.0
    assert out.size >= sr * 2.5

    # Video-only region (1.0s..2.0s after convergence): expect >25 dB echo reduction
    erle_db = _rms_db(mic[sr : 2 * sr]) - _rms_db(out[sr : 2 * sr])
    assert erle_db > 25.0, f"Expected >25 dB video echo cancellation, got {erle_db:.1f} dB"

    # Double-talk region (2.0s..3.0s): human speech must remain clearly audible
    human_out_db = _rms_db(out[2 * sr :])
    assert human_out_db > -20.0, f"Human speech attenuated too much during double-talk: {human_out_db:.1f} dB"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Voice Capture DSP only runs on Windows")
def test_windows_system_aec_live_source_capture() -> None:
    if not is_windows_system_aec_available():
        pytest.skip("CWMAudioAEC unavailable in this Windows environment")

    received: list[bytes] = []
    cap = WindowsSystemAecCapture(WindowsAecConfig(sample_rate=16000, chunk_ms=40))
    try:
        try:
            cap.start(received.append, timeout_s=4.0)
        except RuntimeError as exc:
            msg = str(exc).lower()
            if any(tok in msg for tok in ("0x80070490", "0x88890004", "0x8889000f", "no audio", "not found")):
                pytest.skip(f"No physical audio capture/render endpoint in this Windows runner: {exc}")
            raise
        deadline = time.monotonic() + 2.5
        while len(received) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        cap.stop()

    assert len(received) >= 3, f"Expected >=3 live AEC audio chunks, got {len(received)}"
    assert all(len(c) == 640 * 2 for c in received)
