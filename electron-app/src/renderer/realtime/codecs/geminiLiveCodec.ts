/**
 * Google Gemini Live (`BidiGenerateContent`) WireCodec.
 */

import type { AppSettings, ScreenFrameMessage } from "../../../shared/protocol";
import { int16ToBase64 } from "../../audio/aecMic";
import {
  CUA_SYSTEM_INSTRUCTIONS,
  OPENAI_STYLE_TOOLS,
  type RealtimePreset,
  type WireCodec,
  type WireConnectionSpec,
  type WireInboundEvent,
} from "./types";

export class GeminiLiveCodec implements WireCodec {
  readonly provider = "gemini_live_1" as const;
  readonly supportsNativeFullDuplex = false;
  readonly supportsStandaloneEvents = true;

  buildConnectionSpec(settings: AppSettings, preset: RealtimePreset): WireConnectionSpec {
    const base = (settings.realtimeEndpoint || preset.endpoint).trim();
    const key = (settings.realtimeApiKey || "").trim().replace(/^Bearer\s+/i, "");
    const u = new URL(base);
    if (key && !u.searchParams.has("key")) u.searchParams.set("key", key);
    return { url: u.toString(), protocols: [] };
  }

  encodeHandshake(
    settings: AppSettings,
    preset: RealtimePreset,
    handoffContext?: string
  ): Record<string, unknown>[] {
    const model = settings.realtimeModel || preset.defaultModel;
    const instructions =
      handoffContext && handoffContext.trim()
        ? `${CUA_SYSTEM_INSTRUCTIONS}\n\n${handoffContext.trim()}`
        : CUA_SYSTEM_INSTRUCTIONS;
    return [
      {
        setup: {
          model: model.startsWith("models/") ? model : `models/${model}`,
          generationConfig: {
            responseModalities: ["AUDIO"],
          },
          systemInstruction: {
            parts: [{ text: instructions }],
          },
          tools: [
            {
              functionDeclarations: OPENAI_STYLE_TOOLS.map((t) => ({
                name: t.name,
                description: t.description,
                parameters: t.parameters,
              })),
            },
          ],
        },
      },
    ];
  }

  encodePcm16Audio(pcm16: Int16Array): Record<string, unknown>[] {
    return [
      {
        realtimeInput: {
          audio: { mimeType: "audio/pcm;rate=16000", data: int16ToBase64(pcm16) },
        },
      },
    ];
  }

  encodeScreenFrame(frame: ScreenFrameMessage): Record<string, unknown>[] {
    return [
      {
        realtimeInput: {
          video: { mimeType: frame.mimeType || "image/jpeg", data: frame.data },
        },
      },
    ];
  }

  encodeContextNote(text: string, speakNow: boolean): Record<string, unknown>[] {
    return [
      {
        clientContent: {
          turns: [{ role: "user", parts: [{ text }] }],
          turnComplete: speakNow,
        },
      },
    ];
  }

  encodeToolResult(callId: string, toolName: string, result: Record<string, unknown>): Record<string, unknown>[] {
    return [
      {
        toolResponse: {
          functionResponses: [
            {
              id: callId,
              name: toolName,
              response: result,
            },
          ],
        },
      },
    ];
  }

  decodeFrame(ev: Record<string, unknown>): WireInboundEvent[] {
    const out: WireInboundEvent[] = [];
    const toolCall = ev.toolCall as
      | { functionCalls?: Array<{ id?: string; name: string; args?: Record<string, unknown> }> }
      | undefined;
    if (toolCall?.functionCalls) {
      for (const fc of toolCall.functionCalls) {
        out.push({
          kind: "tool_call",
          callId: String(fc.id || ""),
          name: fc.name,
          args: fc.args || {},
        });
      }
      return out;
    }

    const sc = ev.serverContent as Record<string, unknown> | undefined;
    if (!sc) return out;
    if (sc.interrupted) {
      out.push({ kind: "interrupt" });
      return out;
    }
    const mt = sc.modelTurn as
      | { parts?: Array<{ text?: string; inlineData?: { mimeType?: string; data?: string } }> }
      | undefined;
    for (const part of mt?.parts || []) {
      if (part.text) {
        out.push({ kind: "transcript", role: "assistant", text: part.text });
      }
      if (part.inlineData?.data && part.inlineData.mimeType?.includes("audio/pcm")) {
        out.push({ kind: "audio", format: "pcm16", base64: part.inlineData.data, sampleRate: 24000 });
      }
    }
    return out;
  }

  reset(): void {
    // stateless
  }
}
