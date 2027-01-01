"""Lightweight zero-PyTorch WebSocket <-> HTTP SSE bridge for `OpenBMB/llama.cpp-omni`.

Exposes `WS /v1/local-omni/ws` on Python Sidecar so Electron's `RealtimeVoiceManager` (`local_omni`)
can stream 16kHz PCM16 microphone audio + low-FPS JPEG screen frames + barge-in interrupts directly
into `llama-omni-server`'s native HTTP SSE protocol:
  - `POST /v1/stream/omni_init`             (called ONCE per llama-server process lifetime!)
  - `POST /v1/stream/update_session_config` (called on subsequent reconnects / session resets)
  - `POST /v1/stream/prefill`
  - `POST /v1/stream/decode` (SSE)
  - `POST /v1/stream/break`
and receive streaming text + 24kHz PCM16 synthesized TTS audio (`tts_wav/wav_*.wav` or
`round_NNN/tts_wav/wav_*.wav`) back over WS without blocking the receive loop.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..audio.vad import make_vad
from ..config import VADConfig
from ..sidecar.fast_path import match_fast_path_commands

_AUDIO_IN_SR = 16000
_AUDIO_OUT_SR = 24000
_CHUNK_BYTES_1S = _AUDIO_IN_SR * 2  # 1.0s of 16kHz mono PCM16
_MAX_BUFFERED_BYTES = _CHUNK_BYTES_1S * 3  # Cap backlog to 3s to prevent latency drift
_TOOL_TAG_RE = re.compile(r"<tool(?:_call)?>\s*(\{.*?\})\s*</tool(?:_call)?>", re.DOTALL | re.IGNORECASE)
_WAV_IDX_RE = re.compile(r"wav_(\d+)")

# Default duplex turn-taking tuning: gently raise `listen_prob_scale` from 1.0 to 1.12
# (1.5+ makes MiniCPM-o stay stuck in LISTEN forever) + 2-chunk startup protection.
_DEFAULT_LISTEN_PROB_SCALE = 1.12
_DEFAULT_FORCE_LISTEN_COUNT = 2

# Low-latency streaming & audio defaults (overridable via env vars)
# 650ms hangover keeps natural Chinese commands (e.g. "然后把第三行的那个窗口... 关掉") intact
# without slicing off the trailing action verb mid-breath.
_DEFAULT_VAD_HANGOVER_MS = 650
_DEFAULT_VISION_INTERVAL_S = 2.5
_DEFAULT_CONTEXT_ROLLOVER_CHUNKS = 140
_WAV_POLL_ACTIVE_S = 0.035
_WAV_POLL_IDLE_S = 0.15
_STREAM_DELTA_FLUSH_MS = 80.0
_TTS_ECHO_WINDOW_S = 8.0
_NORM_STRIP_RE = re.compile(r"[\s。，！？,.!?~～、：:;；\"'“”‘’()（）\[\]【】]+")
_NOISE_ONLY_RE = re.compile(r"^[\u3040-\u30ff]{1,2}$")  # stray 1-2 char kana noise from SenseVoice

_STOP_INTENT_RE = re.compile(
    r"^(?:停|停下|停一下|停下来|停掉|别动|别点了|别等了|停止|停止操作|取消任务|全部停止|急停|stop|abort|cancel)$",
    re.IGNORECASE,
)
_STOP_PHRASE_RE = re.compile(
    r"(?:直接停掉|直接停下|都停掉|也停掉|停掉吧|停下来吧|停止操作|停止任务|取消任务|全部停止|"
    r"不需要你干|不用你干|别等了.*停|不用等了.*停|action.*停掉|把.*停掉)",
    re.IGNORECASE,
)
_CONFIRM_YES_RE = re.compile(r"^(?:确认|确认执行|同意|批准|好的执行|是的确认|confirm|approve)$", re.IGNORECASE)
_CONFIRM_NO_RE = re.compile(r"^(?:取消|拒绝|不确认|别执行|不要删除|不要付款|reject|deny)$", re.IGNORECASE)
_STEER_INTENT_RE = re.compile(
    r"(?:不对|不是这个|点错了|换一个|点左边|点右边|点上面|点下面|往左一点|往右一点|再往下|再往上|点旁边)",
    re.IGNORECASE,
)
_QUESTION_ONLY_RE = re.compile(
    r"(?:这是什么|是什么|看到什么|打开的是什么|什么意思|为什么|怎么样|你好|哈喽|嗨|谢谢|太快了|放慢|慢一点|听得到吗|能听到吗)",
    re.IGNORECASE,
)
_DIRECT_DICTATION_RE = re.compile(
    r"^(?:请?(?:帮我|给我)?(?:再|直接|在里面|在这里|往里|往里面)?)?(?:输入|键入|录入|打字|写入|填写|填入|填一下|写一下|写个|打个|输个|输一下|type\s+)",
    re.IGNORECASE,
)
_ACTION_VERB_RE = re.compile(
    r"(?:打开|开一下|启动|开启|关闭|关掉|关了|关上|关一下|退出|点击|点一下|点开|点选|点中|点进|点这个|点那个|双击|右键|"
    r"按一下|按下|敲一下|选中|选一下|选第|勾选|取消勾选|搜索|搜一下|搜下|查一下|查下|输入|键入|录入|打字|写入|填写|填入|填一下|写一下|写个|"
    r"发送|发一下|发给|回复|转发|新建|创建|删除|删掉|删了|移除|最小化|最大化|还原|全屏|置顶|展开|收起|折叠|切换|切到|切回|"
    r"滚动|滑一下|往下|往上|翻页|上一页|下一页|返回|后退|前进|刷新|复制|粘贴|剪切|撤回|撤销|重做|保存|另存为|截图|清空|清掉|回车|换行|"
    r"拖动|拖到|拉一下|挪到|移到|移动到|放大|缩小|播放|暂停|继续播放|静音|取消静音|调大|调小|上一首|下一首|跳过|快进|快退|"
    r"下载|上传|安装|卸载|运行|执行|提交|登录|登出|重命名|点赞|收藏|关注|帮我|给我|请把|麻烦把|回到桌面|"
    r"(?:点|选|开|关|进).{0,8}(?:输入框|搜索框|文本框|对话[框栏]|聊天框|地址栏|按钮|图标|链接|窗口|页面|标签|菜单|这里|那里|第[一二三四五六七八九十\d]+[行个条页项])|"
    r"open\s+|click\s+|search\s+|close\s+|type\s+|scroll\s+|press\s+|select\s+|switch\s+|minimize\s+|maximize\s+)",
    re.IGNORECASE,
)
_UI_DISPOSAL_RE = re.compile(
    r"把.{0,18}(?:窗口|页面|网页|标签|文件|文件夹|按钮|图标|链接|软件|应用|程序|输入框|搜索框|弹窗|提示|视频|音频|音乐|图片|文字|内容|菜单|列表|第[一二三四五六七八九十\d]+[行个条页项])",
    re.IGNORECASE,
)


def _norm_for_echo(text: str) -> str:
    return _NORM_STRIP_RE.sub("", (text or "").strip()).lower()


def is_assistant_tts_echo(
    heard_text: str,
    recent_tts: list[tuple[str, float]],
    *,
    now: float | None = None,
    window_s: float = _TTS_ECHO_WINDOW_S,
) -> bool:
    """Return True if `heard_text` is likely a residual acoustic echo of recent assistant TTS."""
    nh = _norm_for_echo(heard_text)
    if len(nh) < 3:
        return False
    cur = time.monotonic() if now is None else now
    for tts_norm, ts in recent_tts:
        if cur - ts > window_s or len(tts_norm) < 3:
            continue
        if nh in tts_norm or tts_norm in nh:
            return True
        # Character-level overlap ratio (robust to minor ASR substitutions like 您->你)
        common = sum(min(nh.count(ch), tts_norm.count(ch)) for ch in set(nh))
        if (common / len(nh)) >= 0.72 and len(nh) <= len(tts_norm) + 4:
            return True
    return False


def classify_voice_cua_intent(transcript: str) -> dict[str, Any] | None:
    """Classify a side-channel ASR user transcript into a non-blocking CUA tool call (or None for chit-chat)."""
    cleaned = re.sub(r"[。，！？,.!?~～\s]+$", "", (transcript or "").strip()).strip()
    if len(cleaned) < 2:
        return None
    if _STOP_INTENT_RE.fullmatch(cleaned):
        return {"name": "stop_cua", "arguments": {"reason": f"voice_stop:{cleaned}"}}
    if _CONFIRM_YES_RE.fullmatch(cleaned):
        return {"name": "confirm_cua", "arguments": {"approved": True}}
    if _CONFIRM_NO_RE.fullmatch(cleaned):
        return {"name": "confirm_cua", "arguments": {"approved": False}}
    if match_fast_path_commands(cleaned) is not None:
        return {"name": "run_cua", "arguments": {"intent": cleaned, "mode": "fast"}}
    if _STEER_INTENT_RE.search(cleaned):
        return {"name": "steer_cua", "arguments": {"feedback": cleaned}}
    # Explicit typing/dictation commands (e.g. "输入你好", "输入停止", "帮我输入谢谢") can contain greeting/stop words
    # as the text payload — route them BEFORE stop-phrase / `_QUESTION_ONLY_RE` checks!
    if _DIRECT_DICTATION_RE.search(cleaned):
        return {"name": "run_cua", "arguments": {"intent": cleaned, "mode": "auto"}}
    if _STOP_PHRASE_RE.search(cleaned):
        return {"name": "stop_cua", "arguments": {"reason": f"voice_stop:{cleaned}"}}
    # Skip pure greetings / screen questions (e.g. "你现在看到我打开的是什么", "太快了放慢一点")
    if _QUESTION_ONLY_RE.search(cleaned):
        return None
    if _ACTION_VERB_RE.search(cleaned) or _UI_DISPOSAL_RE.search(cleaned):
        return {"name": "run_cua", "arguments": {"intent": cleaned, "mode": "auto"}}
    return None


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


def parse_omni_sse_event(raw_line: str) -> tuple[bool, dict[str, Any] | None]:
    """Parse a single SSE `data: ...` line.

    Returns `(is_done, event_dict_or_none)` for zero-wait incremental streaming.
    """
    s = raw_line.strip()
    if not s.startswith("data:"):
        return False, None
    payload = s[5:].strip()
    if payload == "[DONE]":
        return True, None
    try:
        ev = json.loads(payload)
    except json.JSONDecodeError:
        return False, None
    if not isinstance(ev, dict):
        return False, None
    return False, ev


def parse_omni_sse_lines(lines: list[str]) -> dict[str, Any]:
    """Parse SSE `data: {...}` lines returned by `llama-omni-server /v1/stream/decode`."""
    is_listen = True
    end_of_turn = False
    texts: list[str] = []
    for raw_line in lines:
        is_done, ev = parse_omni_sse_event(raw_line)
        if is_done:
            break
        if ev is None:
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


def _post_json_stdlib(url: str, body: dict[str, Any], timeout_s: float = 120.0) -> tuple[int, str]:
    """One-shot HTTP/1.1 POST via stdlib `urllib` (no proxy, Connection: close).

    Mirrors Comni's own workaround for Windows `llama-server` returning a bare 502 on the very
    first POST sent over `httpx/h11` persistent connections.
    """
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connection": "close",
            "User-Agent": "SkyDuplex/0.0.2",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            err_text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_text = str(exc)
        return int(exc.code), err_text


def _get_health_stdlib(url: str, timeout_s: float = 2.0) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout_s) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except Exception:
        return 0


class LocalOmniDuplexBridge:
    """Bridges one Electron WebSocket (`/v1/local-omni/ws`) to local `llama-omni-server` HTTP SSE."""

    def __init__(
        self,
        ws: WebSocket,
        *,
        server_base_url: str,
        model_dir: Path,
        model_id: str = "minicpm-o-4.5",
        shared_state: dict[str, Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        asr: Any | None = None,
        vad_cfg: VADConfig | None = None,
    ) -> None:
        self.ws = ws
        self.server_base_url = server_base_url.rstrip("/")
        self.model_dir = model_dir
        self.model_id = model_id
        self._shared = shared_state if shared_state is not None else {}
        self._injected_client = http_client is not None
        self._owns_client = http_client is None
        self._asr = asr
        self._vad = None
        if asr is not None:
            vcfg = copy.deepcopy(vad_cfg) if vad_cfg is not None else VADConfig()
            # Chromium AEC-processed Windows mic audio can sit around -45..-35 dBFS;
            # keep a gentle floor + 650ms hangover so spoken CUA commands are never dropped.
            vcfg.speech_dbfs = min(-46.0, float(getattr(vcfg, "speech_dbfs", -38.0)))
            vcfg.silero_threshold = min(0.35, float(getattr(vcfg, "silero_threshold", 0.5)))
            env_hang = os.environ.get("SKYDIVE_OMNI_VAD_HANGOVER_MS")
            try:
                vcfg.hangover_ms = max(120, int(env_hang)) if env_hang else _DEFAULT_VAD_HANGOVER_MS
            except ValueError:
                vcfg.hangover_ms = _DEFAULT_VAD_HANGOVER_MS
            vcfg.streaming_partial = False
            self._vad = make_vad(vcfg)
        self._last_dispatched_intent: tuple[str, float] = ("", 0.0)
        self._recent_tts_texts: list[tuple[str, float]] = []
        self._turn_tts_accum: str = ""
        # `trust_env=False` ensures Windows Clash/V2Ray system proxies never hijack 127.0.0.1
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=8.0),
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=60.0),
            trust_env=False,
        )
        self._temp_dir = Path(tempfile.mkdtemp(prefix="skydive_omni_inputs_"))
        saved_out = self._shared.get("output_dir")
        if isinstance(saved_out, str) and saved_out and Path(saved_out).exists():
            self._output_dir = Path(saved_out)
        else:
            self._output_dir = Path(tempfile.mkdtemp(prefix="skydive_omni_out_"))
            self._shared["output_dir"] = str(self._output_dir)
        self._owns_output_dir = shared_state is None
        self._ensure_output_subdirs()

        self._seen_wavs: set[str] = set()
        self._chunk_cnt = 0
        self._chunks_since_reset = 0
        self._session_upd_body: dict[str, Any] | None = None
        self._initialized = False
        self._use_tts = True
        self._ws_send_lock = asyncio.Lock()
        self._last_vision_sent_at = 0.0
        self._last_vision_bytes: bytes | None = None
        env_vis = os.environ.get("SKYDIVE_OMNI_VISION_INTERVAL_S")
        try:
            self._min_vision_interval_s = max(0.25, float(env_vis)) if env_vis else _DEFAULT_VISION_INTERVAL_S
        except ValueError:
            self._min_vision_interval_s = _DEFAULT_VISION_INTERVAL_S
        self._decoding_active = False
        self._emit_loading_events = not self._injected_client
        self.last_chunk_metrics: dict[str, float] = {}

    def _ensure_output_subdirs(self) -> None:
        (self._output_dir / "tts_wav").mkdir(parents=True, exist_ok=True)
        (self._output_dir / "tts_txt").mkdir(parents=True, exist_ok=True)
        (self._output_dir / "llm_debug").mkdir(parents=True, exist_ok=True)

    def _reset_output_dir(self) -> None:
        if self._output_dir.exists():
            for item in list(self._output_dir.iterdir()):
                try:
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
                except OSError:
                    pass
        self._ensure_output_subdirs()

    def _find_ref_audio(self) -> str | None:
        search_dirs: list[Path] = [
            self.model_dir / "assets" / "ref_audio",
            self.model_dir / "assets",
            self.model_dir,
        ]
        if sys.platform == "win32":
            local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            prog_files = Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files")
            for base in (local_app / "Comni", local_app / "Programs" / "Comni", prog_files / "Comni"):
                search_dirs.append(base / "_internal" / "resources" / "apps" / "assets" / "ref_audio")
                search_dirs.append(base / "resources" / "apps" / "assets" / "ref_audio")
        for base in search_dirs:
            if not base.is_dir():
                continue
            sig = base / "ref_minicpm_signature.wav"
            if sig.is_file():
                return str(sig)
            for wav in sorted(base.glob("*.wav")):
                return str(wav)
        return None

    async def _send_ws(self, payload: dict[str, Any]) -> None:
        async with self._ws_send_lock:
            await self.ws.send_json(payload)

    async def _wait_server_healthy(self, max_wait_s: float = 45.0) -> None:
        if self._injected_client:
            return
        health_url = f"{self.server_base_url}/health"
        deadline = asyncio.get_running_loop().time() + max_wait_s
        while asyncio.get_running_loop().time() < deadline:
            code = await asyncio.to_thread(_get_health_stdlib, health_url, 2.0)
            if code == 200:
                # Give llama-server ~1.5s to finish warmup after HTTP socket binds (Comni workaround)
                if not self._shared.get("initialized"):
                    await asyncio.sleep(1.5)
                return
            await asyncio.sleep(0.8)
        raise RuntimeError("等待 llama-omni-server /health 就绪超时，请检查显存占用或查看日志")

    async def _post_control_json(self, path: str, body: dict[str, Any], *, timeout_s: float = 120.0) -> tuple[int, str]:
        url = f"{self.server_base_url}{path}"
        if self._injected_client:
            resp = await self._client.post(url, json=body, timeout=timeout_s)
            return int(resp.status_code), resp.text
        return await asyncio.to_thread(_post_json_stdlib, url, body, timeout_s)

    async def _emit_loading(self, stage: str, progress: float) -> None:
        if not self._emit_loading_events:
            return
        try:
            await self._send_ws(
                {
                    "type": "session.loading",
                    "stage": stage,
                    "progress": round(max(0.0, min(1.0, float(progress))), 3),
                }
            )
        except Exception:
            pass

    async def _omni_init_or_reset(
        self,
        *,
        system_prompt: str,
        use_tts: bool,
        listen_prob_scale: float | None = None,
        force_listen_count: int | None = None,
    ) -> None:
        self._use_tts = use_tts
        self._chunk_cnt = 0
        self._chunks_since_reset = 0
        self._seen_wavs.clear()
        self._last_vision_bytes = None
        self._reset_output_dir()

        await self._emit_loading("等待本地全双工引擎 /health 就绪...", 0.15)
        await self._wait_server_healthy()

        tts_bin_dir = self.model_dir / "tts"
        prompt_head = (system_prompt or "").strip()
        if not prompt_head:
            prompt_head = "Streaming Duplex Conversation! You are a helpful assistant."
        elif "Streaming Duplex Conversation" not in prompt_head:
            prompt_head = f"Streaming Duplex Conversation! {prompt_head}"
        voice_clone_prompt = f"<|im_start|>system\n{prompt_head}\n<|audio_start|>"
        assistant_prompt = "<|audio_end|><|im_end|>\n"
        ref_wav = self._find_ref_audio()

        env_scale = os.environ.get("SKYDIVE_OMNI_LISTEN_SCALE")
        eff_listen_scale = float(
            listen_prob_scale
            if listen_prob_scale is not None
            else (float(env_scale) if env_scale else _DEFAULT_LISTEN_PROB_SCALE)
        )
        eff_force_listen = int(
            force_listen_count if force_listen_count is not None else _DEFAULT_FORCE_LISTEN_COUNT
        )
        upd_common: dict[str, Any] = {
            "media_type": 2,
            "duplex_mode": True,
            "voice_clone_prompt": voice_clone_prompt,
            "assistant_prompt": assistant_prompt,
            "listen_prob_scale": eff_listen_scale,
            "force_listen_count": eff_force_listen,
        }
        if ref_wav:
            upd_common["voice_audio"] = ref_wav
        self._session_upd_body = dict(upd_common)

        already_inited = bool(self._shared.get("initialized"))
        if not already_inited:
            await self._emit_loading("正在将视觉 / 语音与 TTS 模块加载到显存（首次需 10–30 秒）...", 0.45)
            req_body: dict[str, Any] = {
                "media_type": 2,
                "use_tts": bool(use_tts and tts_bin_dir.is_dir()),
                "duplex_mode": True,
                "model_dir": str(self.model_dir),
                "tts_bin_dir": str(tts_bin_dir),
                "tts_gpu_layers": 100,
                "token2wav_device": os.environ.get("SKYDIVE_TOKEN2WAV_DEVICE", "gpu:0"),
                "output_dir": str(self._output_dir),
                "voice_clone_prompt": voice_clone_prompt,
                "assistant_prompt": assistant_prompt,
            }
            if ref_wav:
                req_body["voice_audio"] = ref_wav

            last_code = 0
            last_text = ""
            for attempt in range(3):
                try:
                    last_code, last_text = await self._post_control_json(
                        "/v1/stream/omni_init", req_body, timeout_s=150.0
                    )
                    if last_code == 200:
                        self._shared["initialized"] = True
                        break
                except Exception as exc:
                    last_code = 599
                    last_text = str(exc)
                if attempt < 2:
                    await self._emit_loading(f"显存初始化重试中（第 {attempt + 2}/3 次）...", 0.55)
                    await asyncio.sleep(2.0)

            if not self._shared.get("initialized"):
                raise RuntimeError(f"llama-omni-server omni_init 失败 (HTTP {last_code}): {last_text[:240]}")

            # Per Comni cpp_backend.py: `omni_init` uses default sampling; push `listen_prob_scale`
            # via `update_session_config` right after init so the model doesn't cut user speech too early.
            if not self._injected_client:
                await self._emit_loading("正在应用全双工轮次参数与参考音色...", 0.85)
                upd_init: dict[str, Any] = {
                    "media_type": 2,
                    "duplex_mode": True,
                    "voice_clone_prompt": voice_clone_prompt,
                    "assistant_prompt": assistant_prompt,
                    "listen_prob_scale": eff_listen_scale,
                    "force_listen_count": eff_force_listen,
                }
                if ref_wav:
                    upd_init["voice_audio"] = ref_wav
                try:
                    await self._post_control_json("/v1/stream/update_session_config", upd_init, timeout_s=90.0)
                except Exception:
                    pass
        else:
            # Lightweight session reset: break + update_session_config (NEVER re-call omni_init on same process!)
            await self._emit_loading("正在重置全双工会话上下文...", 0.7)
            await self._send_break("session_reset")
            await asyncio.sleep(0.05)
            upd_body: dict[str, Any] = {
                "media_type": 2,
                "duplex_mode": True,
                "voice_clone_prompt": voice_clone_prompt,
                "assistant_prompt": assistant_prompt,
                "listen_prob_scale": eff_listen_scale,
                "force_listen_count": eff_force_listen,
            }
            if ref_wav:
                upd_body["voice_audio"] = ref_wav
            code, text = await self._post_control_json("/v1/stream/update_session_config", upd_body, timeout_s=90.0)
            if code != 200:
                raise RuntimeError(f"llama-omni-server 会话重置失败 (HTTP {code}): {text[:240]}")

        await self._emit_loading("全双工模型已就绪", 1.0)
        self._initialized = True

    def _find_tts_wav_dirs(self) -> list[Path]:
        """Find all candidate `tts_wav` dirs (`round_NNN/tts_wav` and direct `tts_wav`)."""
        dirs: list[Path] = []
        if self._output_dir.is_dir():
            rounds = sorted(
                [p for p in self._output_dir.iterdir() if p.is_dir() and p.name.startswith("round_")],
                key=lambda p: p.name,
            )
            for r in rounds:
                tw = r / "tts_wav"
                if tw.is_dir():
                    dirs.append(tw)
            direct = self._output_dir / "tts_wav"
            if direct.is_dir():
                dirs.append(direct)
        return dirs

    def _collect_new_wav_chunks(self) -> list[str]:
        """Collect newly synthesized 24kHz TTS WAV files written by `llama-omni-server`."""
        b64_list: list[str] = []
        for tts_dir in self._find_tts_wav_dirs():
            wavs = sorted(
                tts_dir.glob("*.wav"),
                key=lambda p: (
                    int(m.group(1)) if (m := _WAV_IDX_RE.search(p.name)) else 999999,
                    p.name,
                ),
            )
            for wav in wavs:
                key = str(wav.relative_to(self._output_dir))
                if key in self._seen_wavs:
                    continue
                try:
                    if wav.stat().st_size < 100:
                        continue
                except OSError:
                    continue
                b64 = read_wav_as_pcm16_24k_b64(wav)
                if b64:
                    self._seen_wavs.add(key)
                    b64_list.append(b64)
        return b64_list

    async def _step_chunk(
        self,
        pcm16_1s: bytes,
        frame_jpeg: bytes | None,
        *,
        on_event: Any | None = None,
    ) -> list[dict[str, Any]]:
        t_start = time.perf_counter()
        cnt = self._chunk_cnt
        self._chunk_cnt += 1
        self._chunks_since_reset += 1

        wav_path = write_pcm16_wav(self._temp_dir / f"duplex_{cnt}.wav", pcm16_1s, _AUDIO_IN_SR)
        img_path_str = ""
        img_path: Path | None = None
        now_t = asyncio.get_running_loop().time()
        if (
            frame_jpeg
            and frame_jpeg != self._last_vision_bytes
            and (now_t - self._last_vision_sent_at >= self._min_vision_interval_s)
        ):
            try:
                img_path = self._temp_dir / f"duplex_{cnt}.jpg"
                with Image.open(io.BytesIO(frame_jpeg)) as im:
                    rgb = im.convert("RGB")
                    # Match MiniCPM-o native 448px vision encoder input so max_slice_nums=0 encodes in 1 chunk (~160ms)
                    rgb.thumbnail((448, 448), Image.Resampling.BILINEAR)
                    rgb.save(img_path, format="JPEG", quality=75)
                img_path_str = str(img_path)
                self._last_vision_sent_at = now_t
                self._last_vision_bytes = frame_jpeg
            except Exception:
                img_path = None
                img_path_str = ""

        emitted_events: list[dict[str, Any]] = []

        async def _emit(ev: dict[str, Any]) -> None:
            emitted_events.append(ev)
            if on_event is not None:
                await on_event(ev)

        try:
            t_prefill_0 = time.perf_counter()
            prefill_body: dict[str, Any] = {
                "audio_path_prefix": str(wav_path),
                "img_path_prefix": img_path_str,
                "cnt": cnt,
                "max_slice_nums": 0,
            }
            p_resp = await self._client.post(f"{self.server_base_url}/v1/stream/prefill", json=prefill_body, timeout=45.0)
            if p_resp.status_code != 200:
                raise RuntimeError(f"prefill 失败 (HTTP {p_resp.status_code}): {p_resp.text[:200]}")
            prefill_ms = (time.perf_counter() - t_prefill_0) * 1000.0

            t_dec_0 = time.perf_counter()
            ttft_ms: float | None = None
            is_listen = True
            end_of_turn = False
            raw_text_parts: list[str] = []
            emitted_tool_count = 0
            streamed_text_len = 0

            self._decoding_active = True
            try:
                async with self._client.stream(
                    "POST",
                    f"{self.server_base_url}/v1/stream/decode",
                    json={"stream": True, "length_penalty": 1.1},
                    timeout=120.0,
                ) as d_resp:
                    if d_resp.status_code != 200:
                        err_body = (await d_resp.aread()).decode("utf-8", errors="replace")[:200]
                        raise RuntimeError(f"decode 失败 (HTTP {d_resp.status_code}): {err_body}")
                    async for raw_line in d_resp.aiter_lines():
                        is_done, ev = parse_omni_sse_event(raw_line)
                        if is_done:
                            break
                        if ev is None:
                            continue
                        if "is_listen" in ev:
                            is_listen = bool(ev["is_listen"])
                        if "end_of_turn" in ev:
                            end_of_turn = bool(ev["end_of_turn"])
                        # Support native structured FC events from MiniCPM-o 5.5 local servers
                        structured_calls: list[Any] = []
                        if isinstance(ev.get("tool_call"), dict):
                            structured_calls.append(ev["tool_call"])
                        if isinstance(ev.get("tool_calls"), list):
                            structured_calls.extend(ev["tool_calls"])
                        for sc in structured_calls:
                            if not isinstance(sc, dict):
                                continue
                            fn = sc.get("function") if isinstance(sc.get("function"), dict) else sc
                            cname = str(fn.get("name") or "").strip()
                            if not cname:
                                continue
                            raw_args = fn.get("arguments")
                            if isinstance(raw_args, str):
                                try:
                                    parsed_args = json.loads(raw_args)
                                except json.JSONDecodeError:
                                    parsed_args = {}
                            elif isinstance(raw_args, dict):
                                parsed_args = raw_args
                            else:
                                parsed_args = {}
                            call_payload: dict[str, Any] = {
                                "type": "tool_call",
                                "name": cname,
                                "arguments": parsed_args if isinstance(parsed_args, dict) else {},
                            }
                            if cid := sc.get("id") or sc.get("call_id"):
                                call_payload["call_id"] = str(cid)
                            await _emit(call_payload)
                        piece = ""
                        if isinstance(ev.get("text"), str) and ev["text"]:
                            piece = ev["text"]
                        elif isinstance(ev.get("content"), str) and ev["content"]:
                            piece = ev["content"]
                        if piece:
                            if ttft_ms is None:
                                ttft_ms = (time.perf_counter() - t_dec_0) * 1000.0
                            raw_text_parts.append(piece)
                            accum = "".join(raw_text_parts)
                            # Dispatch completed `<tool>...</tool>` calls immediately without waiting for stream end!
                            tcs = extract_tool_calls(accum)
                            while emitted_tool_count < len(tcs):
                                await _emit({"type": "tool_call", **tcs[emitted_tool_count]})
                                emitted_tool_count += 1
                            # Stream live incremental text deltas on real slow responses (>80ms before EOT),
                            # while keeping fast single-tick replies coalesced cleanly into `response.done`.
                            if (
                                not end_of_turn
                                and "<tool" not in accum[streamed_text_len:].lower()
                                and ((time.perf_counter() - t_dec_0) * 1000.0) >= _STREAM_DELTA_FLUSH_MS
                            ):
                                clean_so_far = _TOOL_TAG_RE.sub("", accum).strip()
                                if len(clean_so_far) > streamed_text_len:
                                    delta_txt = clean_so_far[streamed_text_len:]
                                    streamed_text_len = len(clean_so_far)
                                    await _emit(
                                        {
                                            "type": "response.output.delta",
                                            "kind": "listen" if is_listen else "speak",
                                            "text": delta_txt,
                                            "audio": None,
                                            "end_of_turn": False,
                                        }
                                    )
            finally:
                self._decoding_active = False

            decode_ms = (time.perf_counter() - t_dec_0) * 1000.0
            new_audio_b64s = self._collect_new_wav_chunks() if self._use_tts else []

            raw_text = "".join(raw_text_parts)
            tcs_final = extract_tool_calls(raw_text)
            while emitted_tool_count < len(tcs_final):
                await _emit({"type": "tool_call", **tcs_final[emitted_tool_count]})
                emitted_tool_count += 1

            clean_text = _TOOL_TAG_RE.sub("", raw_text).strip()
            if clean_text:
                now_ts = time.monotonic()
                self._turn_tts_accum = (self._turn_tts_accum + clean_text)[-240:]
                norm_accum = _norm_for_echo(self._turn_tts_accum)
                if len(norm_accum) >= 3:
                    self._recent_tts_texts.append((norm_accum, now_ts))
                norm_piece = _norm_for_echo(clean_text)
                if len(norm_piece) >= 3 and norm_piece != norm_accum:
                    self._recent_tts_texts.append((norm_piece, now_ts))
                self._recent_tts_texts = [
                    (txt, ts) for txt, ts in self._recent_tts_texts[-16:] if (now_ts - ts) <= _TTS_ECHO_WINDOW_S
                ]
            if end_of_turn:
                self._turn_tts_accum = ""
            remaining_text = clean_text[streamed_text_len:] if streamed_text_len < len(clean_text) else ""
            ev_type = "response.done" if end_of_turn else "response.output.delta"
            kind = "listen" if is_listen else "speak"
            total_ms = (time.perf_counter() - t_start) * 1000.0
            self.last_chunk_metrics = {
                "prefill_ms": round(prefill_ms, 1),
                "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else round(decode_ms, 1),
                "decode_ms": round(decode_ms, 1),
                "total_ms": round(total_ms, 1),
            }

            if new_audio_b64s:
                for idx, aud_b64 in enumerate(new_audio_b64s):
                    is_last = idx == len(new_audio_b64s) - 1
                    payload: dict[str, Any] = {
                        "type": ev_type if is_last else "response.output.delta",
                        "kind": kind,
                        "text": remaining_text if idx == 0 else "",
                        "audio": aud_b64,
                        "end_of_turn": end_of_turn if is_last else False,
                    }
                    if is_last:
                        payload["metrics"] = dict(self.last_chunk_metrics)
                    await _emit(payload)
            else:
                await _emit(
                    {
                        "type": ev_type,
                        "kind": kind,
                        "text": remaining_text,
                        "audio": None,
                        "end_of_turn": end_of_turn,
                        "metrics": dict(self.last_chunk_metrics),
                    }
                )
            return emitted_events
        finally:
            self._decoding_active = False
            wav_path.unlink(missing_ok=True)
            if img_path is not None:
                img_path.unlink(missing_ok=True)

    async def _maybe_rollover_context(self, last_events: list[dict[str, Any]]) -> None:
        """Prevent llama-omni-server from going silently mute when its KV cache fills up on long sessions.

        Performs a lightweight `break + update_session_config` reset between turns once chunk count
        passes `_DEFAULT_CONTEXT_ROLLOVER_CHUNKS` while the model is idle in `listen` state.
        """
        if self._injected_client or not self._session_upd_body:
            return
        if self._chunks_since_reset < _DEFAULT_CONTEXT_ROLLOVER_CHUNKS:
            return
        if self._vad is not None and getattr(self._vad, "in_speech", False):
            return
        last_kind = last_events[-1].get("kind") if last_events else "listen"
        if last_kind != "listen":
            return
        print(
            f"[LocalOmni] Auto-rolling KV cache after {self._chunks_since_reset} chunks to keep full-duplex responsive",
            flush=True,
        )
        await self._send_break("context_rollover")
        await asyncio.sleep(0.05)
        code, _ = await self._post_control_json(
            "/v1/stream/update_session_config",
            self._session_upd_body,
            timeout_s=30.0,
        )
        if code == 200:
            self._chunks_since_reset = 0
            self._last_vision_bytes = None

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
        chunk_ready = asyncio.Event()
        stop_event = asyncio.Event()

        async def _inference_worker() -> None:
            nonlocal latest_frame_jpeg
            try:
                while not stop_event.is_set():
                    await chunk_ready.wait()
                    chunk_ready.clear()
                    while self._initialized and len(pcm_buf) >= _CHUNK_BYTES_1S and not stop_event.is_set():
                        # Drop stale audio if backlog exceeds 2s so full-duplex stays real-time
                        if len(pcm_buf) > _CHUNK_BYTES_1S * 2:
                            excess = len(pcm_buf) - _CHUNK_BYTES_1S
                            del pcm_buf[:excess]
                        chunk = bytes(pcm_buf[:_CHUNK_BYTES_1S])
                        del pcm_buf[:_CHUNK_BYTES_1S]
                        frame_in = latest_frame_jpeg
                        latest_frame_jpeg = None
                        evts = await self._step_chunk(chunk, frame_in, on_event=self._send_ws)
                        await self._maybe_rollover_context(evts)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not stop_event.is_set():
                    try:
                        await self._send_ws({"type": "error", "message": str(exc)[:240]})
                    except Exception:
                        pass
                    stop_event.set()

        async def _wav_poller() -> None:
            """Stream newly synthesized 24kHz TTS WAV chunks to Electron as soon as C++ writes them."""
            try:
                while not stop_event.is_set():
                    poll_s = _WAV_POLL_ACTIVE_S if self._decoding_active else _WAV_POLL_IDLE_S
                    await asyncio.sleep(poll_s)
                    if not (self._initialized and self._use_tts):
                        continue
                    new_auds = self._collect_new_wav_chunks()
                    for aud_b64 in new_auds:
                        await self._send_ws(
                            {
                                "type": "response.output.delta",
                                "kind": "speak",
                                "text": "",
                                "audio": aud_b64,
                                "end_of_turn": False,
                            }
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                return

        async def _handle_side_asr_utterance(pcm_utt: bytes) -> None:
            if self._asr is None or stop_event.is_set():
                return
            try:
                asr_ev = await self._asr.transcribe(pcm_utt, _AUDIO_IN_SR)
                text = (getattr(asr_ev, "text", "") or "").strip()
                if not text:
                    return
                stripped = _norm_for_echo(text)
                if not stripped or _NOISE_ONLY_RE.fullmatch(stripped):
                    return
                if is_assistant_tts_echo(text, self._recent_tts_texts):
                    print(f"[LocalOmni:ASR] Ignored assistant TTS echo: {text!r}", flush=True)
                    return
                print(f"[LocalOmni:ASR] Heard: {text!r}", flush=True)
                await self._send_ws({"type": "user_transcript", "text": text})
                tc = classify_voice_cua_intent(text)
                if tc is not None:
                    now_s = time.monotonic()
                    prev_text, prev_ts = self._last_dispatched_intent
                    if text == prev_text and (now_s - prev_ts) < 2.5:
                        return
                    self._last_dispatched_intent = (text, now_s)
                    print(f"[LocalOmni:CUA] Voice intent -> {tc['name']}({tc['arguments']})", flush=True)
                    await self._send_ws({"type": "tool_call", **tc})
            except Exception as exc:
                print(f"[LocalOmni:ASR] side-channel warning: {exc}", flush=True)

        asr_tasks: set[asyncio.Task[Any]] = set()
        worker_task = asyncio.create_task(_inference_worker())
        wav_task = asyncio.create_task(_wav_poller())
        try:
            while not stop_event.is_set():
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
                    l_scale = payload.get("listen_prob_scale")
                    f_listen = payload.get("force_listen_count")
                    try:
                        await self._omni_init_or_reset(
                            system_prompt=sys_prompt,
                            use_tts=use_tts,
                            listen_prob_scale=float(l_scale) if l_scale is not None else None,
                            force_listen_count=int(f_listen) if f_listen is not None else None,
                        )
                        await self._send_ws(
                            {
                                "type": "session.created",
                                "mode": "full_duplex",
                                "modelId": self.model_id,
                                "sampleRateOut": _AUDIO_OUT_SR,
                            }
                        )
                        if len(pcm_buf) >= _CHUNK_BYTES_1S:
                            chunk_ready.set()
                    except Exception as exc:
                        await self._send_ws({"type": "error", "message": str(exc)[:240]})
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
                    if self._vad is not None:
                        self._vad.reset()
                    await self._send_break("barge_in")
                    continue

                if mtype == "input_audio_buffer.append":
                    aud_b64 = msg.get("audio")
                    if isinstance(aud_b64, str) and aud_b64:
                        try:
                            raw_pcm = base64.b64decode(aud_b64)
                            pcm_buf.extend(raw_pcm)
                            if len(pcm_buf) > _MAX_BUFFERED_BYTES:
                                del pcm_buf[: len(pcm_buf) - _MAX_BUFFERED_BYTES]
                            # Parallel zero-GPU side-channel VAD + SenseVoice CUA intent router
                            if self._initialized and self._vad is not None and raw_pcm:
                                for vev in self._vad.feed(raw_pcm):
                                    if vev.kind == "speech_end" and vev.pcm:
                                        t = asyncio.create_task(_handle_side_asr_utterance(vev.pcm))
                                        asr_tasks.add(t)
                                        t.add_done_callback(asr_tasks.discard)
                        except Exception:
                            continue
                    if self._initialized and len(pcm_buf) >= _CHUNK_BYTES_1S:
                        chunk_ready.set()
        except WebSocketDisconnect:
            await self._send_break("ws_disconnect")
        finally:
            stop_event.set()
            chunk_ready.set()
            worker_task.cancel()
            wav_task.cancel()
            for t in list(asr_tasks):
                t.cancel()
            await asyncio.gather(worker_task, wav_task, *asr_tasks, return_exceptions=True)
            if self._owns_client:
                await self._client.aclose()
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            if self._owns_output_dir:
                shutil.rmtree(self._output_dir, ignore_errors=True)
