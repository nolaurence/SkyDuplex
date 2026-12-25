/**
 * 可插拔全双工实时语音前台引擎（ModelBest MiniCPM-o 5.5 + 云端 Realtime API + 本地全模态服务 + 本地流式 ASR 回退）
 *
 * 核心设计约束：
 * 1. 绝不阻塞语音主循环：所有 CUA 工具调用（run_cua / steer_cua / stop_cua / confirm_cua）
 *    立即返回 `{ accepted: true, taskId }`，后台由 Python Sidecar 异步执行并通过 task_event 回传。
 * 2. 屏幕上下文同步：接收 Python Sidecar 推送的 status.summary 与低频 screen_frame，
 *    按节奏注入前台语音模型，既避免“盲人传话”也避免碎嘴刷屏（借鉴 task-reporter 思路）。
 * 3. 支持打断（barge-in）：检测到用户开口时立刻 flush 语音外放缓冲区（原生全双工由模型自行切换 listen）。
 */

import type {
  AppSettings,
  RealtimeProviderId,
  ScreenFrameMessage,
  StatusMessage,
  TaskEventMessage,
} from "../../shared/protocol";
import {
  AecMicrophoneCapture,
  base64ToInt16,
  decodeFloat32Base64,
  encodeFloat32Base64,
  int16ToBase64,
  PcmAudioPlayer,
} from "../audio/aecMic";

export interface RealtimePreset {
  id: RealtimeProviderId;
  label: string;
  endpoint: string;
  defaultModel: string;
  sampleRate: number;
  supportsMultimodalFrame: boolean;
  supportsToolCalling: boolean;
  note: string;
}

export const REALTIME_PRESETS: Record<RealtimeProviderId, RealtimePreset> = {
  minicpm_o_5_5: {
    id: "minicpm_o_5_5",
    label: "ModelBest MiniCPM-o 5.5（云端原生全双工 · 推荐）",
    endpoint: "https://api.modelbest.cn/v1",
    defaultModel: "MiniCPM-o-5.5",
    sampleRate: 16000,
    supportsMultimodalFrame: true,
    supportsToolCalling: true,
    note: "只需填写 Base URL（国内 https://api.modelbest.cn/v1 或海外 https://api.modelbest.ai/v1）与 API Key 即可使用，原生支持全双工语音、屏幕画面流（omni）与 FC 工具调用。",
  },
  qwen_omni_realtime: {
    id: "qwen_omni_realtime",
    label: "阿里云百炼 Qwen-Omni-Realtime（国内）",
    endpoint: "wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
    defaultModel: "qwen-omni-turbo-realtime",
    sampleRate: 16000,
    supportsMultimodalFrame: true,
    supportsToolCalling: true,
    note: "支持全双工语音、低频画面流与异步 Tool Calling。",
  },
  glm_realtime: {
    id: "glm_realtime",
    label: "智谱 GLM-Realtime（国内）",
    endpoint: "wss://open.bigmodel.cn/api/paas/v4/realtime",
    defaultModel: "glm-realtime",
    sampleRate: 16000,
    supportsMultimodalFrame: true,
    supportsToolCalling: true,
    note: "支持音视频实时流与 Function Calling。",
  },
  openai_realtime: {
    id: "openai_realtime",
    label: "OpenAI GPT-Live / Realtime（海外）",
    endpoint: "wss://api.openai.com/v1/realtime",
    defaultModel: "gpt-4o-realtime-preview",
    sampleRate: 24000,
    supportsMultimodalFrame: true,
    supportsToolCalling: true,
    note: "原生 24kHz PCM16 全双工实时语音与 Tool Calling。",
  },
  gemini_live_1: {
    id: "gemini_live_1",
    label: "Google gemini-live-1（支持 Tool Calling）",
    endpoint:
      "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
    defaultModel: "gemini-live-2.5-flash-preview",
    sampleRate: 16000,
    supportsMultimodalFrame: true,
    supportsToolCalling: true,
    note: "使用支持 Tool Calling 的 Gemini Live 端点（避免 gemini-live-duplex-1）。",
  },
  local_omni: {
    id: "local_omni",
    label: "本地全双工语音（MiniCPM-o 4.5 · llama-omni-server）",
    endpoint: "ws://127.0.0.1:8790/v1/local-omni/ws",
    defaultModel: "minicpm-o-4.5",
    sampleRate: 16000,
    supportsMultimodalFrame: true,
    supportsToolCalling: true,
    note: "通过 Python Sidecar /v1/local-omni/ws 桥接本机 llama-omni-server（HTTP SSE 全双工音频 + 屏幕流）。",
  },
  local_asr_fallback: {
    id: "local_asr_fallback",
    label: "本地流式 ASR 回退（Python Silero VAD + SenseVoice）",
    endpoint: "ws://127.0.0.1:8790/v1/stream",
    defaultModel: "SenseVoiceSmall",
    sampleRate: 16000,
    supportsMultimodalFrame: false,
    supportsToolCalling: false,
    note: "零云端依赖离线语音指令直通 Python Sidecar。",
  },
};

