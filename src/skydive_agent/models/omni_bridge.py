"""Lightweight zero-PyTorch WebSocket <-> HTTP SSE bridge for `OpenBMB/llama.cpp-omni`.

Exposes `WS /v1/local-omni/ws` on Python Sidecar so Electron's `RealtimeVoiceManager` (`local_omni`)
can stream 16kHz PCM16 microphone audio + low-FPS JPEG screen frames + barge-in interrupts directly
into `llama-omni-server`'s native HTTP SSE protocol:
  - `POST /v1/stream/omni_init`
  - `POST /v1/stream/prefill`
  - `POST /v1/stream/decode` (SSE)
  - `POST /v1/stream/break`
and receive streaming text + 24kHz PCM16 synthesized TTS audio (`tts_wav/wav_*.wav`) back over WS!
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import shutil
import tempfile
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image
from starlette.websockets import WebSocket, WebSocketDisconnect

_AUDIO_IN_SR = 16000
_AUDIO_OUT_SR = 24000
_CHUNK_BYTES_1S = _AUDIO_IN_SR * 2  # 1.0s of 16kHz mono PCM16
_TOOL_TAG_RE = re.compile(r"<tool>\s*(\{.*?\})\s*</tool>", re.DOTALL | re.IGNORECASE)


def write_pcm16_wav(path: Path, pcm16_bytes: bytes, sample_rate: int = _AUDIO_IN_SR) -> Path:
    """Write raw mono PCM16 bytes to a standard WAV file (stdlib `wave`, zero external deps)."""
    min_bytes = 1600 * 2  # >= 100ms required by llama-omni-server APM
    if len(pcm16_bytes) < min_bytes:
        pcm16_bytes = pcm16_bytes + b"\x00" * (min_bytes - len(pcm16_bytes))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16_bytes)
    return path


def read_wav_as_pcm16_24k_b64(wav_path: Path) -> str | None:
    """Read a synthesized TTS WAV file and return 24kHz mono PCM16 base64 for Electron playback."""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if not raw or sw != 2:
            return None
        samples = np.frombuffer(raw, dtype=np.int16)
        if n_ch > 1:
            samples = samples.reshape(-1, n_ch)[:, 0]
        if sr != _AUDIO_OUT_SR and samples.size > 1:
            n_dst = max(1, int(round(samples.size * _AUDIO_OUT_SR / float(sr))))
            x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
            samples = np.clip(np.round(np.interp(x_new, x_old, samples.astype(np.float32))), -32768, 32767).astype(
                np.int16
            )
        return base64.b64encode(samples.tobytes()).decode("ascii")
    except Exception:
        return None


def parse_omni_sse_lines(lines: list[str]) -> dict[str, Any]:
    """Parse SSE `data: {...}` lines returned by `llama-omni-server /v1/stream/decode`."""
    is_listen = True
    end_of_turn = False
    texts: list[str] = []
    for raw_line in lines:
        s = raw_line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if payload == "[DONE]":
            break
        try:
            ev = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if "is_listen" in ev:
            is_listen = bool(ev["is_listen"])
        if "end_of_turn" in ev:
            end_of_turn = bool(ev["end_of_turn"])
        if isinstance(ev.get("text"), str) and ev["text"]:
            texts.append(ev["text"])
        elif isinstance(ev.get("content"), str) and ev["content"]:
            texts.append(ev["content"])
    return {
        "is_listen": is_listen,
        "end_of_turn": end_of_turn,
        "text": "".join(texts),
    }


def extract_tool_calls(text: str) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for m in _TOOL_TAG_RE.finditer(text or ""):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict) and isinstance(obj.get("name"), str):
                calls.append({"name": obj["name"], "arguments": obj.get("arguments") or {}})
        except json.JSONDecodeError:
            continue
    return calls


class LocalOmniDuplexBridge:
    """Bridges one Electron WebSocket (`/v1/local-omni/ws`) to local `llama-omni-server` HTTP SSE."""

    def __init__(
        self,
        ws: WebSocket,
        *,
        server_base_url: str,
        model_dir: Path,
        model_id: str = "minicpm-o-4.5",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.ws = ws
        self.server_base_url = server_base_url.rstrip("/")
        self.model_dir = model_dir
        self.model_id = model_id
        self._owns_client = http_client is None
        # `trust_env=False` ensures Windows Clash/V2Ray system proxies never hijack 127.0.0.1
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=8.0),
            trust_env=False,
        )
        self._work_dir = Path(tempfile.mkdtemp(prefix="skydive_omni_bridge_"))
        self._temp_dir = self._work_dir / "inputs"
        self._output_dir = self._work_dir / "outputs"
        self._temp_dir.mkdir(parents=True, exist_ok=True)
        (self._output_dir / "tts_wav").mkdir(parents=True, exist_ok=True)
        (self._output_dir / "tts_txt").mkdir(parents=True, exist_ok=True)
        self._seen_wavs: set[str] = set()
        self._chunk_cnt = 0
        self._initialized = False
        self._use_tts = True

    def _find_ref_audio(self) -> str | None:
        for base in (self.model_dir / "assets", self.model_dir):
            if not base.is_dir():
                continue
            for wav in sorted(base.glob("*.wav")):
                return str(wav)
        return None

    async def _omni_init(self, *, system_prompt: str, use_tts: bool) -> None:
        self._use_tts = use_tts
        self._chunk_cnt = 0
        self._seen_wavs.clear()

        tts_bin_dir = self.model_dir / "tts"
        prompt_head = (system_prompt or "Streaming Duplex Conversation! You are a helpful assistant.").strip()
        req_body: dict[str, Any] = {
            "media_type": 2,
            "use_tts": bool(use_tts and tts_bin_dir.is_dir()),
            "duplex_mode": True,
            "model_dir": str(self.model_dir),
            "tts_bin_dir": str(tts_bin_dir),
            "tts_gpu_layers": 100,
            "token2wav_device": "gpu:0",
            "output_dir": str(self._output_dir),
            "voice_clone_prompt": f"<|im_start|>system\n{prompt_head}\n<|audio_start|>",
            "assistant_prompt": "<|audio_end|><|im_end|>\n",
        }
        if ref_wav := self._find_ref_audio():
            req_body["voice_audio"] = ref_wav

        resp = await self._client.post(f"{self.server_base_url}/v1/stream/omni_init", json=req_body, timeout=120.0)
        if resp.status_code != 200:
            raise RuntimeError(f"llama-omni-server omni_init 失败 (HTTP {resp.status_code}): {resp.text[:240]}")
        self._initialized = True

    def _collect_new_wav_chunks(self) -> list[str]:
        """Collect newly synthesized 24kHz TTS WAV files written by `llama-omni-server`."""
        tts_dir = self._output_dir / "tts_wav"
        if not tts_dir.is_dir():
            return []
        b64_list: list[str] = []
        for wav in sorted(tts_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime if p.exists() else 0):
            key = wav.name
            if key in self._seen_wavs:
                continue
            if wav.stat().st_size < 100:
                continue
            b64 = read_wav_as_pcm16_24k_b64(wav)
            if b64:
                self._seen_wavs.add(key)
                b64_list.append(b64)
        return b64_list

    async def _step_chunk(self, pcm16_1s: bytes, frame_jpeg: bytes | None) -> list[dict[str, Any]]:
        cnt = self._chunk_cnt
        self._chunk_cnt += 1

        wav_path = write_pcm16_wav(self._temp_dir / f"duplex_{cnt}.wav", pcm16_1s, _AUDIO_IN_SR)
        img_path_str = ""
        img_path: Path | None = None
        if frame_jpeg:
            try:
                img_path = self._temp_dir / f"duplex_{cnt}.png"
                with Image.open(io.BytesIO(frame_jpeg)) as im:
                    im.convert("RGB").save(img_path, format="PNG")
                img_path_str = str(img_path)
            except Exception:
                img_path = None
                img_path_str = ""

        try:
            prefill_body = {
                "audio_path_prefix": str(wav_path),
                "img_path_prefix": img_path_str,
                "cnt": cnt,
                "max_slice_nums": 1,
            }
            p_resp = await self._client.post(f"{self.server_base_url}/v1/stream/prefill", json=prefill_body, timeout=30.0)
            if p_resp.status_code != 200:
                raise RuntimeError(f"prefill 失败 (HTTP {p_resp.status_code}): {p_resp.text[:200]}")

            d_resp = await self._client.post(
                f"{self.server_base_url}/v1/stream/decode",
                json={"stream": True, "length_penalty": 1.1},
                timeout=120.0,
            )
            if d_resp.status_code != 200:
                raise RuntimeError(f"decode 失败 (HTTP {d_resp.status_code}): {d_resp.text[:200]}")

            parsed = parse_omni_sse_lines(d_resp.text.splitlines())
            new_audio_b64s = self._collect_new_wav_chunks() if self._use_tts else []

            events: list[dict[str, Any]] = []
            raw_text = str(parsed["text"] or "")
            for tc in extract_tool_calls(raw_text):
                events.append({"type": "tool_call", **tc})

            clean_text = _TOOL_TAG_RE.sub("", raw_text).strip()
            ev_type = "response.done" if parsed["end_of_turn"] else "response.output.delta"
            kind = "listen" if parsed["is_listen"] else "speak"

            if new_audio_b64s:
                for idx, aud_b64 in enumerate(new_audio_b64s):
                    events.append(
                        {
                            "type": ev_type if idx == len(new_audio_b64s) - 1 else "response.output.delta",
                            "kind": kind,
                            "text": clean_text if idx == 0 else "",
                            "audio": aud_b64,
                            "end_of_turn": parsed["end_of_turn"] if idx == len(new_audio_b64s) - 1 else False,
                        }
                    )
            else:
                events.append(
                    {
                        "type": ev_type,
                        "kind": kind,
                        "text": clean_text,
                        "audio": None,
                        "end_of_turn": parsed["end_of_turn"],
                    }
                )
            return events
        finally:
            wav_path.unlink(missing_ok=True)
            if img_path is not None:
                img_path.unlink(missing_ok=True)

    async def _send_break(self, reason: str = "barge_in") -> None:
        try:
            await self._client.post(
                f"{self.server_base_url}/v1/stream/break",
                json={"reason": reason},
                timeout=8.0,
            )
        except Exception:
            pass

    async def run(self) -> None:
        await self.ws.accept()
        pcm_buf = bytearray()
        latest_frame_jpeg: bytes | None = None
        try:
            while True:
                raw = await self.ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")

                if mtype == "session.init":
                    payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
                    sys_prompt = str(payload.get("system_prompt") or "")
                    use_tts = bool(payload.get("use_tts", True))
                    try:
                        await self._omni_init(system_prompt=sys_prompt, use_tts=use_tts)
                        await self.ws.send_json(
                            {
                                "type": "session.created",
                                "mode": "full_duplex",
                                "modelId": self.model_id,
                                "sampleRateOut": _AUDIO_OUT_SR,
                            }
                        )
                    except Exception as exc:
                        await self.ws.send_json({"type": "error", "message": str(exc)[:240]})
                        return
                    continue

                if mtype == "input_image_buffer.append":
                    img_b64 = msg.get("image")
                    if isinstance(img_b64, str) and img_b64:
                        try:
                            latest_frame_jpeg = base64.b64decode(img_b64)
                        except Exception:
                            pass
                    continue

                if mtype == "response.cancel":
                    pcm_buf.clear()
                    await self._send_break("barge_in")
                    continue

                if mtype == "input_audio_buffer.append":
                    if not self._initialized:
                        continue
                    aud_b64 = msg.get("audio")
                    if isinstance(aud_b64, str) and aud_b64:
                        try:
                            pcm_buf.extend(base64.b64decode(aud_b64))
                        except Exception:
                            continue
                    while len(pcm_buf) >= _CHUNK_BYTES_1S:
                        chunk = bytes(pcm_buf[:_CHUNK_BYTES_1S])
                        del pcm_buf[:_CHUNK_BYTES_1S]
                        frame_in = latest_frame_jpeg
                        latest_frame_jpeg = None
                        try:
                            events = await self._step_chunk(chunk, frame_in)
                            for ev in events:
                                await self.ws.send_json(ev)
                        except Exception as exc:
                            await self.ws.send_json({"type": "error", "message": str(exc)[:240]})
                            return
        except WebSocketDisconnect:
            await self._send_break("ws_disconnect")
        finally:
            if self._owns_client:
                await self._client.aclose()
            shutil.rmtree(self._work_dir, ignore_errors=True)
