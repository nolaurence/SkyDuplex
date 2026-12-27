/**
 * OpenAI Realtime 兼容协议公共基座（供 OpenAI Realtime / Qwen-Omni-Realtime / GLM-Realtime 复用）
 */

import type { RealtimeProviderId, ScreenFrameMessage } from "../../../shared/protocol";
import { base64ToInt16, int16ToBase64 } from "../../audio/aecMic";
import { CUA_SYSTEM_INSTRUCTIONS, OPENAI_STYLE_TOOLS } from "../tools";
import type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
} from "../types";

/** 通用 WebSocket 关闭状态归并逻辑 */
export function resolveDefaultSocketClose(
  ctx: AdapterHostContext,
  fallbackDetail = "Realtime 会话已断开"
): { state: RealtimeSessionState; detail: string } {
  const err = ctx.getError();
  if (err) {
    return { state: "error", detail: err };
  }
  return { state: "disconnected", detail: fallbackDetail };
}

/** 通用 WebSocket 错误提示构造 */
export function buildDefaultSocketErrorMessage(ctx: AdapterHostContext): string {
  return `连接 ${ctx.preset.label} 失败，请检查 API Key、网络或本地模型服务`;
}

/**
 * 构建带有 model（及可选 api_key）查询参数的 Realtime WebSocket URL
 */
export function buildQueryParamRealtimeUrl(
  ctx: AdapterHostContext,
  options: { includeApiKey: boolean }
): string {
  const base = (ctx.settings.realtimeEndpoint || ctx.preset.endpoint).trim();
  const model = (ctx.settings.realtimeModel || ctx.preset.defaultModel).trim();
  const key = (ctx.settings.realtimeApiKey || "").trim();

  const u = new URL(base);
  if (model && !u.searchParams.has("model")) {
    u.searchParams.set("model", model);
  }
  if (options.includeApiKey && key && !u.searchParams.has("api_key")) {
    u.searchParams.set("api_key", key);
  }
  return u.toString();
}

/**
 * OpenAI Realtime 风格协议基类：
 * 统一封装 session.update 握手、PCM16 音频上行、barge-in（flush + response.cancel）、
 * 文本上下文注入与服务端增量事件/工具调用解析。
 */
export abstract class OpenAiCompatibleRealtimeAdapter implements RealtimeProtocolAdapter {
  abstract readonly providerId: RealtimeProviderId;

  abstract buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig;

  abstract onScreenFrame(ctx: AdapterHostContext, frame: ScreenFrameMessage): void;

  onSocketOpen(ctx: AdapterHostContext): void {
    ctx.sendJson({
      type: "session.update",
      session: {
        modalities: ["text", "audio"],
        voice: ctx.settings.realtimeVoice || "Cherry",
        instructions: CUA_SYSTEM_INSTRUCTIONS,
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
    });
    ctx.reportConnectionState("connected", `已连接 ${ctx.preset.label}（AEC 已开启）`);
  }

  onMicPcm16(ctx: AdapterHostContext, pcm16: Int16Array): void {
    ctx.sendJson({
      type: "input_audio_buffer.append",
      audio: int16ToBase64(pcm16),
    });
  }

  onSpeechStart(ctx: AdapterHostContext): void {
    ctx.flushPlayer();
    ctx.sendJson({ type: "response.cancel" });
  }

  onInjectContext(ctx: AdapterHostContext, text: string, speakNow: boolean): void {
    ctx.sendJson({
      type: "conversation.item.create",
      item: {
        type: "message",
        role: "user",
        content: [{ type: "input_text", text }],
      },
    });
    if (speakNow) {
      ctx.sendJson({ type: "response.create" });
    }
  }

  onServerMessage(ctx: AdapterHostContext, ev: Record<string, unknown>): void {
    const etype = String(ev.type || "");
    if (etype === "input_audio_buffer.speech_started") {
      ctx.flushPlayer();
    } else if (
      etype === "conversation.item.input_audio_transcription.completed" &&
      typeof ev.transcript === "string"
    ) {
      ctx.actions.onTranscript("user", ev.transcript);
    } else if (
      (etype === "response.audio.delta" || etype === "response.output_audio.delta") &&
      typeof ev.delta === "string"
    ) {
      ctx.enqueuePcm16(base64ToInt16(ev.delta), 24000);
    } else if (
      (etype === "response.audio_transcript.delta" || etype === "response.text.delta") &&
      typeof ev.delta === "string"
    ) {
      ctx.actions.onTranscript("assistant", ev.delta);
    } else if (etype === "response.function_call_arguments.done") {
      const callId = String(ev.call_id || "");
      const name = String(ev.name || "");
      const args = String(ev.arguments || "{}");
      const output = ctx.executeTool(name, args);
      ctx.sendJson({
        type: "conversation.item.create",
        item: {
          type: "function_call_output",
          call_id: callId,
          output: JSON.stringify(output),
        },
      });
      ctx.sendJson({ type: "response.create" });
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