const O55_INPUT_RATE = 16000;
const O55_FRAME_W = 640;
const O55_FRAME_H = 360;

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

const CUA_SYSTEM_INSTRUCTIONS = `你是 SkyDuplex 的全双工实时语音前台助手。
你的职责是与用户自然、简短地语音交流，并通过异步工具调度后台桌面操控大脑（Python Sidecar）：
- run_cua(intent, mode): 下发新桌面任务或快捷动作（仅纯滚动/撤回/回车/切窗等无坐标快捷键用 mode="fast"；点击输入框/按钮、填写表单、在某处输入文本一律用 mode="auto"）。调用会立即返回，绝不等待任务完成。
  * 如果用户说“点一下这个输入框，输入 xxx”，请合并为一个完整 intent（如 "点击该输入框并输入：xxx"），mode="auto"。
  * 如果刚点完输入框，用户紧接着说“输入 xxx / 打字 xxx”，直接调用 run_cua(intent="输入：xxx", mode="auto")，原样保留用户要输入的精确文本，不要改写。
- steer_cua(taskId, feedback): 任务执行中收到用户纠偏（如“不对，点左边那个”）时立即调用。
- stop_cua(reason): 用户喊“停/别动/取消”时立即急停。
- confirm_cua(confirmId, approved): 遇到高危操作待确认时，根据用户口头“确认/取消”立即审批。
播报原则：简短自然（每次 1 句话），收到后台关键节点事件时再轻声汇报，不碎嘴刷屏。`;

const OPENAI_STYLE_TOOLS = [
  {
    type: "function",
    name: "run_cua",
    description: "异步下发新的桌面操控任务给后台执行引擎（立即返回，不阻塞对话）",
    parameters: {
      type: "object",
      properties: {
        intent: { type: "string", description: "用户要执行的桌面操作意图（输入文本时务必原样保留要输入的文字）" },
        mode: {
          type: "string",
          enum: ["fast", "auto"],
          description: "仅纯快捷键/滚动/回车选 fast；任何点击界面元素或输入文本都选 auto",
        },
      },
      required: ["intent"],
    },
  },
  {
    type: "function",
    name: "steer_cua",
    description: "向正在执行的桌面任务注入实时纠偏或补充指令",
    parameters: {
      type: "object",
      properties: {
        taskId: { type: "string", description: "当前任务 ID" },
        feedback: { type: "string", description: "用户的纠偏意见" },
      },
      required: ["feedback"],
    },
  },
  {
    type: "function",
    name: "stop_cua",
    description: "立即急停当前后台桌面操作并清空动作队列",
    parameters: {
      type: "object",
      properties: {
        reason: { type: "string", description: "停止原因" },
      },
    },
  },
  {
    type: "function",
    name: "confirm_cua",
    description: "根据用户语音确认或拒绝挂起的高危操作",
    parameters: {
      type: "object",
      properties: {
        confirmId: { type: "string", description: "高危审批 ID" },
        approved: { type: "boolean", description: "是否批准执行" },
      },
      required: ["confirmId", "approved"],
    },
  },
];

export interface RealtimeBridgeActions {
  onDispatchIntent: (intent: string, mode: "fast" | "auto") => string;
  onSteerTask: (taskId: string, feedback: string) => void;
  onAbortTask: (reason: string) => void;
  onConfirmDecision: (confirmId: string, approved: boolean) => void;
  onTranscript: (role: "user" | "assistant", text: string) => void;
  onMicLevel: (level: number) => void;
  onConnectionState: (state: "disconnected" | "connecting" | "connected" | "error", detail?: string) => void;
}

export class RealtimeVoiceManager {
  private ws: WebSocket | null = null;
  private mic = new AecMicrophoneCapture();
  private player = new PcmAudioPlayer();
  private settings: AppSettings;
  private actions: RealtimeBridgeActions;
  private activeTaskId: string | null = null;
  private pendingConfirmId: string | null = null;
  private lastReportMs = 0;
  private lastSummary = "";
  private lastErrorMsg: string | null = null;
  private active = false;

  // MiniCPM-o 5.5 FC Duplex state (1s 16kHz Float32 LE PCM units + fixed 640x360 JPEG frame)
  private o55SessionReady = false;
  private o55Mode: "audio" | "omni" = "omni";
  private o55UnitIndex = 0;
  private o55EventSeq = 0;
  private o55RawChunks: Float32Array[] = [];
  private o55RawCount = 0;
  private o55HandledTools = new Set<string>();
  private o55SpokenBuf = "";
  private o55LatestFrame = "";
  private o55FallbackFrame = "";
  private o55Canvas: HTMLCanvasElement | null = null;
  private o55Resizing = false;

  constructor(settings: AppSettings, actions: RealtimeBridgeActions) {
    this.settings = settings;
    this.actions = actions;
  }

