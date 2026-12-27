/**
 * ModelBest MiniCPM-o 5.5 云端原生全双工（FC Duplex）协议适配器
 *
 * 特性：
 * - 固定 1 秒（16,000 点）16kHz 单声道 Float32 LE PCM Unit 打包上行；
 * - omni 模式下每个 Unit 附带 1 帧固定 640×360 JPEG 画面（首秒无画面时自动使用深色占位帧）；
 * - 原生全双工监听：用户开口时不主动发 response.cancel，也不主动清空播放器，等待服务端下发 listen 信号；
 * - 支持原生 FC 工具调用去重、解析错误回传及 standalone_event 外部事件注入。
 */

import type { ScreenFrameMessage } from "../../../shared/protocol";
import { decodeFloat32Base64, encodeFloat32Base64 } from "../../audio/aecMic";
import { buildMiniCpmO55Tools, CUA_SYSTEM_INSTRUCTIONS, normalizeApiKey } from "../tools";
import type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
} from "../types";

export const O55_INPUT_RATE = 16000;
export const O55_FRAME_W = 640;
export const O55_FRAME_H = 360;

/**
 * 将用户填写的任意 Base URL 归一化为 ModelBest MiniCPM-o 5.5 实时 WebSocket URL：
 * - https://api.modelbest.cn          -> wss://api.modelbest.cn/v1/realtime?model=MiniCPM-o-5.5&mode=omni
 * - https://api.modelbest.cn/v1       -> wss://api.modelbest.cn/v1/realtime?model=MiniCPM-o-5.5&mode=omni
 * - wss://api.modelbest.cn/v1/realtime -> 保留路径并补全 model / mode
 * - http://127.0.0.1:8080/v1          -> ws://127.0.0.1:8080/v1/realtime?...
 */
export function buildMiniCpmO55WsUrl(
  rawBaseUrl: string,
  model: string,
  mode: "audio" | "omni"
): string {
  let trimmed = (rawBaseUrl || "https://api.modelbest.cn/v1").trim();
  if (!trimmed) {
    trimmed = "https://api.modelbest.cn/v1";
  }
  if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)) {
    trimmed = `https://${trimmed}`;
  }
  const u = new URL(trimmed);
  if (u.protocol === "https:") {
    u.protocol = "wss:";
  } else if (u.protocol === "http:") {
    u.protocol = "ws:";
  } else if (u.protocol !== "wss:" && u.protocol !== "ws:") {
    throw new Error("Base URL 必须使用 http(s):// 或 ws(s):// 协议");
  }

  const cleanPath = u.pathname.replace(/\/+$/, "");
  if (cleanPath === "" || cleanPath === "/") {
    u.pathname = "/v1/realtime";
  } else if (cleanPath === "/v1") {
    u.pathname = "/v1/realtime";
  } else {
    u.pathname = cleanPath;
  }

  const cleanModel = (model || "MiniCPM-o-5.5").trim();
  if (cleanModel && !u.searchParams.has("model")) {
    u.searchParams.set("model", cleanModel);
  }
  if (!u.searchParams.has("mode")) {
    u.searchParams.set("mode", mode);
  }
  return u.toString();
}

export class MiniCpmO55Adapter implements RealtimeProtocolAdapter {
  readonly providerId = "minicpm_o_5_5" as const;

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

