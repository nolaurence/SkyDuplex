/**
 * ModelBest MiniCPM-o 5.5 (`semantic-v5` / FC Duplex) WireCodec.
 *
 * Implements:
 *  - Fixed 1s 16kHz Float32 LE PCM unit framing + fixed 640x360 JPEG frame in `omni` mode.
 *  - Gateway queue frame decoding (`session.queued` / `session.queue_update` / `session.queue_done`).
 *  - Quiet-frame omission guard (-44 dBFS threshold when in-flight >= 2, always keeping trailing
 *    silence tick and periodic clock ticks so the server clock stays healthy).
 *  - Estimated context ratio reporting to drive seamless session rotation.
 */

import type { AppSettings, ScreenFrameMessage } from "../../../shared/protocol";
import { encodeFloat32Base64 } from "../../audio/aecMic";
import {
  buildMiniCpmO55WsUrl,
  CUA_SYSTEM_INSTRUCTIONS,
  OPENAI_STYLE_TOOLS,
  type RealtimePreset,
  type WireCodec,
  type WireConnectionSpec,
  type WireInboundEvent,
} from "./types";

const O55_INPUT_RATE = 16000;
const O55_FRAME_W = 640;
const O55_FRAME_H = 360;
const QUIET_DBFS_THRESHOLD = -44.0;
const WINDOW_50MS_SAMPLES = 800; // 50ms at 16kHz
const EST_MAX_UNITS_BEFORE_ROTATE = 240; // ~4 minutes of continuous duplex units

function isAllWindowsQuiet(samples: Float32Array): boolean {
  const len = samples.length;
  if (len === 0) return true;
  for (let offset = 0; offset < len; offset += WINDOW_50MS_SAMPLES) {
    const end = Math.min(len, offset + WINDOW_50MS_SAMPLES);
    let sumSq = 0;
    for (let i = offset; i < end; i++) {
      const s = samples[i];
      sumSq += s * s;
    }
    const rms = Math.sqrt(sumSq / Math.max(1, end - offset));
    const dbfs = rms > 1e-9 ? 20 * Math.log10(rms) : -120;
    if (dbfs >= QUIET_DBFS_THRESHOLD) {
      return false;
    }
  }
  return true;
}

export class MiniCpmO55Codec implements WireCodec {
  readonly provider = "minicpm_o_5_5" as const;
  readonly supportsNativeFullDuplex = true;
  readonly supportsStandaloneEvents = true;

  private sessionReady = false;
  private mode: "audio" | "omni" = "omni";
  private unitIndex = 0;
  private eventSeq = 0;
  private rawChunks: Float32Array[] = [];
  private rawCount = 0;
  private handledTools = new Set<string>();
  private spokenBuf = "";
  private latestFrame = "";
  private fallbackFrame = "";
  private canvas: HTMLCanvasElement | null = null;
  private resizing = false;
  private consecutiveQuiet = 0;
  private sentUnits = 0;
  private ackedUnits = 0;

