/**
 * Google Gemini Live (BidiGenerateContent) 协议适配器
 */

import type { ScreenFrameMessage } from "../../../shared/protocol";
import { base64ToInt16, int16ToBase64 } from "../../audio/aecMic";
import { buildGeminiFunctionDeclarations, CUA_SYSTEM_INSTRUCTIONS } from "../tools";
import type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
} from "../types";
import { buildDefaultSocketErrorMessage, resolveDefaultSocketClose } from "./openaiCompatibleBase";

export class GeminiLiveAdapter implements RealtimeProtocolAdapter {
  readonly providerId = "gemini_live_1" as const;

  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig {
    const base = (ctx.settings.realtimeEndpoint || ctx.preset.endpoint).trim();
    const key = (ctx.settings.realtimeApiKey || "").trim();
    const u = new URL(base);
    if (key && !u.searchParams.has("key")) {
      u.searchParams.set("key", key);
    }
    return {
      url: u.toString(),
      sampleRate: ctx.preset.sampleRate,
    };
  }

  onSocketOpen(ctx: AdapterHostContext): void {
    const model = (ctx.settings.realtimeModel || ctx.preset.defaultModel).trim();
    ctx.sendJson({
      setup: {
        model: model.startsWith("models/") ? model : `models/${model}`,
        generationConfig: {
          responseModalities: ["AUDIO"],
        },
        systemInstruction: {
          parts: [{ text: CUA_SYSTEM_INSTRUCTIONS }],
        },
        tools: [
          {
            functionDeclarations: buildGeminiFunctionDeclarations(),
          },
        ],
      },
    });
    ctx.reportConnectionState("connected", `已连接 ${ctx.preset.label}（AEC 已开启）`);
  }

  onMicPcm16(ctx: AdapterHostContext, pcm16: Int16Array): void {
    ctx.sendJson({
      realtimeInput: {
        audio: {
          mimeType: "audio/pcm;rate=16000",
          data: int16ToBase64(pcm16),
        },
      },
    });
  }

  onSpeechStart(ctx: AdapterHostContext): void {
    // Gemini Live 仅本地清空播放器，不发送 OpenAI 风格的 response.cancel
    ctx.flushPlayer();
  }

  onScreenFrame(ctx: AdapterHostContext, frame: ScreenFrameMessage): void {
    ctx.sendJson({
      realtimeInput: {
        video: {
          mimeType: frame.mimeType || "image/jpeg",
          data: frame.data,
        },
      },
    });
  }

  onInjectContext(ctx: AdapterHostContext, text: string, speakNow: boolean): void {
    ctx.sendJson({
      clientContent: {
        turns: [{ role: "user", parts: [{ text }] }],
        turnComplete: speakNow,
      },
    });
  }

  onServerMessage(ctx: AdapterHostContext, ev: Record<string, unknown>): void {
    const toolCall = ev.toolCall as
      | { functionCalls?: Array<{ id?: string; name: string; args?: Record<string, unknown> }> }
      | undefined;
    if (toolCall?.functionCalls) {
      const responses = toolCall.functionCalls.map((fc) => ({
        id: fc.id,
        name: fc.name,
        response: ctx.executeTool(fc.name, fc.args || {}),
      }));
      ctx.sendJson({ toolResponse: { functionResponses: responses } });
      return;
    }

    const sc = ev.serverContent as Record<string, unknown> | undefined;
    if (!sc) return;
    if (sc.interrupted) {
      ctx.flushPlayer();
      return;
    }
    const mt = sc.modelTurn as
      | { parts?: Array<{ text?: string; inlineData?: { mimeType?: string; data?: string } }> }
      | undefined;
    for (const part of mt?.parts || []) {
      if (part.text) {
        ctx.actions.onTranscript("assistant", part.text);
      }
      if (part.inlineData?.data && part.inlineData.mimeType?.includes("audio/pcm")) {
        ctx.enqueuePcm16(base64ToInt16(part.inlineData.data), 24000);
      }
    }
  }

  shouldReportTaskEvent(): boolean {
    return true;
  }

  onSocketError(ctx: AdapterHostContext): string {
    return buildDefaultSocketErrorMessage(ctx);
  }

  onSocketClose(ctx: AdapterHostContext): { state: RealtimeSessionState; detail: string } {
    return resolveDefaultSocketClose(ctx);
  }
}
