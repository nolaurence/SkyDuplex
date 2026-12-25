/**
 * Chromium 原生 AEC 回声消除麦克风采集与低延迟 PCM16 / Float32 语音播放器
 * 强制开启 echoCancellation / noiseSuppression / autoGainControl，避免外放语音误触发自我打断。
 */

export interface MicCaptureCallbacks {
  onPcmChunk: (pcm16: Int16Array, sampleRate: number) => void;
  onFloat32Chunk?: (pcmF32: Float32Array, sampleRate: number) => void;
  onLevel?: (rms: number) => void;
  onSpeechStart?: () => void;
  onError?: (err: string) => void;
}

export function resampleFloat32(
  input: Float32Array,
  srcRate: number,
  dstRate: number
): Float32Array {
  if (srcRate === dstRate) {
    return new Float32Array(input);
  }
  const ratio = srcRate / dstRate;
  const outLen = Math.max(1, Math.round(input.length / ratio));
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const idx = Math.min(input.length - 1, Math.floor(pos));
    const next = Math.min(input.length - 1, idx + 1);
    const frac = pos - idx;
    out[i] = input[idx] + (input[next] - input[idx]) * frac;
  }
  return out;
}

export function downsampleFloat32ToInt16(
  input: Float32Array,
  srcRate: number,
  dstRate: number
): Int16Array {
  const f32 = resampleFloat32(input, srcRate, dstRate);
  const out = new Int16Array(f32.length);
  for (let i = 0; i < f32.length; i++) {
    const s = Math.max(-1, Math.min(1, f32[i]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out;
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

export function int16ToBase64(pcm: Int16Array): string {
  const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
  return bytesToBase64(bytes);
}

export function base64ToInt16(b64: string): Int16Array {
  const raw = b64.includes(",") ? b64.slice(b64.indexOf(",") + 1) : b64;
  const binary = atob(raw);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return new Int16Array(bytes.buffer);
}

/** 编码为无文件头小端 Float32 PCM Base64（MiniCPM-o 5.5 实时协议要求） */
export function encodeFloat32Base64(samples: Float32Array): string {
  const buf = new ArrayBuffer(samples.length * 4);
  const view = new DataView(buf);
  for (let i = 0; i < samples.length; i++) {
    view.setFloat32(i * 4, Math.max(-1, Math.min(1, samples[i])), true);
  }
  return bytesToBase64(new Uint8Array(buf));
}

/** 解码小端 Float32 PCM Base64（MiniCPM-o 5.5 24kHz 下行音频） */
export function decodeFloat32Base64(b64: string): Float32Array {
  const raw = b64.includes(",") ? b64.slice(b64.indexOf(",") + 1) : b64;
  const binary = atob(raw);
  const usable = binary.length - (binary.length % 4);
  const bytes = new Uint8Array(usable);
  for (let i = 0; i < usable; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  const view = new DataView(bytes.buffer);
  const out = new Float32Array(usable / 4);
  for (let i = 0; i < out.length; i++) {
    out[i] = view.getFloat32(i * 4, true);
  }
  return out;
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

        const f32 = resampleFloat32(input, this.ctx.sampleRate, this.targetRate);
        if (callbacks.onFloat32Chunk) {
          callbacks.onFloat32Chunk(f32, this.targetRate);
        }
        const pcm16 = new Int16Array(f32.length);
        for (let i = 0; i < f32.length; i++) {
          const s = Math.max(-1, Math.min(1, f32[i]));
          pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
        }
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

/** 可随时打断清空的流式 PCM16 / Float32 语音输出播放器 */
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

  enqueueFloat32(samples: Float32Array, sampleRate = 24000): void {
    if (samples.length === 0) return;
    const rate = Number(sampleRate) >= 8000 ? Number(sampleRate) : 24000;
    const ctx = this.ensureContext(rate);
    const buf = ctx.createBuffer(1, samples.length, rate);
    buf.getChannelData(0).set(samples);
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);

    const now = ctx.currentTime;
    const startAt = this.nextStart > now + 0.005 ? this.nextStart : now + 0.04;
    src.start(startAt);
    this.nextStart = startAt + buf.duration;
    this.scheduled.push(src);
    src.onended = () => {
      this.scheduled = this.scheduled.filter((n) => n !== src);
    };
  }

  enqueuePcm16(pcm16: Int16Array, sampleRate = 24000): void {
    if (pcm16.length === 0) return;
    const f32 = new Float32Array(pcm16.length);
    for (let i = 0; i < pcm16.length; i++) {
      f32[i] = pcm16[i] / 32768;
    }
    this.enqueueFloat32(f32, sampleRate);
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
