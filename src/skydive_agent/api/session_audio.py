"""会话音频流、VAD 驱动、增量抢跑 ASR 与语音噪声过滤模块。

职责：
  - 提供 PCM16 单声道快速线性重采样（24 kHz -> 16 kHz）与语气填充词/未完前缀过滤；
  - 统一管理会话内 VAD 语音段状态、中句增量抢跑识别（Partial Speculative Action）、
    终句 ASR 任务调度、按住说话（PTT）音频缓冲与打断/取消代数保护。
"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Callable

import numpy as np

from ..actions.parser import match_instant_partial_prep

# 语音识别常见填充词/背景噪声短词表
VOICE_FILLERS: set[str] = {
    "嗯", "啊", "呃", "哦", "唉", "喂",
    "うん", "ん", "あ", "あー", "ああ", "えー", "ええ", "えっと", "えーと", "うーん", "あの", "はい",
    "음", "어", "아", "응", "흠", "그", "네", "예",
    "uh", "um", "hm", "hmm", "ah", "oh", "okay", "ok", "yeah", "yep", "yes", "no", "can", "too", "p", "a", "i",
}

# 中句增量识别时应忽略的纯寒暄/未完引导前缀，避免空耗模型推理
INCOMPLETE_PARTIAL_PREFIXES: set[str] = {
    "你好", "你好帮", "你好帮我", "你好帮我把", "你好请", "你好请帮我",
    "帮我", "帮我把", "帮我看", "帮我看看", "请帮我", "请帮我把", "请问", "我说的是", "我说", "我想", "那个", "就是",
}

# A single kana is a common ASR misreading of noise, so kana needs two in a row.
CJK_OR_LATIN_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff\uac00-\ud7a3]|[\u3041-\u30ff]{2}")

# 按住说话（PTT）最大音频缓冲上限：24 kHz * 2 字节 * 120 秒
MAX_PTT_AUDIO_BYTES = 24000 * 2 * 120


def is_voice_filler(text: str) -> bool:
    """判断识别文本是否为空白、短语气填充词或背景音乐误识的非中日英字符幻觉。"""
    cleaned = text.strip().strip("。，！？,.!?…~～、 ")
    if not cleaned:
        return True
    if cleaned.lower() in VOICE_FILLERS:
        return True
    # 过滤短串非中日英拉丁字符（常见于背景音乐触发的 ASR 幻觉）
    if len(cleaned) <= 18 and not CJK_OR_LATIN_RE.search(cleaned):
        return True
    return False


def is_incomplete_partial_prefix(text: str) -> bool:
    """判断中句增量文本是否仅为未说完的客套或引导前缀。"""
    compact = re.sub(r"[\s。，！？,.!?…~～、]+", "", text or "")
    return compact in INCOMPLETE_PARTIAL_PREFIXES


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """快速单声道 PCM16 线性重采样（例如 24 kHz 麦克风流 -> 16 kHz Silero VAD）。"""
    if src_rate == dst_rate or len(pcm) < 4:
        return pcm
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    n_src = samples.shape[0]
    n_dst = max(1, int(round(n_src * dst_rate / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, num=n_src, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    out = np.interp(x_new, x_old, samples)
    return np.clip(np.round(out), -32768, 32767).astype(np.int16).tobytes()


class SessionAudioProcessor:
    """封装单个会话的音频流接入、VAD 状态机、增量抢跑与终句 ASR 调度。"""

    def __init__(
        self,
        session: Any,
        *,
        resampler: Callable[[bytes, int, int], bytes] | None = None,
        filler_checker: Callable[[str], bool] | None = None,
        partial_prefix_checker: Callable[[str], bool] | None = None,
    ) -> None:
        self._session = session
        self._resampler = resampler or resample_pcm16
        self._filler_checker = filler_checker or is_voice_filler
        self._partial_prefix_checker = partial_prefix_checker or is_incomplete_partial_prefix

        self.ptt_audio = bytearray()
        self.audio_logged_nonzero: bool = False
        self.asr_tasks: set[asyncio.Task[Any]] = set()
        self.asr_in_flight: int = 0
        self.utterance_gen: int = 0
        self.speech_cancel_gen: int = 0
        self.early_dispatch_tasks: set[asyncio.Task[Any]] = set()
        self.partial_asr_task: asyncio.Task[Any] | None = None
        self.last_partial_text: str = ""
        self.early_acted_count: int = 0
        self.early_attempt_count: int = 0
        self.last_early_partial_len: int = 0
        self.pending_asr_elapsed_ms: float | None = None

    def consume_asr_elapsed_ms(self) -> float | None:
        """读取并清空最近一次语音转写耗时（供 `clock.report` 上报）。"""
        val = self.pending_asr_elapsed_ms
        self.pending_asr_elapsed_ms = None
        return round(float(val), 1) if isinstance(val, (int, float)) and val >= 0 else None

    def cancel_partial_asr(self) -> None:
        """取消当前正在进行的中句增量识别任务。"""
        task = self.partial_asr_task
        if task is not None and not task.done():
            task.cancel()
        self.partial_asr_task = None

    def discard_pending_speech(self) -> None:
        """作废所有在途与待处理的语音任务并重置 VAD 与 PTT 缓冲。"""
        self.speech_cancel_gen += 1
        self.utterance_gen += 1
        self.cancel_partial_asr()
        self.ptt_audio.clear()
        self._session.runtime.vad.reset()
        for task in self.asr_tasks | self.early_dispatch_tasks:
            task.cancel()

    def spawn_partial_asr_job(self, pcm16k: bytes, gen: int) -> None:
        """启动非阻塞的中句增量 ASR，并在满足条件时触发提前准备动作。"""
        if self.partial_asr_task is not None and not self.partial_asr_task.done():
            return

        cancel_gen = self.speech_cancel_gen

        async def _run_partial() -> None:
            try:
                asr_ev = await self._session.runtime.asr.transcribe(pcm16k, 16000)
                if gen != self.utterance_gen or not self._session.runtime.vad.in_speech:
                    return
                partial = asr_ev.text.strip()
                if not partial or self._filler_checker(partial) or partial == self.last_partial_text:
                    return
                self.last_partial_text = partial
                print(f"[ASR PARTIAL] {asr_ev.elapsed_ms:.0f}ms -> {partial!r}", flush=True)
                await self._session.emit("live.transcript", role="user", text=partial, final=False)

                cleaned_len = len(partial.strip("。，！？,.!?…~～、 "))
                cfg_a = self._session.runtime.cfg.agent
                has_instant = match_instant_partial_prep(partial, target=self._session._resolved_target()) is not None
                min_first = max(
                    cfg_a.early_action_min_chars,
                    5 if self.early_attempt_count == 0 else cfg_a.early_action_min_chars,
                )
                should_early = cfg_a.early_action_on_partial and (
                    has_instant
                    or (
                        not self._partial_prefix_checker(partial)
                        and cleaned_len >= min_first
                        and self.early_acted_count < cfg_a.early_action_max_per_utterance
                        and (self.early_attempt_count == 0 or (cleaned_len - self.last_early_partial_len) >= 4)
                    )
                )
                if not should_early:
                    return

                self.early_attempt_count += 1
                self.last_early_partial_len = cleaned_len
                if self._session.runtime._state == "running":
                    self._session.runtime.push_live_stream_update(
                        speech=partial,
                        frame=self._session.latest_app_frame,
                    )
                    return

                async def _dispatch_early(p_text: str) -> None:
                    try:
                        if cancel_gen != self.speech_cancel_gen:
                            return
                        res = await self._session.runtime.submit_partial_speech(p_text, wait=False)
                        if res.get("status") in ("early_acted", "early_started"):
                            self.early_acted_count += 1
                            print(
                                f"[EARLY ACTION] Speculative step #{self.early_acted_count} "
                                f"({res.get('status')}) on partial: {p_text!r}",
                                flush=True,
                            )
                    except Exception as exc_e:
                        print(f"[EARLY ACTION WARN] {exc_e}", flush=True)

                # 异步触发提前动作，避免阻塞后续中句增量转写片段
                task = asyncio.create_task(_dispatch_early(partial))
                self.early_dispatch_tasks.add(task)
                task.add_done_callback(self.early_dispatch_tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[ASR PARTIAL WARN] {exc}", flush=True)

        self.partial_asr_task = asyncio.create_task(_run_partial())

    def spawn_asr_job(self, pcm16k: bytes) -> None:
        """启动终句语音转写任务，转写有效文本后交由会话开启新任务。"""
        self.asr_in_flight += 1
        cancel_gen = self.speech_cancel_gen

        async def _run() -> None:
            try:
                asr_ev = await self._session.runtime.asr.transcribe(pcm16k, 16000)
                if cancel_gen != self.speech_cancel_gen:
                    return
                transcript = asr_ev.text.strip()
                print(f"[ASR] {asr_ev.elapsed_ms:.0f}ms -> {transcript!r}", flush=True)
                if transcript and not self._filler_checker(transcript):
                    self.pending_asr_elapsed_ms = float(asr_ev.elapsed_ms)
                    await self._session.emit("live.transcript", role="user", text=transcript, final=True)
                    if cancel_gen == self.speech_cancel_gen:
                        await self._session._start_task(transcript, source="voice")
                else:
                    if transcript:
                        print(f"[ASR] Ignored filler noise: {transcript!r}", flush=True)
                    self._session.runtime.set_soft_pause(False)
                    await self._session.set_label("Listening" if self._session.live_on else "Idle")
            except Exception as exc:
                if cancel_gen != self.speech_cancel_gen:
                    return
                self._session.runtime.set_soft_pause(False)
                print(f"[ASR ERROR] {exc}", flush=True)
                await self._session.emit(
                    "error",
                    code="audio",
                    message=f"Voice transcription unavailable: {str(exc)[:100]}",
                )
                await self._session.set_label("Listening" if self._session.live_on else "Idle")

        def _done(task: asyncio.Task[Any]) -> None:
            self.asr_tasks.discard(task)
            self.asr_in_flight -= 1

        task = asyncio.create_task(_run())
        self.asr_tasks.add(task)
        task.add_done_callback(_done)

    async def handle_pcm24k_chunk(self, payload: bytes) -> None:
        """处理客户端推送的 24 kHz 单声道 PCM16 麦克风音频块。"""
        if len(payload) % 2:
            return
        if self._session.live_on:
            if self._session._realtime_active():
                await self._session._ensure_realtime_bridge().push_audio_24k(payload)
                return
            pcm16k = self._resampler(payload, 24000, self._session.runtime.cfg.vad.sample_rate)
            if not self.audio_logged_nonzero:
                from ..audio.vad import rms_dbfs

                db = rms_dbfs(pcm16k)
                if db > -90.0:
                    self.audio_logged_nonzero = True
                    print(f"[AUDIO] Live mic stream active (rms={db:.1f} dBFS)", flush=True)
            for ev in self._session.runtime.vad.feed(pcm16k):
                if ev.kind == "speech_start":
                    self.utterance_gen += 1
                    self.last_partial_text = ""
                    self.early_acted_count = 0
                    self.early_attempt_count = 0
                    self.last_early_partial_len = 0
                    self._session._utterance_emitted_ink = False
                    self.cancel_partial_asr()
                    print(f"[VAD] speech_start prob={ev.speech_prob}", flush=True)
                    # 用户开口瞬间立即软暂停当前 GUI 点击与主动巡屏，避免误操作
                    if self._session.runtime._state in ("running", "watching"):
                        self._session.runtime.set_soft_pause(True)
                    await self._session.emit("live.activity", who="user", active=True)
                    await self._session.set_label("Listening")
                elif ev.kind == "speech_partial":
                    self._session._spawn_partial_asr_job(ev.pcm, self.utterance_gen)
                elif ev.kind == "speech_end":
                    self.utterance_gen += 1
                    self.cancel_partial_asr()
                    print(f"[VAD] speech_end duration={ev.duration_ms:.0f}ms bytes={len(ev.pcm)}", flush=True)
                    await self._session.emit("live.activity", who="user", active=False)
                    self._session._spawn_asr_job(ev.pcm)
        else:
            if len(self.ptt_audio) + len(payload) <= MAX_PTT_AUDIO_BYTES:
                self.ptt_audio.extend(payload)

    async def flush_ptt_audio(self) -> None:
        """结束按住说话（PTT）录音，重采样并提交终句 ASR 转写。"""
        if not self.ptt_audio:
            return
        pcm24k = bytes(self.ptt_audio)
        self.ptt_audio.clear()
        await self._session.set_label("Working", detail="Action")
        pcm16k = self._resampler(pcm24k, 24000, self._session.runtime.cfg.vad.sample_rate)
        self._session._spawn_asr_job(pcm16k)

    async def prewarm_asr(self) -> None:
        """后台预热 ASR 引擎，降低首句语音识别冷启动延迟。"""
        try:
            await self._session.runtime.asr.prewarm()  # type: ignore[attr-defined]
        except Exception as exc:
            print(f"[ASR] Background prewarm warning: {exc}", flush=True)


__all__ = [
    "CJK_OR_LATIN_RE",
    "INCOMPLETE_PARTIAL_PREFIXES",
    "MAX_PTT_AUDIO_BYTES",
    "SessionAudioProcessor",
    "VOICE_FILLERS",
    "is_incomplete_partial_prefix",
    "is_voice_filler",
    "resample_pcm16",
]
