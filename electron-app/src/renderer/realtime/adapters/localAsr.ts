/**
 * 本地流式 ASR 回退协议适配器（Python Silero VAD + SenseVoice `/v1/stream`）
 */

import type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
} from "../types";

export class LocalAsrAdapter implements RealtimeProtocolAdapter {
  readonly providerId = "local_asr_fallback" as const;

  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig {
    const wsUrl = ctx.settings.sidecarUrl.replace(/^http/i, "ws") + "/v1/stream";
    return {
      url: wsUrl,
      sampleRate: ctx.preset.sampleRate,
    };
  }

  onSocketOpen(ctx: AdapterHostContext): void {
    ctx.reportConnectionState("connected", "已连接本地流式 ASR (Silero + SenseVoice)");
  }

  onMicPcm16(ctx: AdapterHostContext, pcm16: Int16Array): void {
    ctx.sendBinary(pcm16.buffer.slice(pcm16.byteOffset, pcm16.byteOffset + pcm16.byteLength));
  }

  onSpeechStart(ctx: AdapterHostContext): void {
    ctx.flushPlayer();
  }

  onServerMessage(ctx: AdapterHostContext, ev: Record<string, unknown>): void {
    const data = ev.data as { text?: string } | undefined;
    if (ev.type === "asr.final" && data?.text) {
      ctx.actions.onTranscript("user", data.text);
    }
  }

  shouldReportTaskEvent(): boolean {
    return false;
  }

  onSocketError(): string {
    return "连接本地流式 ASR 失败，请检查 Python Sidecar 服务状态";
  }

  onSocketClose(ctx: AdapterHostContext): { state: RealtimeSessionState; detail: string } {
    const err = ctx.getError();
    if (err) {
      return { state: "error", detail: err };
    }
    return { state: "disconnected", detail: "本地 ASR 连接已断开" };
  }
}
