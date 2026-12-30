/**
 * Local `llama-omni-server` full-duplex bridge (`/v1/local-omni/ws`) WireCodec.
 */

import type { AppSettings, ScreenFrameMessage } from "../../../shared/protocol";
import { int16ToBase64 } from "../../audio/aecMic";
import {
  CUA_SYSTEM_INSTRUCTIONS,
  type RealtimePreset,
  type WireCodec,
  type WireConnectionSpec,
  type WireInboundEvent,
} from "./types";

export class LocalOmniCodec implements WireCodec {
  readonly provider = "local_omni" as const;
  readonly supportsNativeFullDuplex = true;
  readonly supportsStandaloneEvents = false;

  buildConnectionSpec(settings: AppSettings, preset: RealtimePreset): WireConnectionSpec {
    return {
      url: settings.localOmniEndpoint || preset.endpoint,
      protocols: [],
    };
  }

  encodeHandshake(
    _settings: AppSettings,
    _preset: RealtimePreset,
    handoffContext?: string
  ): Record<string, unknown>[] {
    const prompt =
      handoffContext && handoffContext.trim()
        ? `${CUA_SYSTEM_INSTRUCTIONS}\n\n${handoffContext.trim()}`
        : CUA_SYSTEM_INSTRUCTIONS;
    return [
      {
        type: "session.init",
        payload: { mode: "full_duplex", use_tts: true, system_prompt: prompt },
      },
    ];
  }

  encodePcm16Audio(pcm16: Int16Array): Record<string, unknown>[] {
    return [
      {
        type: "input_audio_buffer.append",
        audio: int16ToBase64(pcm16),
        sample_rate: 16000,
      },
    ];
  }

  encodeScreenFrame(frame: ScreenFrameMessage): Record<string, unknown>[] {
    return [
      {
        type: "input_image_buffer.append",
        image: frame.data,
      },
    ];
  }

  encodeContextNote(_text: string, _speakNow: boolean): Record<string, unknown>[] {
    return [];
  }

  encodeToolResult(_callId: string, _toolName: string, _result: Record<string, unknown>): Record<string, unknown>[] {
    return [];
  }

  decodeFrame(ev: Record<string, unknown>): WireInboundEvent[] {
    const etype = String(ev.type || "");
    const out: WireInboundEvent[] = [];

    if (etype === "error") {
      out.push({
        kind: "lifecycle",
        event: { type: "error", message: String(ev.message || "本地全双工引擎未就绪") },
      });
      return out;
    }
    if (etype === "session.loading") {
      out.push({
        kind: "lifecycle",
        event: {
          type: "session.loading",
          stage: String(ev.stage || "正在加载本地全双工模型到显存..."),
          progress: typeof ev.progress === "number" ? ev.progress : null,
        },
      });
      return out;
    }
    if (etype === "session.created") {
      out.push({ kind: "lifecycle", event: { type: "session.created" } });
      return out;
    }
    if (etype === "user_transcript" && typeof ev.text === "string" && ev.text.trim()) {
      out.push({ kind: "transcript", role: "user", text: ev.text.trim(), isFinal: true });
      return out;
    }
    if (etype === "tool_call" && typeof ev.name === "string") {
      out.push({
        kind: "tool_call",
        callId: String(ev.call_id || `local_${Date.now()}`),
        name: ev.name,
        args: (ev.arguments as Record<string, unknown>) || {},
      });
      return out;
    }
    if ((etype === "response.output.delta" || etype === "response.done") && typeof ev.text === "string" && ev.text.trim()) {
      out.push({ kind: "transcript", role: "assistant", text: ev.text.trim(), isFinal: etype === "response.done" });
    }
    if (typeof ev.audio === "string" && ev.audio) {
      out.push({ kind: "audio", format: "pcm16", base64: ev.audio, sampleRate: 24000 });
    }
    return out;
  }

  reset(): void {
    // stateless
  }
}
