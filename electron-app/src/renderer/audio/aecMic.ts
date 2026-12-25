/**
 * 麦克风回声消除采集与低延迟 PCM16 / Float32 语音播放器
 *
 * - Windows 优先走 Python Sidecar 的系统级 WASAPI Loopback AEC（`/v1/audio/mic`，基于 Windows Voice Capture DSP），
 *   可同时消除本机浏览器/视频播放器外放或耳机串音以及本应用 TTS 语音，避免视频声音混入 MiniCPM-o 4.5 与 ASR 输入。
 * - macOS / Linux 或系统级 AEC 不可用时自动无缝回退至 Chromium 原生 WebRTC AEC (`getUserMedia`)。
 */

export type MicCaptureBackend = "windows_system_aec" | "browser_aec";

export interface MicCaptureOptions {
  sidecarUrl?: string;
  preferSystemAec?: boolean;
  onBackendReady?: (backend: MicCaptureBackend) => void;
}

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

function isWindowsRenderer(): boolean {
  return typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent);
}

function buildSidecarMicWsUrl(sidecarUrl: string, sampleRate: number): string {
  const base = sidecarUrl.trim().replace(/\/+$/, "").replace(/^http/i, "ws");
  return `${base}/v1/audio/mic?sample_rate=${encodeURIComponent(String(sampleRate))}&chunk_ms=40`;
}

export class AecMicrophoneCapture {
  private stream: MediaStream | null = null;
  private ctx: AudioContext | null = null;
  private processor: ScriptProcessorNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private sidecarWs: WebSocket | null = null;
  private sidecarWatchdog: ReturnType<typeof setInterval> | null = null;
  private lastSidecarFrameMs = 0;
  private backend: MicCaptureBackend | null = null;
  private sessionGen = 0;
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

  get activeBackend(): MicCaptureBackend | null {
    return this.backend;
  }

