/**
 * OpenAI Realtime / Qwen-Omni-Realtime / GLM-Realtime WireCodec.
 */

import type { AppSettings, RealtimeProviderId, ScreenFrameMessage } from "../../../shared/protocol";
import { int16ToBase64 } from "../../audio/aecMic";
import {
  CUA_SYSTEM_INSTRUCTIONS,
  OPENAI_STYLE_TOOLS,
  type RealtimePreset,
  type WireCodec,
  type WireConnectionSpec,
  type WireInboundEvent,
} from "./types";

export class OpenAICompatCodec implements WireCodec {
  readonly provider: RealtimeProviderId;
  readonly supportsNativeFullDuplex = false;
  readonly supportsStandaloneEvents = true;

  constructor(provider: "openai_realtime" | "qwen_omni_realtime" | "glm_realtime") {
    this.provider = provider;
  }

  buildConnectionSpec(settings: AppSettings, preset: RealtimePreset): WireConnectionSpec {
    const base = (settings.realtimeEndpoint || preset.endpoint).trim();
    const model = (settings.realtimeModel || preset.defaultModel).trim();
    const key = (settings.realtimeApiKey || "").trim().replace(/^Bearer\s+/i, "");
    const u = new URL(base);
    if (model && !u.searchParams.has("model")) u.searchParams.set("model", model);
    if (key && !u.searchParams.has("api_key") && this.provider !== "openai_realtime") {
      u.searchParams.set("api_key", key);
    }
    const protocols: string[] = [];
    if (this.provider === "openai_realtime" && key) {
      protocols.push("realtime", `openai-insecure-api-key.${key}`, "openai-beta.realtime-v1");
    }
    return { url: u.toString(), protocols };
  }

  encodeHandshake(
    settings: AppSettings,
    _preset: RealtimePreset,
    handoffContext?: string
  ): Record<string, unknown>[] {
    const instructions =
      handoffContext && handoffContext.trim()
        ? `${CUA_SYSTEM_INSTRUCTIONS}\n\n${handoffContext.trim()}`
        : CUA_SYSTEM_INSTRUCTIONS;
    return [
      {
        type: "session.update",
        session: {
          modalities: ["text", "audio"],
          voice: settings.realtimeVoice || "Cherry",
          instructions,
          input_audio_format: "pcm16",
          output_audio_format: "pcm16",
          turn_detection: {
            type: "server_vad",
            threshold: 0.5,
            prefix_padding_ms: 300,
            silence_duration_ms: 450,
          },
          tools: OPENAI_STYLE_TOOLS,
          tool_choice: "auto",
        },
      },
    ];
  }

  encodePcm16Audio(pcm16: Int16Array): Record<string, unknown>[] {
    return [
      {
        type: "input_audio_buffer.append",
        audio: int16ToBase64(pcm16),
      },
    ];
  }

  encodeScreenFrame(frame: ScreenFrameMessage): Record<string, unknown>[] {
    if (this.provider === "openai_realtime") {
      return [
        {
          type: "conversation.item.create",
          item: {
            type: "message",
            role: "user",
            content: [{ type: "input_image", image_url: `data:${frame.mimeType};base64,${frame.data}` }],
          },
        },
      ];
    }
    return [
      {
        type: "input_image_buffer.append",
        image: frame.data,
      },
    ];
  }

  encodeContextNote(text: string, speakNow: boolean): Record<string, unknown>[] {
    const frames: Record<string, unknown>[] = [
      {
        type: "conversation.item.create",
        item: {
          type: "message",
          role: "user",
          content: [{ type: "input_text", text }],
        },
      },
    ];
    if (speakNow) {
      frames.push({ type: "response.create" });
    }
    return frames;
  }

  encodeToolResult(callId: string, _toolName: string, result: Record<string, unknown>): Record<string, unknown>[] {
    return [
      {
        type: "conversation.item.create",
        item: {
          type: "function_call_output",
          call_id: callId,
          output: JSON.stringify(result),
        },
      },
      { type: "response.create" },
    ];
  }

  decodeFrame(ev: Record<string, unknown>): WireInboundEvent[] {
    const etype = String(ev.type || "");
    const out: WireInboundEvent[] = [];

    if (etype === "input_audio_buffer.speech_started") {
      out.push({ kind: "interrupt" });
    } else if (etype === "conversation.item.input_audio_transcription.completed" && typeof ev.transcript === "string") {
      out.push({ kind: "transcript", role: "user", text: ev.transcript, isFinal: true });
    } else if (
      (etype === "response.audio.delta" || etype === "response.output_audio.delta") &&
      typeof ev.delta === "string"
    ) {
      out.push({ kind: "audio", format: "pcm16", base64: ev.delta, sampleRate: 24000 });
    } else if (
      (etype === "response.audio_transcript.delta" || etype === "response.text.delta") &&
      typeof ev.delta === "string"
    ) {
      out.push({ kind: "transcript", role: "assistant", text: ev.delta });
    } else if (etype === "response.function_call_arguments.done") {
      out.push({
        kind: "tool_call",
        callId: String(ev.call_id || ""),
        name: String(ev.name || ""),
        args: String(ev.arguments || "{}"),
      });
    } else if (etype === "error") {
      const errObj = ev.error as { code?: string; message?: string } | undefined;
      out.push({
        kind: "lifecycle",
        event: {
          type: "error",
          code: errObj?.code,
          message: String(errObj?.message || ev.message || "Realtime 连接错误"),
        },
      });
    }
    return out;
  }

  reset(): void {
    // stateless codec
  }
}