  updateSettings(settings: AppSettings): void {
    const providerChanged =
      settings.realtimeProvider !== this.settings.realtimeProvider ||
      settings.realtimeEndpoint !== this.settings.realtimeEndpoint ||
      settings.realtimeModel !== this.settings.realtimeModel ||
      settings.realtimeApiKey !== this.settings.realtimeApiKey ||
      (settings.realtimeProvider === "minicpm_o_5_5" &&
        settings.sendScreenFramesToRealtime !== this.settings.sendScreenFramesToRealtime);
    this.settings = settings;
    if (this.active && providerChanged) {
      void this.restart();
    }
  }

  setPendingConfirm(confirmId: string | null): void {
    this.pendingConfirmId = confirmId;
  }

  get isActive(): boolean {
    return this.active;
  }

  async start(): Promise<void> {
    if (this.active) return;
    this.active = true;
    this.lastErrorMsg = null;
    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;
    this.actions.onConnectionState("connecting", `正在连接 ${preset.label}...`);

    if (this.settings.realtimeProvider === "local_asr_fallback") {
      await this.startLocalAsrFallback();
      return;
    }

    await this.startRealtimeSocket(preset);
  }

  stop(): void {
    this.active = false;
    this.mic.stop();
    this.player.flush();
    this.cancelLocalTts();
    this.resetO55State();
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      try {
        if (this.settings.realtimeProvider === "minicpm_o_5_5" && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "session.close" }));
        }
        ws.close(1000, "client_close");
      } catch {
        // ignore
      }
    }
    this.actions.onConnectionState("disconnected", "语音未开启");
  }

  async restart(): Promise<void> {
    this.stop();
    await this.start();
  }

  private resetO55State(): void {
    this.o55SessionReady = false;
    this.o55UnitIndex = 0;
    this.o55RawChunks = [];
    this.o55RawCount = 0;
    this.o55HandledTools.clear();
    this.o55SpokenBuf = "";
    this.o55LatestFrame = "";
  }

  /** 生成固定 640×360 的深色占位 JPEG（避免首秒无画面触发 input_mode_error） */
  private ensureO55FallbackFrame(): string {
    if (this.o55FallbackFrame) return this.o55FallbackFrame;
    if (typeof document === "undefined") return "";
    const canvas = this.o55Canvas || document.createElement("canvas");
    this.o55Canvas = canvas;
    canvas.width = O55_FRAME_W;
    canvas.height = O55_FRAME_H;
    const ctx = canvas.getContext("2d", { alpha: false });
    if (ctx) {
      ctx.fillStyle = "#151820";
      ctx.fillRect(0, 0, O55_FRAME_W, O55_FRAME_H);
      const dataUrl = canvas.toDataURL("image/jpeg", 0.65);
      this.o55FallbackFrame = dataUrl.slice(dataUrl.indexOf(",") + 1);
    }
    return this.o55FallbackFrame;
  }

  /** 将 Sidecar 推送的屏幕帧统一缩放到固定 640×360 JPEG（MiniCPM-o 5.5 要求整个会话分辨率固定） */
  private updateO55FixedFrame(frame: ScreenFrameMessage): void {
    if (typeof document === "undefined" || typeof Image === "undefined" || this.o55Resizing) {
      return;
    }
    const rawData = frame.data.includes(",") ? frame.data : `data:${frame.mimeType || "image/jpeg"};base64,${frame.data}`;
    this.o55Resizing = true;
    const img = new Image();
    img.onload = () => {
      try {
        const canvas = this.o55Canvas || document.createElement("canvas");
        this.o55Canvas = canvas;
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
          this.o55LatestFrame = dataUrl.slice(dataUrl.indexOf(",") + 1);
        }
      } catch {
        // ignore resize errors
      } finally {
        this.o55Resizing = false;
      }
    };
    img.onerror = () => {
      this.o55Resizing = false;
    };
    img.src = rawData;
  }

  /** 将 Python Sidecar 推送的精简状态同步给前台语音模型（避免“盲人传话”） */
  notifySidecarStatus(msg: StatusMessage): void {
    if (msg.taskId) this.activeTaskId = msg.taskId;
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    if (msg.summary === this.lastSummary) return;
    this.lastSummary = msg.summary;

    const now = Date.now();
    // 节流：常规状态最多每 2.5s 静默同步一次上下文（不主动触发播报）
    if (now - this.lastReportMs < 2500 && msg.state !== "waiting_confirm" && msg.state !== "error") {
      return;
    }
    this.lastReportMs = now;
    const contextText = `[后台桌面状态] state=${msg.state} app=${msg.activeApp || "unknown"} summary=${msg.summary}`;
    this.injectContextNote(contextText, msg.state === "waiting_confirm");
  }

  /** 本地 TTS 兜底播报（用于 local_omni / local_asr_fallback 回传后台 VLM 的 `say` 查询结果） */
  private speakLocalTts(text: string): void {
    const clean = (text || "").trim();
    if (!clean || typeof window === "undefined" || !("speechSynthesis" in window)) return;
    try {
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(clean);
      utter.lang = /[\u4e00-\u9fff]/.test(clean) ? "zh-CN" : "en-US";
      utter.rate = 1.08;
      window.speechSynthesis.speak(utter);
    } catch {
      // ignore speechSynthesis failure on headless environments
    }
  }

  private cancelLocalTts(): void {
    if (typeof window === "undefined" || !("speechSynthesis" in window)) return;
    try {
      window.speechSynthesis.cancel();
    } catch {
      // ignore
    }
  }

  /** 借鉴 task-reporter：仅在关键节点（完成/失败/急停）触发简短语音播报 */
  notifyTaskEvent(ev: TaskEventMessage): void {
    const kind = ev.event || ev.eventType;
    if (kind === "started") {
      this.activeTaskId = ev.taskId;
      return;
    }
    if (kind === "completed" || kind === "aborted" || kind === "failed") {
      if (this.activeTaskId === ev.taskId) this.activeTaskId = null;
      const replyText = (ev.reply || "").trim();
      const p = this.settings.realtimeProvider;
      if (replyText && (p === "local_omni" || p === "local_asr_fallback")) {
        // 本地全双工/本地 ASR 模式下，后台 VLM 的 `say` 回答无法通过云端事件回注，
        // 直接用系统 TTS 播报并同步到字幕，避免“查完屏幕结果却一言不发”。
        this.actions.onTranscript("assistant", replyText);
        if (this.active) {
          this.speakLocalTts(replyText);
        }
        return;
      }
      if (replyText) {
        this.injectContextNote(`[后台回答，请简短口头转达给用户] ${replyText}`, true);
      } else {
        this.injectContextNote(`[任务节点:${kind}] ${ev.message}`, true);
      }
    }
  }

  /** 转发 Python Sidecar 捕获的低频（~1 FPS）屏幕帧给多模态 Realtime API */
  forwardScreenFrame(frame: ScreenFrameMessage): void {
    if (!this.active || !this.settings.sendScreenFramesToRealtime) return;
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    const provider = this.settings.realtimeProvider;

    if (provider === "minicpm_o_5_5") {
      if (this.o55Mode === "omni") {
        this.updateO55FixedFrame(frame);
      }
      return;
    }

    if (provider === "gemini_live_1") {
      this.sendJson({
        realtimeInput: {
          video: { mimeType: frame.mimeType || "image/jpeg", data: frame.data },
        },
      });
    } else if (provider === "qwen_omni_realtime" || provider === "glm_realtime" || provider === "local_omni") {
      this.sendJson({
        type: "input_image_buffer.append",
        image: frame.data,
      });
    } else if (provider === "openai_realtime") {
      this.sendJson({
        type: "conversation.item.create",
        item: {
          type: "message",
          role: "user",
          content: [{ type: "input_image", image_url: `data:${frame.mimeType};base64,${frame.data}` }],
        },
      });
    }
  }

  private sendJson(obj: Record<string, unknown>): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(obj));
    }
  }

  private injectContextNote(text: string, speakNow: boolean): void {
    const p = this.settings.realtimeProvider;
    if (p === "local_asr_fallback" || p === "local_omni") return;

    if (p === "minicpm_o_5_5") {
      if (!this.o55SessionReady) return;
      this.o55EventSeq += 1;
      this.sendJson({
        type: "input.standalone_event",
        event_id: `evt_${String(this.o55EventSeq).padStart(6, "0")}`,
        content: text,
      });
      return;
    }

    if (p === "gemini_live_1") {
      this.sendJson({
        clientContent: {
          turns: [{ role: "user", parts: [{ text }] }],
          turnComplete: speakNow,
        },
      });
      return;
    }

    this.sendJson({
      type: "conversation.item.create",
      item: {
        type: "message",
        role: "user",
        content: [{ type: "input_text", text }],
      },
    });
    if (speakNow) {
      this.sendJson({ type: "response.create" });
    }
  }

  private async startLocalAsrFallback(): Promise<void> {
    const wsUrl = this.settings.sidecarUrl.replace(/^http/i, "ws") + "/v1/stream";
    const ws = new WebSocket(wsUrl);
    this.ws = ws;
    ws.onopen = async () => {
      this.actions.onConnectionState("connected", "已连接本地流式 ASR (Silero + SenseVoice)");
      await this.mic.start(
        16000,
        {
          onPcmChunk: (pcm16) => {
            if (ws.readyState === WebSocket.OPEN) {
              ws.send(pcm16.buffer.slice(pcm16.byteOffset, pcm16.byteOffset + pcm16.byteLength));
            }
          },
          onLevel: (lvl) => this.actions.onMicLevel(lvl),
          onSpeechStart: () => this.player.flush(),
          onError: (err) => this.actions.onConnectionState("error", `麦克风启动失败：${err}`),
        },
        { sidecarUrl: this.settings.sidecarUrl }
      );
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(String(ev.data)) as { type?: string; data?: { text?: string } };
        if (msg.type === "asr.final" && msg.data?.text) {
          this.actions.onTranscript("user", msg.data.text);
        }
      } catch {
        // ignore
      }
    };
    ws.onclose = () => {
      this.mic.stop();
      if (this.active) {
        this.actions.onConnectionState("disconnected", "本地 ASR 连接已断开");
        this.active = false;
      }
    };
  }

  private buildWsUrl(preset: RealtimePreset): string {
    const provider = this.settings.realtimeProvider;
    if (provider === "local_omni") {
      return this.settings.localOmniEndpoint || preset.endpoint;
    }
    if (provider === "minicpm_o_5_5") {
      this.o55Mode = this.settings.sendScreenFramesToRealtime ? "omni" : "audio";
      return buildMiniCpmO55WsUrl(
        this.settings.realtimeEndpoint || preset.endpoint,
        this.settings.realtimeModel || preset.defaultModel,
        this.o55Mode
      );
    }

    const base = (this.settings.realtimeEndpoint || preset.endpoint).trim();
    const model = (this.settings.realtimeModel || preset.defaultModel).trim();
    const key = (this.settings.realtimeApiKey || "").trim();

    const u = new URL(base);
    if (provider === "gemini_live_1") {
      if (key && !u.searchParams.has("key")) u.searchParams.set("key", key);
      return u.toString();
    }
    if (model && !u.searchParams.has("model")) u.searchParams.set("model", model);
    if (key && !u.searchParams.has("api_key") && provider !== "openai_realtime") {
      u.searchParams.set("api_key", key);
    }
    return u.toString();
  }

  private async startRealtimeSocket(preset: RealtimePreset): Promise<void> {
    const provider = this.settings.realtimeProvider;
    const normalizedKey = (this.settings.realtimeApiKey || "").trim().replace(/^Bearer\s+/i, "");

    if (provider === "minicpm_o_5_5") {
      if (!normalizedKey) {
        this.lastErrorMsg = "请先在「设置 → 实时语音」填写 MiniCPM-o 5.5 API Key";
        this.actions.onConnectionState("error", this.lastErrorMsg);
        this.active = false;
        return;
      }
      if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/.test(normalizedKey)) {
        this.lastErrorMsg = "API Key 包含无效字符（如空格或换行），请重新检查";
        this.actions.onConnectionState("error", this.lastErrorMsg);
        this.active = false;
        return;
      }
      this.resetO55State();
      if (this.settings.sendScreenFramesToRealtime) {
        this.ensureO55FallbackFrame();
      }
    }

    let url: string;
    try {
      url = this.buildWsUrl(preset);
    } catch (err) {
      this.actions.onConnectionState("error", `Realtime 地址无效：${String(err)}`);
      this.active = false;
      return;
    }

    const protocols: string[] = [];
    if (provider === "minicpm_o_5_5") {
      protocols.push("map.realtime", `map-api-key.${normalizedKey}`);
    } else if (provider === "openai_realtime" && normalizedKey) {
      protocols.push("realtime", `openai-insecure-api-key.${normalizedKey}`, "openai-beta.realtime-v1");
    }

    const ws = protocols.length > 0 ? new WebSocket(url, protocols) : new WebSocket(url);
    this.ws = ws;
    let opened = false;

    ws.onopen = async () => {
      opened = true;
      this.sendSessionHandshake(preset);
      if (provider === "local_omni") {
        this.actions.onConnectionState("connecting", "正在初始化本地全双工引擎（加载音视频与 TTS）...");
      } else if (provider === "minicpm_o_5_5") {
        this.actions.onConnectionState("connecting", "正在初始化 MiniCPM-o 5.5 FC 全双工会话...");
      } else {
        this.actions.onConnectionState("connected", `已连接 ${preset.label}（AEC 已开启）`);
      }

      await this.mic.start(
        preset.sampleRate,
        {
          onPcmChunk: (pcm16) => {
            if (provider !== "minicpm_o_5_5") {
              this.pushMicChunk(pcm16);
            }
          },
          onFloat32Chunk: (pcmF32) => {
            if (provider === "minicpm_o_5_5") {
              this.pushO55Float32Chunk(pcmF32);
            }
          },
          onLevel: (lvl) => this.actions.onMicLevel(lvl),
          onSpeechStart: () => {
            this.cancelLocalTts();
            // Native full-duplex models (MiniCPM-o 4.5 / 5.5) natively listen while speaking;
            // NEVER send `response.cancel` on speech start.
            if (provider !== "local_omni" && provider !== "minicpm_o_5_5") {
              this.player.flush();
            }
            if (provider !== "gemini_live_1" && provider !== "local_omni" && provider !== "minicpm_o_5_5") {
              this.sendJson({ type: "response.cancel" });
            }
          },
          onError: (err) => {
            this.lastErrorMsg = `麦克风启动失败：${err}`;
            this.actions.onConnectionState("error", this.lastErrorMsg);
          },
        },
        { sidecarUrl: this.settings.sidecarUrl }
      );
    };

    ws.onmessage = (ev) => {
      try {
        const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
        this.handleRealtimeEvent(parsed);
      } catch {
        // ignore non-json frame
      }
    };

    ws.onerror = () => {
      this.lastErrorMsg =
        provider === "minicpm_o_5_5"
          ? opened
            ? "MiniCPM-o 5.5 实时连接中断"
            : "MiniCPM-o 5.5 握手失败，请检查 Base URL、API Key 或账户积分余额"
          : `连接 ${preset.label} 失败，请检查 API Key、网络或本地模型服务`;
      this.actions.onConnectionState("error", this.lastErrorMsg);
    };

    ws.onclose = (ev) => {
      this.mic.stop();
      this.player.flush();
      this.resetO55State();
      if (this.active) {
        if (this.lastErrorMsg) {
          this.actions.onConnectionState("error", this.lastErrorMsg);
        } else if (provider === "minicpm_o_5_5" && !opened && ev.code === 1006) {
          this.actions.onConnectionState(
            "error",
            "MiniCPM-o 5.5 握手被拒绝：请检查 Base URL、API Key 权限及积分余额"
          );
        } else {
          this.actions.onConnectionState("disconnected", "Realtime 会话已断开");
        }
        this.active = false;
      }
    };
  }

  private sendSessionHandshake(preset: RealtimePreset): void {
    const provider = this.settings.realtimeProvider;
    if (provider === "minicpm_o_5_5") {
      // ModelBest MiniCPM-o 5.5 FC 全双工初始化（显式开启 fc_duplex: true 以支持原生工具调用与外部事件）
      this.sendJson({
        type: "session.init",
        payload: {
          fc_duplex: true,
          system: {
            segments: [{ kind: "text", text: CUA_SYSTEM_INSTRUCTIONS }],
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
      });
      return;
    }

    if (provider === "local_omni") {
      this.sendJson({
        type: "session.init",
        payload: { mode: "full_duplex", use_tts: true, system_prompt: CUA_SYSTEM_INSTRUCTIONS },
      });
      return;
    }
    if (provider === "gemini_live_1") {
      const model = this.settings.realtimeModel || preset.defaultModel;
      this.sendJson({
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
              functionDeclarations: OPENAI_STYLE_TOOLS.map((t) => ({
                name: t.name,
                description: t.description,
                parameters: t.parameters,
              })),
            },
          ],
        },
      });
      return;
    }

    // OpenAI Realtime / 阿里云百炼 Qwen-Omni-Realtime / 智谱 GLM-Realtime 兼容握手
    this.sendJson({
      type: "session.update",
      session: {
        modalities: ["text", "audio"],
        voice: this.settings.realtimeVoice || "Cherry",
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
  }

  /** MiniCPM-o 5.5 固定 1 秒 Unit 打包（16,000 点 16kHz 单声道 Float32 LE PCM + omni 模式下 1 帧 640×360 JPEG） */
  private pushO55Float32Chunk(chunk: Float32Array): void {
    if (!this.o55SessionReady || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.o55RawChunks.push(chunk);
    this.o55RawCount += chunk.length;

    while (this.o55RawCount >= O55_INPUT_RATE) {
      const unitSamples = this.takeO55Samples(O55_INPUT_RATE);
      const input: Record<string, unknown> = {
        input_id: `unit_${String(this.o55UnitIndex).padStart(6, "0")}`,
        audio_base64: encodeFloat32Base64(unitSamples),
      };
      if (this.o55Mode === "omni") {
        const frame = this.o55LatestFrame || this.ensureO55FallbackFrame();
        if (frame) {
          input.video_frames = [frame];
        }
      }
      this.sendJson({ type: "input.append", input });
      this.o55UnitIndex += 1;
    }
  }

  private takeO55Samples(count: number): Float32Array {
    const out = new Float32Array(count);
    let offset = 0;
    while (offset < count && this.o55RawChunks.length > 0) {
      const head = this.o55RawChunks[0];
      const need = count - offset;
      if (head.length <= need) {
        out.set(head, offset);
        offset += head.length;
        this.o55RawChunks.shift();
      } else {
        out.set(head.subarray(0, need), offset);
        this.o55RawChunks[0] = head.subarray(need);
        offset += need;
      }
    }
    this.o55RawCount = Math.max(0, this.o55RawCount - count);
    return out;
  }

  private pushMicChunk(pcm16: Int16Array): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    const provider = this.settings.realtimeProvider;
    const b64 = int16ToBase64(pcm16);

    if (provider === "gemini_live_1") {
      this.sendJson({
        realtimeInput: {
          audio: { mimeType: "audio/pcm;rate=16000", data: b64 },
        },
      });
    } else if (provider === "local_omni") {
      this.sendJson({
        type: "input_audio_buffer.append",
        audio: b64,
        sample_rate: 16000,
      });
    } else {
      this.sendJson({
        type: "input_audio_buffer.append",
        audio: b64,
      });
    }
  }

  /** 非阻塞执行前台模型发起的 CUA 工具调用，立即返回接受回执 */
  private executeNonBlockingTool(name: string, argsRaw: string | Record<string, unknown>): Record<string, unknown> {
    let args: Record<string, unknown> = {};
    if (typeof argsRaw === "string") {
      try {
        args = JSON.parse(argsRaw) as Record<string, unknown>;
      } catch {
        args = {};
      }
    } else if (argsRaw && typeof argsRaw === "object") {
      args = argsRaw;
    }

    if (name === "run_cua") {
      const intent = String(args.intent || "").trim();
      const mode = args.mode === "fast" ? "fast" : "auto";
      if (!intent) return { accepted: false, error: "empty_intent" };
      const taskId = this.actions.onDispatchIntent(intent, mode);
      this.activeTaskId = taskId;
      return { accepted: true, async: true, taskId, message: "任务已异步提交给后台执行引擎" };
    }

    if (name === "steer_cua") {
      const feedback = String(args.feedback || "").trim();
      const tid = String(args.taskId || this.activeTaskId || "");
      if (feedback) {
        if (tid) {
          this.actions.onSteerTask(tid, feedback);
        } else {
          const newTid = this.actions.onDispatchIntent(feedback, "auto");
          this.activeTaskId = newTid;
          return { accepted: true, async: true, taskId: newTid, message: "已作为新桌面指令提交给后台执行引擎" };
        }
      }
      return { accepted: true, taskId: tid, message: "纠偏指令已实时注入后台任务" };
    }

    if (name === "stop_cua") {
      const reason = String(args.reason || "voice_stop");
      this.cancelLocalTts();
      this.actions.onAbortTask(reason);
      return { accepted: true, message: "已立即下发急停信号" };
    }

    if (name === "confirm_cua") {
      const confirmId = String(args.confirmId || this.pendingConfirmId || "");
      const approved = Boolean(args.approved);
      if (confirmId) {
        this.actions.onConfirmDecision(confirmId, approved);
        this.pendingConfirmId = null;
        return { accepted: true, confirmId, approved };
      }
      return { accepted: false, error: "no_pending_confirm" };
    }

    return { accepted: false, error: `unknown_tool:${name}` };
  }

  private handleMiniCpmO55Event(ev: Record<string, unknown>): void {
    const etype = String(ev.type || "");

    // 旧服务端可能先发 session.queue_done，按文档直接忽略
    if (etype === "session.queue_done") return;

    if (etype === "session.created") {
      this.o55SessionReady = true;
      this.o55UnitIndex = 0;
      this.o55RawChunks = [];
      this.o55RawCount = 0;
      this.o55HandledTools.clear();
      this.o55SpokenBuf = "";
      this.lastErrorMsg = null;
      this.actions.onConnectionState(
        "connected",
        `已连接 MiniCPM-o 5.5（${this.o55Mode === "omni" ? "音视频" : "纯音频"}全双工 · 请直接说话）`
      );
      return;
    }

    if (etype === "error") {
      const errObj = ev.error as { code?: string; message?: string } | undefined;
      const code = String(errObj?.code || ev.code || "error");
      const msg = String(errObj?.message || ev.message || "");
      this.lastErrorMsg = `MiniCPM-o 5.5 错误 (${code})${msg ? `：${msg}` : ""}`;
      this.actions.onConnectionState("error", this.lastErrorMsg);
      return;
    }

    if (etype === "session.closed") {
      const reason = String(ev.reason || "closed");
      if (reason !== "client_closed") {
        this.lastErrorMsg = `MiniCPM-o 5.5 会话已结束：${reason}`;
        this.actions.onConnectionState("error", this.lastErrorMsg);
      }
      return;
    }

    if (etype === "response.tool_call.done") {
      const id = String(ev.tool_call_id || "").trim();
      if (!id || this.o55HandledTools.has(id)) return;
      this.o55HandledTools.add(id);

      const errObj = ev.error as { code?: string; message?: string } | undefined;
      let content: string;
      if (errObj) {
        content = JSON.stringify({
          accepted: false,
          error: errObj.message || errObj.code || "tool_call_parse_failed",
        });
      } else {
        const call = (ev.call as { name?: string; arguments?: string | Record<string, unknown> }) || {};
        const result = this.executeNonBlockingTool(String(call.name || ""), call.arguments ?? {});
        content = JSON.stringify(result);
      }
      this.sendJson({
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
        this.o55SpokenBuf += deltaText;
        this.actions.onTranscript("assistant", this.o55SpokenBuf);
      }
      if (typeof ev.audio === "string" && ev.audio) {
        try {
          const samples = decodeFloat32Base64(ev.audio);
          this.player.enqueueFloat32(samples, Number(ev.sample_rate) || 24000);
        } catch {
          // ignore malformed audio frame
        }
      }
      return;
    }

    if (etype === "response.spoken.end") {
      const reason = String(ev.reason || "");
      if (reason === "turn_eos" && typeof ev.full_text === "string" && ev.full_text.trim()) {
        this.actions.onTranscript("assistant", ev.full_text.trim());
      }
      if (reason === "listen") {
        this.player.flush();
      }
      if (reason === "turn_eos" || reason === "listen") {
        this.o55SpokenBuf = "";
      }
      return;
    }

    // 兼容普通双工（noFC）事件回退
    if (etype === "response.output.delta") {
      if (ev.kind === "text" && typeof ev.text === "string" && ev.text) {
        this.o55SpokenBuf += ev.text;
        this.actions.onTranscript("assistant", this.o55SpokenBuf);
      } else if (ev.kind === "audio" && typeof ev.audio === "string" && ev.audio) {
        try {
          const samples = decodeFloat32Base64(ev.audio);
          this.player.enqueueFloat32(samples, Number(ev.sample_rate) || 24000);
        } catch {
          // ignore
        }
      } else if (ev.kind === "listen") {
        this.o55SpokenBuf = "";
      }
    }
  }

  private handleRealtimeEvent(ev: Record<string, unknown>): void {
    const provider = this.settings.realtimeProvider;

    // 0. ModelBest MiniCPM-o 5.5 FC Duplex
    if (provider === "minicpm_o_5_5") {
      this.handleMiniCpmO55Event(ev);
      return;
    }

    // 1. Google Gemini Live BidiGenerateContent
    if (provider === "gemini_live_1") {
      const toolCall = ev.toolCall as { functionCalls?: Array<{ id?: string; name: string; args?: Record<string, unknown> }> } | undefined;
      if (toolCall?.functionCalls) {
        const responses = toolCall.functionCalls.map((fc) => ({
          id: fc.id,
          name: fc.name,
          response: this.executeNonBlockingTool(fc.name, fc.args || {}),
        }));
        this.sendJson({ toolResponse: { functionResponses: responses } });
        return;
      }

      const sc = ev.serverContent as Record<string, unknown> | undefined;
      if (!sc) return;
      if (sc.interrupted) {
        this.player.flush();
        return;
      }
      const mt = sc.modelTurn as { parts?: Array<{ text?: string; inlineData?: { mimeType?: string; data?: string } }> } | undefined;
      for (const part of mt?.parts || []) {
        if (part.text) this.actions.onTranscript("assistant", part.text);
        if (part.inlineData?.data && part.inlineData.mimeType?.includes("audio/pcm")) {
          this.player.enqueuePcm16(base64ToInt16(part.inlineData.data), 24000);
        }
      }
      return;
    }

    // 2. Local MiniCPM-o 4.5 full-duplex bridge (`/v1/local-omni/ws` <-> `llama-omni-server`)
    if (provider === "local_omni") {
      const etype = String(ev.type || "");
      if (etype === "error") {
        this.lastErrorMsg = String(ev.message || "本地全双工引擎未就绪");
        this.actions.onConnectionState("error", this.lastErrorMsg);
        return;
      }
      if (etype === "session.loading") {
        const pct = typeof ev.progress === "number" ? Math.round(Math.max(0, Math.min(1, ev.progress)) * 100) : null;
        const stage = String(ev.stage || "正在加载本地全双工模型到显存...");
        this.actions.onConnectionState("connecting", pct !== null ? `${stage} (${pct}%)` : stage);
        return;
      }
      if (etype === "session.created") {
        this.lastErrorMsg = null;
        const aecNote =
          this.mic.activeBackend === "windows_system_aec"
            ? "系统级回声消除已开启 · 请直接说话"
            : "请直接说话";
        this.actions.onConnectionState("connected", `本地全双工已就绪（MiniCPM-o 4.5 · ${aecNote}）`);
        return;
      }
      if (etype === "user_transcript" && typeof ev.text === "string" && ev.text.trim()) {
        this.actions.onTranscript("user", ev.text.trim());
        return;
      }
      if (etype === "tool_call" && typeof ev.name === "string") {
        this.executeNonBlockingTool(ev.name, (ev.arguments as Record<string, unknown>) || {});
        return;
      }
      if ((etype === "response.output.delta" || etype === "response.done") && typeof ev.text === "string" && ev.text.trim()) {
        this.actions.onTranscript("assistant", ev.text.trim());
      }
      if (typeof ev.audio === "string" && ev.audio) {
        this.player.enqueuePcm16(base64ToInt16(ev.audio), 24000);
      }
      return;
    }

    // 3. OpenAI Realtime / Qwen-Omni-Realtime / GLM-Realtime
    const etype = String(ev.type || "");
    if (etype === "input_audio_buffer.speech_started") {
      this.player.flush();
    } else if (etype === "conversation.item.input_audio_transcription.completed" && typeof ev.transcript === "string") {
      this.actions.onTranscript("user", ev.transcript);
    } else if ((etype === "response.audio.delta" || etype === "response.output_audio.delta") && typeof ev.delta === "string") {
      this.player.enqueuePcm16(base64ToInt16(ev.delta), 24000);
    } else if ((etype === "response.audio_transcript.delta" || etype === "response.text.delta") && typeof ev.delta === "string") {
      this.actions.onTranscript("assistant", ev.delta);
    } else if (etype === "response.function_call_arguments.done") {
      const callId = String(ev.call_id || "");
      const name = String(ev.name || "");
      const args = String(ev.arguments || "{}");
      const output = this.executeNonBlockingTool(name, args);
      this.sendJson({
        type: "conversation.item.create",
        item: {
          type: "function_call_output",
          call_id: callId,
          output: JSON.stringify(output),
        },
      });
      this.sendJson({ type: "response.create" });
    }
  }
}