  validateBeforeConnect(ctx: AdapterHostContext): string | null {
    const normalizedKey = normalizeApiKey(ctx.settings.realtimeApiKey);
    if (!normalizedKey) {
      return "请先在「设置 → 实时语音」填写 MiniCPM-o 5.5 API Key";
    }
    if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/.test(normalizedKey)) {
      return "API Key 包含无效字符（如空格或换行），请重新检查";
    }
    return null;
  }

  prepareConnect(ctx: AdapterHostContext): void {
    this.reset();
    this.mode = ctx.settings.sendScreenFramesToRealtime ? "omni" : "audio";
    if (ctx.settings.sendScreenFramesToRealtime) {
      this.ensureFallbackFrame();
    }
  }

  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig {
    this.mode = ctx.settings.sendScreenFramesToRealtime ? "omni" : "audio";
    const normalizedKey = normalizeApiKey(ctx.settings.realtimeApiKey);
    const url = buildMiniCpmO55WsUrl(
      ctx.settings.realtimeEndpoint || ctx.preset.endpoint,
      ctx.settings.realtimeModel || ctx.preset.defaultModel,
      this.mode
    );
    return {
      url,
      protocols: ["map.realtime", `map-api-key.${normalizedKey}`],
      sampleRate: ctx.preset.sampleRate,
    };
  }

  onSocketOpen(ctx: AdapterHostContext): void {
    // 显式开启 fc_duplex: true 以支持原生工具调用与外部事件注入
    ctx.sendJson({
      type: "session.init",
      payload: {
        fc_duplex: true,
        system: {
          segments: [{ kind: "text", text: CUA_SYSTEM_INSTRUCTIONS }],
          tools: buildMiniCpmO55Tools(),
        },
        generate_audio: true,
      },
    });
    ctx.reportConnectionState("connecting", "正在初始化 MiniCPM-o 5.5 FC 全双工会话...");
  }

  /** 固定 1 秒 Unit 打包（16,000 点 16kHz 单声道 Float32 LE PCM + omni 模式下 1 帧 640×360 JPEG） */
  onMicFloat32(ctx: AdapterHostContext, chunk: Float32Array): void {
    if (!this.sessionReady || !ctx.isSocketOpen()) return;
    this.rawChunks.push(chunk);
    this.rawCount += chunk.length;

    while (this.rawCount >= O55_INPUT_RATE) {
      const unitSamples = this.takeSamples(O55_INPUT_RATE);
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
      ctx.sendJson({ type: "input.append", input });
      this.unitIndex += 1;
    }
  }

  onSpeechStart(): void {
    // 原生全双工模型支持边说边听，由服务端自主决策 listen 打断，绝不主动发送 response.cancel 或清空播放器
  }

  onScreenFrame(_ctx: AdapterHostContext, frame: ScreenFrameMessage): void {
    if (this.mode === "omni") {
      this.updateFixedFrame(frame);
    }
  }

  onInjectContext(ctx: AdapterHostContext, text: string): void {
    if (!this.sessionReady) return;
    this.eventSeq += 1;
    ctx.sendJson({
      type: "input.standalone_event",
      event_id: `evt_${String(this.eventSeq).padStart(6, "0")}`,
      content: text,
    });
  }

  onServerMessage(ctx: AdapterHostContext, ev: Record<string, unknown>): void {
    const etype = String(ev.type || "");

    // 旧服务端可能先发 session.queue_done，按协议直接忽略
    if (etype === "session.queue_done") return;

    if (etype === "session.created") {
      this.sessionReady = true;
      this.unitIndex = 0;
      this.rawChunks = [];
      this.rawCount = 0;
      this.handledTools.clear();
      this.spokenBuf = "";
      ctx.setError(null);
      ctx.reportConnectionState(
        "connected",
        `已连接 MiniCPM-o 5.5（${this.mode === "omni" ? "音视频" : "纯音频"}全双工 · 请直接说话）`
      );
      return;
    }

    if (etype === "error") {
      const errObj = ev.error as { code?: string; message?: string } | undefined;
      const code = String(errObj?.code || ev.code || "error");
      const msg = String(errObj?.message || ev.message || "");
      const detail = `MiniCPM-o 5.5 错误 (${code})${msg ? `：${msg}` : ""}`;
      ctx.setError(detail);
      ctx.reportConnectionState("error", detail);
      return;
    }

    if (etype === "session.closed") {
      const reason = String(ev.reason || "closed");
      if (reason !== "client_closed") {
        const detail = `MiniCPM-o 5.5 会话已结束：${reason}`;
        ctx.setError(detail);
        ctx.reportConnectionState("error", detail);
      }
      return;
    }

    if (etype === "response.tool_call.done") {
      const id = String(ev.tool_call_id || "").trim();
      if (!id || this.handledTools.has(id)) return;
      this.handledTools.add(id);

      const errObj = ev.error as { code?: string; message?: string } | undefined;
      let content: string;
      if (errObj) {
        content = JSON.stringify({
          accepted: false,
          error: errObj.message || errObj.code || "tool_call_parse_failed",
        });
      } else {
        const call = (ev.call as { name?: string; arguments?: string | Record<string, unknown> }) || {};
        const result = ctx.executeTool(String(call.name || ""), call.arguments ?? {});
        content = JSON.stringify(result);
      }
      ctx.sendJson({
        type: "input.tool_result",
        tool_call_id: id,
        content,
      });
      return;
    }

    if (etype === "response.spoken.delta") {
      const steps = Array.isArray(ev.steps) ? (ev.steps as Array<{ kind?: string; text?: string }>) : [];
      const deltaText = steps
        .filter((s) => s?.kind === "text" && typeof s.text === "string")
        .map((s) => s.text)
        .join("");
      if (deltaText) {
        this.spokenBuf += deltaText;
        ctx.actions.onTranscript("assistant", this.spokenBuf);
      }
      if (typeof ev.audio === "string" && ev.audio) {
        try {
          const samples = decodeFloat32Base64(ev.audio);
          ctx.enqueueFloat32(samples, Number(ev.sample_rate) || 24000);
        } catch {
          // 忽略格式异常的音频帧
        }
      }
      return;
    }

    if (etype === "response.spoken.end") {
      const reason = String(ev.reason || "");
      if (reason === "turn_eos" && typeof ev.full_text === "string" && ev.full_text.trim()) {
        ctx.actions.onTranscript("assistant", ev.full_text.trim());
      }
      if (reason === "listen") {
        ctx.flushPlayer();
      }
      if (reason === "turn_eos" || reason === "listen") {
        this.spokenBuf = "";
      }
      return;
    }

    // 兼容普通双工（noFC）事件回退
    if (etype === "response.output.delta") {
      if (ev.kind === "text" && typeof ev.text === "string" && ev.text) {
        this.spokenBuf += ev.text;
        ctx.actions.onTranscript("assistant", this.spokenBuf);
      } else if (ev.kind === "audio" && typeof ev.audio === "string" && ev.audio) {
        try {
          const samples = decodeFloat32Base64(ev.audio);
          ctx.enqueueFloat32(samples, Number(ev.sample_rate) || 24000);
        } catch {
          // 忽略异常音频块
        }
      } else if (ev.kind === "listen") {
        this.spokenBuf = "";
      }
    }
  }

  shouldReportTaskEvent(): boolean {
    return true;
  }

  onSocketError(_ctx: AdapterHostContext, opened: boolean): string {
    return opened
      ? "MiniCPM-o 5.5 实时连接中断"
      : "MiniCPM-o 5.5 握手失败，请检查 Base URL、API Key 或账户积分余额";
  }

  onSocketClose(
    ctx: AdapterHostContext,
    ev: { code: number; reason?: string },
    opened: boolean
  ): { state: RealtimeSessionState; detail: string } {
    const err = ctx.getError();
    if (err) {
      return { state: "error", detail: err };
    }
    if (!opened && ev.code === 1006) {
      return {
        state: "error",
        detail: "MiniCPM-o 5.5 握手被拒绝：请检查 Base URL、API Key 权限及积分余额",
      };
    }
    return { state: "disconnected", detail: "Realtime 会话已断开" };
  }

  onBeforeClientClose(ctx: AdapterHostContext): void {
    if (ctx.isSocketOpen()) {
      ctx.sendJson({ type: "session.close" });
    }
  }

  reset(): void {
    this.sessionReady = false;
    this.unitIndex = 0;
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

  /** 生成固定 640×360 的深色占位 JPEG（避免首秒无画面触发 input_mode_error） */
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

  /** 将 Sidecar 推送的屏幕帧统一缩放到固定 640×360 JPEG（MiniCPM-o 5.5 要求整个会话分辨率固定） */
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
          const scale = Math.min(O55_FRAME_W / Math.max(1, img.width), O55_FRAME_H / Math.max(1, img.height));
          const dw = Math.round(img.width * scale);
          const dh = Math.round(img.height * scale);
          const dx = Math.floor((O55_FRAME_W - dw) / 2);
          const dy = Math.floor((O55_FRAME_H - dh) / 2);
          ctx.drawImage(img, dx, dy, dw, dh);
          const dataUrl = canvas.toDataURL("image/jpeg", 0.68);
          this.latestFrame = dataUrl.slice(dataUrl.indexOf(",") + 1);
        }
      } catch {
        // 忽略单帧缩放失败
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
