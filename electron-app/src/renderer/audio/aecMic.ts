/**
 * Chromium 原生 AEC 回声消除麦克风采集与低延迟 PCM16 语音播放器
 * 强制开启 echoCancellation / noiseSuppression / autoGainControl，避免外放语音误触发自我打断。
 */

export interface MicCaptureCallbacks {
  onPcmChunk: (pcm16: Int16Array, sampleRate: number) => void;
  onLevel?: (rms: number) => void;
  onSpeechStart?: () => void;
  onError?: (err: string) => void;
}

export function downsampleFloat32ToInt16(
  input: Float32Array,
  srcRate: number,
  dstRate: number
): Int16Array {
  if (srcRate === dstRate) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i++) {
      const s = Math.max(-1, Math.min(1, input[i]));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    return out;
  }
  const ratio = srcRate / dstRate;
  const outLen = Math.max(1, Math.round(input.length / ratio));
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const idx = Math.min(input.length - 1, Math.floor(i * ratio));
    const s = Math.max(-1, Math.min(1, input[idx]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out;
}

export function int16ToBase64(pcm: Int16Array): string {
  const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

export function base64ToInt16(b64: string): Int16Array {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return new Int16Array(bytes.buffer);
}

export class AecMicrophoneCapture {
  private stream: MediaStream | null = null;
  private ctx: AudioContext | null = null;
  private processor: ScriptProcessorNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private targetRate = 24000;
  private active = false;
  private speaking = false;
  private lastSpeechMs = 0;
  private lastLevelEmitMs = 0;
  private speechThreshold = 0.025;

  setSpeechThreshold(threshold: number): void {
    this.speechThreshold = threshold;
  }

  get isRunning(): boolean {
    return this.active;
  }

  async start(targetSampleRate: number, callbacks: MicCaptureCallbacks): Promise<void> {
    if (this.active) return;
    this.targetRate = targetSampleRate;
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
          sampleRate: targetSampleRate,
        },
        video: false,
      });

      this.ctx = new AudioContext({ sampleRate: targetSampleRate });
      if (this.ctx.state === "suspended") {
        await this.ctx.resume();
      }
      this.source = this.ctx.createMediaStreamSource(this.stream);
      // 2048 samples @ 16kHz/24kHz; route through a zero-gain node so Chromium keeps clocking
      // ScriptProcessorNode without leaking raw mic audio back into speakers.
      this.processor = this.ctx.createScriptProcessor(2048, 1, 1);
      const silentSink = this.ctx.createGain();
      silentSink.gain.value = 0;

      this.processor.onaudioprocess = (ev) => {
        if (!this.active || !this.ctx) return;
        const input = ev.inputBuffer.getChannelData(0);
        let sumSq = 0;
        for (let i = 0; i < input.length; i++) {
          sumSq += input[i] * input[i];
        }
        const rms = Math.sqrt(sumSq / Math.max(1, input.length));
        const now = Date.now();
        if (now - this.lastLevelEmitMs >= 120) {
          this.lastLevelEmitMs = now;
          callbacks.onLevel?.(Math.min(1, rms * 4.5));
        }

        if (rms > this.speechThreshold) {
          if (!this.speaking) {
            this.speaking = true;
            callbacks.onSpeechStart?.();
          }
          this.lastSpeechMs = now;
        } else if (this.speaking && now - this.lastSpeechMs > 500) {
          this.speaking = false;
        }

        const pcm16 = downsampleFloat32ToInt16(input, this.ctx.sampleRate, this.targetRate);
        callbacks.onPcmChunk(pcm16, this.targetRate);
      };

      this.source.connect(this.processor);
      this.processor.connect(silentSink);
      silentSink.connect(this.ctx.destination);
      this.active = true;
    } catch (err) {
      this.stop();
      callbacks.onError?.(err instanceof Error ? err.message : String(err));
    }
  }

  stop(): void {
    this.active = false;
    this.speaking = false;
    try {
      this.processor?.disconnect();
      this.source?.disconnect();
      void this.ctx?.close();
    } catch {
      // ignore
    }
    this.processor = null;
    this.source = null;
    this.ctx = null;
    if (this.stream) {
      for (const t of this.stream.getTracks()) {
        t.stop();
      }
      this.stream = null;
    }
  }
}

/** 可随时打断清空的流式 PCM16 语音输出播放器 */
export class PcmAudioPlayer {
  private ctx: AudioContext | null = null;
  private nextStart = 0;
  private scheduled: AudioBufferSourceNode[] = [];

  get isPlaying(): boolean {
    return this.scheduled.length > 0;
  }

  private ensureContext(sampleRate: number): AudioContext {
    if (!this.ctx || this.ctx.state === "closed") {
      this.ctx = new AudioContext({ sampleRate });
      this.nextStart = 0;
    }
    if (this.ctx.state === "suspended") {
      void this.ctx.resume();
    }
    return this.ctx;
  }

  enqueuePcm16(pcm16: Int16Array, sampleRate = 24000): void {
    if (pcm16.length === 0) return;
    const ctx = this.ensureContext(sampleRate);
    const buf = ctx.createBuffer(1, pcm16.length, sampleRate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < pcm16.length; i++) {
      ch[i] = pcm16[i] / 32768;
    }
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);

    const now = ctx.currentTime;
    // Use 40ms jitter buffer when starting a new playback burst to prevent micro-stutters
    const startAt = this.nextStart > now + 0.005 ? this.nextStart : now + 0.04;
    src.start(startAt);
    this.nextStart = startAt + buf.duration;
    this.scheduled.push(src);
    src.onended = () => {
      this.scheduled = this.scheduled.filter((n) => n !== src);
    };
  }

  /** 用户打断（barge-in）或急停时立即掐断未播完的外放语音 */
  flush(): void {
    for (const node of this.scheduled) {
      try {
        node.stop();
      } catch {
        // ignore
      }
    }
    this.scheduled = [];
    this.nextStart = 0;
  }

  close(): void {
    this.flush();
    try {
      void this.ctx?.close();
    } catch {
      // ignore
    }
    this.ctx = null;
  }
}
