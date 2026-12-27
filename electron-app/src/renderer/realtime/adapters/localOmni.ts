/**
 * 本地全双工 MiniCPM-o 4.5 桥接协议适配器（Python Sidecar `/v1/local-omni/ws` <-> `llama-omni-server`）
 */

import type { ScreenFrameMessage } from "../../../shared/protocol";
import { base64ToInt16, int16ToBase64 } from "../../audio/aecMic";
import { CUA_SYSTEM_INSTRUCTIONS } from "../tools";
import type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
} from "../types";
import { buildDefaultSocketErrorMessage, resolveDefaultSocketClose } from "./openaiCompatibleBase";

export class LocalOmniAdapter implements RealtimeProtocolAdapter {
  readonly providerId = "local_omni" as const;

  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig {
    return {
      url: ctx.settings.localOmniEndpoint || ctx.preset.endpoint,
      sampleRate: ctx.preset.sampleRate,
    };
  }

  onSocketOpen(ctx: AdapterHostContext): void {
    ctx.sendJson({
      type: "session.init",
      payload: {
        mode: "full_duplex",
        use_tts: true,
        system_prompt: CUA_SYSTEM_INSTRUCTIONS,
      },
    });
    ctx.reportConnectionState("connecting", "正在初始化本地全双工引擎（加载音视频与 TTS）...");
  }

  onMicPcm16(ctx: AdapterHostContext, pcm16: Int16Array): void {
    ctx.sendJson({
      type: "input_audio_buffer.append",
      audio: int16ToBase64(pcm16),
      sample_rate: 16000,
    });
  }

  onSpeechStart(): void {
    // 本地 MiniCPM-o 4.5 为原生全双工模型，支持边说边听，不触发本地强制打断与 response.cancel
  }

  onScreenFrame(ctx: AdapterHostContext, frame: ScreenFrameMessage): void {
    ctx.sendJson({
      type: "input_image_buffer.append",
      image: frame.data,
    });
  }

  onInjectContext(): void {
    // 本地全双工模式不向模型额外注入云端文本事件
  }

  onServerMessage(ctx: AdapterHostContext, ev: Record<string, unknown>): void {
    const etype = String(ev.type || "");
    if (etype === "error") {
      const msg = String(ev.message || "本地全双工引擎未就绪");
      ctx.setError(msg);
      ctx.reportConnectionState("error", msg);
      return;
    }
    if (etype === "session.loading") {
      const pct =
        typeof ev.progress === "number"
          ? Math.round(Math.max(0, Math.min(1, ev.progress)) * 100)
          : null;
      const stage = String(ev.stage || "正在加载本地全双工模型到显存...");
      ctx.reportConnectionState("connecting", pct !== null ? `${stage} (${pct}%)` : stage);
      return;
    }
    if (etype === "session.created") {
      ctx.setError(null);
      const aecNote =
        ctx.micBackend === "windows_system_aec"
          ? "系统级回声消除已开启 · 请直接说话"
          : "请直接说话";
      ctx.reportConnectionState("connected", `本地全双工已就绪（MiniCPM-o 4.5 · ${aecNote}）`);
      return;
    }
    if (etype === "user_transcript" && typeof ev.text === "string" && ev.text.trim()) {
      ctx.actions.onTranscript("user", ev.text.trim());
      return;
    }
    if (etype === "tool_call" && typeof ev.name === "string") {
      ctx.executeTool(ev.name, (ev.arguments as Record<string, unknown>) || {});
      return;
    }
    if (
      (etype === "response.output.delta" || etype === "response.done") &&
      typeof ev.text === "string" &&
      ev.text.trim()
    ) {
      ctx.actions.onTranscript("assistant", ev.text.trim());
    }
    if (typeof ev.audio === "string" && ev.audio) {
      ctx.enqueuePcm16(base64ToInt16(ev.audio), 24000);
    }
  }

  shouldReportTaskEvent(): boolean {
    // 本地模式由悬浮回答卡片直接展示后台回答，不注入语音播报
    return false;
  }

  onSocketError(ctx: AdapterHostContext): string {
    return buildDefaultSocketErrorMessage(ctx);
  }

  onSocketClose(ctx: AdapterHostContext): { state: RealtimeSessionState; detail: string } {
    return resolveDefaultSocketClose(ctx);
  }
}