  validateSettings(settings: AppSettings): string | null {
    const key = (settings.realtimeApiKey || "").trim().replace(/^Bearer\s+/i, "");
    if (!key) {
      return "请先在「设置 → 实时语音」填写 MiniCPM-o 5.5 API Key";
    }
    if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/.test(key)) {
      return "API Key 包含无效字符（如空格或换行），请重新检查";
    }
    return null;
  }

  buildConnectionSpec(settings: AppSettings, preset: RealtimePreset): WireConnectionSpec {
    this.mode = settings.sendScreenFramesToRealtime ? "omni" : "audio";
    if (this.mode === "omni") {
      this.ensureFallbackFrame();
    }
    const key = (settings.realtimeApiKey || "").trim().replace(/^Bearer\s+/i, "");
    const url = buildMiniCpmO55WsUrl(
      settings.realtimeEndpoint || preset.endpoint,
      settings.realtimeModel || preset.defaultModel,
      this.mode
    );
    return {
      url,
      protocols: ["map.realtime", `map-api-key.${key}`],
    };
  }

  encodeHandshake(
    _settings: AppSettings,
    _preset: RealtimePreset,
    handoffContext?: string
  ): Record<string, unknown>[] {
    const segments: Array<{ kind: "text"; text: string }> = [
      { kind: "text", text: CUA_SYSTEM_INSTRUCTIONS },
    ];
    if (handoffContext && handoffContext.trim()) {
      segments.push({ kind: "text", text: handoffContext.trim() });
    }
    return [
      {
        type: "session.init",
        payload: {
          fc_duplex: true,
          system: {
            segments,
            tools: OPENAI_STYLE_TOOLS.map((t) => ({
              type: "function",
              function: {
                name: t.name,
                description: t.description,
                parameters: t.parameters,
              },
            })),
          },
          generate_audio: true,
        },
      },
    ];
  }

  encodePcm16Audio(_pcm16: Int16Array): Record<string, unknown>[] {
    // MiniCPM-o 5.5 consumes Float32LE via encodeFloat32Audio
    return [];
  }

  encodeFloat32Audio(chunk: Float32Array): {
    frames: Record<string, unknown>[];
    skippedQuiet: number;
    estimatedContextRatio?: number;
  } {
    if (!this.sessionReady) {
      return { frames: [], skippedQuiet: 0 };
    }
    this.rawChunks.push(chunk);
    this.rawCount += chunk.length;

    const frames: Record<string, unknown>[] = [];
    let skippedQuiet = 0;

    while (this.rawCount >= O55_INPUT_RATE) {
      const unitSamples = this.takeSamples(O55_INPUT_RATE);
      const quiet = isAllWindowsQuiet(unitSamples);
      const inflight = Math.max(0, this.sentUnits - this.ackedUnits);
      if (quiet) {
        this.consecutiveQuiet += 1;
        // Preserve the first trailing silence packet & periodic keepalive clock ticks (every 4s),
        // and only omit continuous silence when >= 2 units are already in flight.
        if (inflight >= 2 && this.consecutiveQuiet > 1 && this.consecutiveQuiet % 4 !== 0) {
          skippedQuiet += 1;
          continue;
        }
      } else {
        this.consecutiveQuiet = 0;
      }

      const input: Record<string, unknown> = {
        input_id: `unit_${String(this.unitIndex).padStart(6, "0")}`,
        audio_base64: encodeFloat32Base64(unitSamples),
      };
      if (this.mode === "omni") {
        const frame = this.latestFrame || this.ensureFallbackFrame();
        if (frame) {
          input.video_frames = [frame];
        }
      }
      frames.push({ type: "input.append", input });
      this.unitIndex += 1;
      this.sentUnits += 1;
    }

    const estimatedContextRatio = Math.min(1, this.sentUnits / EST_MAX_UNITS_BEFORE_ROTATE);
    return { frames, skippedQuiet, estimatedContextRatio };
  }

  encodeScreenFrame(frame: ScreenFrameMessage): Record<string, unknown>[] {
    if (this.mode === "omni") {
      this.updateFixedFrame(frame);
    }
    return [];
  }

  encodeContextNote(text: string, _speakNow: boolean): Record<string, unknown>[] {
    if (!this.sessionReady || !text.trim()) return [];
    this.eventSeq += 1;
    return [
      {
        type: "input.standalone_event",
        event_id: `evt_${String(this.eventSeq).padStart(6, "0")}`,
        content: text,
      },
    ];
  }

  encodeToolResult(callId: string, _toolName: string, result: Record<string, unknown>): Record<string, unknown>[] {
    const raw = JSON.stringify(result);
    // Red line: keep tool backfill compact (<= 2,048 bytes)
    const content = raw.length > 1800 ? raw.slice(0, 1780) + '..."' : raw;
    return [
      {
        type: "input.tool_result",
        tool_call_id: callId,
        content,
      },
    ];
  }

  encodeClose(): Record<string, unknown> {
    return { type: "session.close" };
  }

  decodeFrame(ev: Record<string, unknown>): WireInboundEvent[] {
    const etype = String(ev.type || "");
    const out: WireInboundEvent[] = [];

    if (etype === "session.queued" || etype === "session.queue_update" || etype === "session.queue_done") {
      const phase = etype === "session.queued" ? "queued" : etype === "session.queue_update" ? "update" : "done";
      out.push({
        kind: "lifecycle",
        event: {
          type: "session.queue",
          phase,
          position: typeof ev.position === "number" ? ev.position : undefined,
          estimatedWaitS: typeof ev.estimated_wait_s === "number" ? ev.estimated_wait_s : undefined,
        },
      });
      return out;
    }

    if (etype === "input.committed" || etype === "input.ack" || etype === "input.accepted") {
      this.ackedUnits = Math.min(this.sentUnits, this.ackedUnits + 1);
      return out;
    }

    if (etype === "session.usage.updated") {
      out.push({
        kind: "lifecycle",
        event: {
          type: "session.usage",
          seconds: typeof ev.seconds === "number" ? ev.seconds : undefined,
          contextUsageRatio:
            typeof ev.context_usage_ratio === "number" ? ev.context_usage_ratio : undefined,
        },
      });
      return out;
    }

    if (etype === "session.created") {
      this.sessionReady = true;
      this.unitIndex = 0;
      this.sentUnits = 0;
      this.ackedUnits = 0;
      this.consecutiveQuiet = 0;
      this.rawChunks = [];
      this.rawCount = 0;
      this.handledTools.clear();
      this.spokenBuf = "";
      out.push({
        kind: "lifecycle",
        event: {
          type: "session.created",
          detail: `已连接 MiniCPM-o 5.5（${this.mode === "omni" ? "音视频" : "纯音频"}全双工 · 请直接说话）`,
        },
      });
      return out;
    }

    if (etype === "error") {
      const errObj = ev.error as { code?: string; message?: string } | undefined;
      const code = String(errObj?.code || ev.code || "error");
      const msg = String(errObj?.message || ev.message || "");
      out.push({
        kind: "lifecycle",
        event: {
          type: "error",
          code,
          message: `MiniCPM-o 5.5 错误 (${code})${msg ? `：${msg}` : ""}`,
        },
      });
      return out;
    }

    if (etype === "session.closed") {
      const reason = String(ev.reason || "closed");
      out.push({
        kind: "lifecycle",
        event: {
          type: "session.closed",
          reason,
          fatal: reason !== "client_closed",
        },
      });
      return out;
    }

    if (etype === "response.tool_call.done") {
      const id = String(ev.tool_call_id || "").trim();
      if (!id || this.handledTools.has(id)) return out;
      this.handledTools.add(id);
      const errObj = ev.error as { code?: string; message?: string } | undefined;
      const call = (ev.call as { name?: string; arguments?: string | Record<string, unknown> }) || {};
      out.push({
        kind: "tool_call",
        callId: id,
        name: String(call.name || ""),
        args: call.arguments ?? {},
        parseError: errObj ? String(errObj.message || errObj.code || "tool_call_parse_failed") : undefined,
      });
      return out;
    }

    if (etype === "response.spoken.delta") {
      const steps = Array.isArray(ev.steps) ? (ev.steps as Array<{ kind?: string; text?: string }>) : [];
      const deltaText = steps
        .filter((s) => s?.kind === "text" && typeof s.text === "string")
        .map((s) => s.text)
        .join("");
      if (deltaText) {
        this.spokenBuf += deltaText;
        out.push({ kind: "transcript", role: "assistant", text: this.spokenBuf });
      }
      if (typeof ev.audio === "string" && ev.audio) {
        out.push({
          kind: "audio",
          format: "float32",
          base64: ev.audio,
          sampleRate: Number(ev.sample_rate) || 24000,
        });
      }
      return out;
    }

    if (etype === "response.spoken.end") {
      const reason = String(ev.reason || "");
      if (reason === "turn_eos" && typeof ev.full_text === "string" && ev.full_text.trim()) {
        out.push({ kind: "transcript", role: "assistant", text: ev.full_text.trim(), isFinal: true });
      }
      if (reason === "listen") {
        out.push({ kind: "interrupt" });
      }
      if (reason === "turn_eos" || reason === "listen") {
        this.spokenBuf = "";
      }
      return out;
    }

    // Legacy noFC fallback events
    if (etype === "response.output.delta") {
      if (ev.kind === "text" && typeof ev.text === "string" && ev.text) {
        this.spokenBuf += ev.text;
        out.push({ kind: "transcript", role: "assistant", text: this.spokenBuf });
      } else if (ev.kind === "audio" && typeof ev.audio === "string" && ev.audio) {
        out.push({
          kind: "audio",
          format: "float32",
          base64: ev.audio,
          sampleRate: Number(ev.sample_rate) || 24000,
        });
      } else if (ev.kind === "listen") {
        this.spokenBuf = "";
      }
    }

    return out;
  }

  reset(): void {
    this.sessionReady = false;
    this.unitIndex = 0;
    this.sentUnits = 0;
    this.ackedUnits = 0;
    this.consecutiveQuiet = 0;
    this.rawChunks = [];
    this.rawCount = 0;
    this.handledTools.clear();
    this.spokenBuf = "";
    this.latestFrame = "";
  }

  private takeSamples(count: number): Float32Array {
    const out = new Float32Array(count);
    let offset = 0;
    while (offset < count && this.rawChunks.length > 0) {
      const head = this.rawChunks[0];
      const need = count - offset;
      if (head.length <= need) {
        out.set(head, offset);
        offset += head.length;
        this.rawChunks.shift();
      } else {
        out.set(head.subarray(0, need), offset);
        this.rawChunks[0] = head.subarray(need);
        offset += need;
      }
    }
    this.rawCount = Math.max(0, this.rawCount - count);
    return out;
  }

  private ensureFallbackFrame(): string {
    if (this.fallbackFrame) return this.fallbackFrame;
    if (typeof document === "undefined") return "";
    const canvas = this.canvas || document.createElement("canvas");
    this.canvas = canvas;
    canvas.width = O55_FRAME_W;
    canvas.height = O55_FRAME_H;
    const ctx = canvas.getContext("2d", { alpha: false });
    if (ctx) {
      ctx.fillStyle = "#151820";
      ctx.fillRect(0, 0, O55_FRAME_W, O55_FRAME_H);
      const dataUrl = canvas.toDataURL("image/jpeg", 0.65);
      this.fallbackFrame = dataUrl.slice(dataUrl.indexOf(",") + 1);
    }
    return this.fallbackFrame;
  }

  private updateFixedFrame(frame: ScreenFrameMessage): void {
    if (typeof document === "undefined" || typeof Image === "undefined" || this.resizing) {
      return;
    }
    const rawData = frame.data.includes(",")
      ? frame.data
      : `data:${frame.mimeType || "image/jpeg"};base64,${frame.data}`;
    this.resizing = true;
    const img = new Image();
    img.onload = () => {
      try {
        const canvas = this.canvas || document.createElement("canvas");
        this.canvas = canvas;
        canvas.width = O55_FRAME_W;
        canvas.height = O55_FRAME_H;
        const ctx = canvas.getContext("2d", { alpha: false });
        if (ctx) {
          ctx.fillStyle = "#000000";
          ctx.fillRect(0, 0, O55_FRAME_W, O55_FRAME_H);
          const scale = Math.min(
            O55_FRAME_W / Math.max(1, img.width),
            O55_FRAME_H / Math.max(1, img.height)
          );
          const dw = Math.round(img.width * scale);
          const dh = Math.round(img.height * scale);
          const dx = Math.floor((O55_FRAME_W - dw) / 2);
          const dy = Math.floor((O55_FRAME_H - dh) / 2);
          ctx.drawImage(img, dx, dy, dw, dh);
          const dataUrl = canvas.toDataURL("image/jpeg", 0.68);
          this.latestFrame = dataUrl.slice(dataUrl.indexOf(",") + 1);
        }
      } catch {
        // ignore resize errors
      } finally {
        this.resizing = false;
      }
    };
    img.onerror = () => {
      this.resizing = false;
    };
    img.src = rawData;
  }
}