  private emitFromFloat32(
    input: Float32Array,
    inputRate: number,
    callbacks: MicCaptureCallbacks
  ): void {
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

    const f32 = resampleFloat32(input, inputRate, this.targetRate);
    if (callbacks.onFloat32Chunk) {
      callbacks.onFloat32Chunk(f32, this.targetRate);
    }
    const pcm16 = new Int16Array(f32.length);
    for (let i = 0; i < f32.length; i++) {
      const s = Math.max(-1, Math.min(1, f32[i]));
      pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    callbacks.onPcmChunk(pcm16, this.targetRate);
  }

  private emitFromPcm16(
    pcm16In: Int16Array,
    inputRate: number,
    callbacks: MicCaptureCallbacks
  ): void {
    if (pcm16In.length === 0) return;
    let sumSq = 0;
    for (let i = 0; i < pcm16In.length; i++) {
      const s = pcm16In[i] / 32768;
      sumSq += s * s;
    }
    const rms = Math.sqrt(sumSq / Math.max(1, pcm16In.length));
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

    if (inputRate === this.targetRate) {
      if (callbacks.onFloat32Chunk) {
        const f32 = new Float32Array(pcm16In.length);
        for (let i = 0; i < pcm16In.length; i++) {
          f32[i] = pcm16In[i] / 32768;
        }
        callbacks.onFloat32Chunk(f32, this.targetRate);
      }
      callbacks.onPcmChunk(pcm16In, this.targetRate);
      return;
    }

    const f32In = new Float32Array(pcm16In.length);
    for (let i = 0; i < pcm16In.length; i++) {
      f32In[i] = pcm16In[i] / 32768;
    }
    const f32 = resampleFloat32(f32In, inputRate, this.targetRate);
    if (callbacks.onFloat32Chunk) {
      callbacks.onFloat32Chunk(f32, this.targetRate);
    }
    const pcm16 = new Int16Array(f32.length);
    for (let i = 0; i < f32.length; i++) {
      const s = Math.max(-1, Math.min(1, f32[i]));
      pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    callbacks.onPcmChunk(pcm16, this.targetRate);
  }

  private tryStartSidecarSystemAec(
    gen: number,
    targetSampleRate: number,
    sidecarUrl: string,
    callbacks: MicCaptureCallbacks,
    options?: MicCaptureOptions
  ): Promise<boolean> {
    return new Promise((resolve) => {
      let settled = false;
      let ready = false;
      let actualRate = targetSampleRate;
      const wsUrl = buildSidecarMicWsUrl(sidecarUrl, targetSampleRate);
      let ws: WebSocket;
      try {
        ws = new WebSocket(wsUrl);
      } catch {
        resolve(false);
        return;
      }
      ws.binaryType = "arraybuffer";
      this.sidecarWs = ws;

      const finish = (ok: boolean) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (!ok && this.sidecarWs === ws) {
          this.sidecarWs = null;
          this.clearSidecarWatchdog();
          try {
            ws.close();
          } catch {
            // ignore
          }
        }
        resolve(ok);
      };

      const timer = setTimeout(() => {
        finish(false);
      }, 3000);

      const triggerFallback = () => {
        if (gen !== this.sessionGen || !this.active || this.backend !== "windows_system_aec") {
          return;
        }
        this.clearSidecarWatchdog();
        if (this.sidecarWs === ws) {
          this.sidecarWs = null;
        }
        try {
          ws.close(1000, "aec_stall_fallback");
        } catch {
          // ignore
        }
        this.active = false;
        this.backend = null;
        void this.startBrowserMic(gen, targetSampleRate, callbacks, options);
      };

      ws.onmessage = (ev) => {
        if (gen !== this.sessionGen) {
          try {
            ws.close();
          } catch {
            // ignore
          }
          finish(false);
          return;
        }
        if (typeof ev.data === "string") {
          try {
            const msg = JSON.parse(ev.data) as {
              type?: string;
              backend?: string;
              sampleRate?: number;
            };
            if (msg.type === "mic.ready") {
              ready = true;
              if (typeof msg.sampleRate === "number" && msg.sampleRate >= 8000) {
                actualRate = msg.sampleRate;
              }
              this.active = true;
              this.backend = "windows_system_aec";
              this.lastSidecarFrameMs = Date.now();
              this.clearSidecarWatchdog();
              // Watchdog: if Sidecar AEC stops delivering audio frames (e.g. silent stall),
              // transparently fall back to Chromium getUserMedia so the user never loses voice input.
              this.sidecarWatchdog = setInterval(() => {
                if (gen !== this.sessionGen || !this.active || this.backend !== "windows_system_aec") {
                  this.clearSidecarWatchdog();
                  return;
                }
                if (Date.now() - this.lastSidecarFrameMs > 2500) {
                  triggerFallback();
                }
              }, 800);
              options?.onBackendReady?.("windows_system_aec");
              finish(true);
            } else if (msg.type === "mic.unavailable") {
              finish(false);
            }
          } catch {
            // ignore non-json control message
          }
          return;
        }
        if (!ready || !this.active) return;
        if (ev.data instanceof ArrayBuffer && ev.data.byteLength >= 2) {
          this.lastSidecarFrameMs = Date.now();
          const usable = ev.data.byteLength - (ev.data.byteLength % 2);
          const pcm16 = new Int16Array(ev.data, 0, usable / 2);
          this.emitFromPcm16(pcm16, actualRate, callbacks);
        }
      };

      ws.onerror = () => {
        if (!ready) {
          finish(false);
        }
      };

      ws.onclose = () => {
        this.clearSidecarWatchdog();
        if (this.sidecarWs === ws) {
          this.sidecarWs = null;
        }
        if (!ready) {
          finish(false);
          return;
        }
        // Unexpected mid-session drop: transparently fall back to Chromium getUserMedia AEC
        triggerFallback();
      };
    });
  }

  private clearSidecarWatchdog(): void {
    if (this.sidecarWatchdog !== null) {
      clearInterval(this.sidecarWatchdog);
      this.sidecarWatchdog = null;
    }
  }

  private async startBrowserMic(
    gen: number,
    targetSampleRate: number,
    callbacks: MicCaptureCallbacks,
    options?: MicCaptureOptions
  ): Promise<void> {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: false,
          autoGainControl: false,
          channelCount: 1,
          sampleRate: targetSampleRate,
        },
        video: false,
      });
      if (gen !== this.sessionGen) {
        for (const t of stream.getTracks()) t.stop();
        return;
      }
      this.stream = stream;

      this.ctx = new AudioContext({ sampleRate: targetSampleRate });
      if (this.ctx.state === "suspended") {
        await this.ctx.resume();
      }
      if (gen !== this.sessionGen) {
        this.stop();
        return;
      }
      this.source = this.ctx.createMediaStreamSource(this.stream);
      // 2048 samples @ 16kHz/24kHz; route through a zero-gain node so Chromium keeps clocking
      // ScriptProcessorNode without leaking raw mic audio back into speakers.
      this.processor = this.ctx.createScriptProcessor(2048, 1, 1);
      const silentSink = this.ctx.createGain();
      silentSink.gain.value = 0;

      this.processor.onaudioprocess = (ev) => {
        if (!this.active || !this.ctx || gen !== this.sessionGen) return;
        const input = ev.inputBuffer.getChannelData(0);
        this.emitFromFloat32(input, this.ctx.sampleRate, callbacks);
      };

      this.source.connect(this.processor);
      this.processor.connect(silentSink);
      silentSink.connect(this.ctx.destination);
      this.active = true;
      this.backend = "browser_aec";
      options?.onBackendReady?.("browser_aec");
    } catch (err) {
      if (gen === this.sessionGen) {
        this.stop();
        callbacks.onError?.(err instanceof Error ? err.message : String(err));
      }
    }
  }

  async start(
    targetSampleRate: number,
    callbacks: MicCaptureCallbacks,
    options?: MicCaptureOptions
  ): Promise<void> {
    if (this.active) return;
    const gen = ++this.sessionGen;
    this.targetRate = targetSampleRate;
    this.speaking = false;
    this.backend = null;

    const wantSystemAec =
      options?.preferSystemAec !== false &&
      Boolean(options?.sidecarUrl) &&
      isWindowsRenderer();

    if (wantSystemAec && options?.sidecarUrl) {
      const ok = await this.tryStartSidecarSystemAec(
        gen,
        targetSampleRate,
        options.sidecarUrl,
        callbacks,
        options
      );
      if (ok || gen !== this.sessionGen) {
        return;
      }
    }

    await this.startBrowserMic(gen, targetSampleRate, callbacks, options);
  }

  stop(): void {
    this.sessionGen += 1;
    this.active = false;
    this.speaking = false;
    this.backend = null;
    this.clearSidecarWatchdog();
    if (this.sidecarWs) {
      const ws = this.sidecarWs;
      this.sidecarWs = null;
      try {
        ws.close(1000, "mic_stop");
      } catch {
        // ignore
      }
    }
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
