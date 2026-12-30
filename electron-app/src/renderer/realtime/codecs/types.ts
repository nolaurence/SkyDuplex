/**
 * Unified foreground real-time voice/omni wire protocol types (`WireCodec`).
 *
 * Isolates provider-specific WebSocket framing (MiniCPM-o 5.5, OpenAI Realtime,
 * Qwen-Omni-Realtime, GLM-Realtime, Gemini Live, Local Omni) from business orchestration,
 * keeping `taskId` strictly decoupled from transient voice-model `callId`.
 */

import type { AppSettings, RealtimeProviderId, ScreenFrameMessage } from "../../../shared/protocol";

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
    label: "本地全双工语音（MiniCPM-o 5.5 / 4.5 · llama-omni-server）",
    endpoint: "ws://127.0.0.1:8790/v1/local-omni/ws",
    defaultModel: "minicpm-o-5.5",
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

export const CUA_SYSTEM_INSTRUCTIONS = `你是 SkyDuplex 的全双工实时语音前台助手。
你的职责是与用户自然、简短地语音交流，并通过异步工具调度后台桌面操控大脑（Python Sidecar）：
- run_cua(intent, mode): 下发新桌面任务或快捷动作（仅纯滚动/撤回/回车/切窗等无坐标快捷键用 mode="fast"；点击输入框/按钮、填写表单、在某处输入文本一律用 mode="auto"）。调用会立即返回，绝不等待任务完成。
  * 如果用户说“点一下这个输入框，输入 xxx”，请合并为一个完整 intent（如 "点击该输入框并输入：xxx"），mode="auto"。
  * 如果刚点完输入框，用户紧接着说“输入 xxx / 打字 xxx”，直接调用 run_cua(intent="输入：xxx", mode="auto")，原样保留用户要输入的精确文本，不要改写。
- delegate_task(message, kind, agent, server, tool, arguments): 统一异步委派入口；支持桌面操控（kind="cua"）、本地编程智能体（kind="coding", agent="claude|codex|opencode"），或直接调用已注册 MCP 工具（kind="mcp", server, tool, arguments）。
- steer_cua(taskId, feedback): 任务执行中收到用户纠偏（如“不对，点左边那个”）时立即调用。
- stop_cua(reason): 用户喊“停/别动/取消”时立即急停。
- confirm_cua(confirmId, approved, decision): 遇到高危操作待确认时，根据用户口头“确认/本会话都允许/取消”立即审批。
播报原则：简短自然（每次 1 句话），收到后台关键节点事件时再轻声汇报，不碎嘴刷屏。`;

export const OPENAI_STYLE_TOOLS = [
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
    name: "delegate_task",
    description: "统一异步任务委派入口（支持桌面操控 cua、本地编程智能体 coding 或已注册 MCP 工具 mcp）",
    parameters: {
      type: "object",
      properties: {
        message: { type: "string", description: "任务说明或跟进内容" },
        kind: { type: "string", enum: ["cua", "coding", "mcp"], description: "任务类型，默认 cua" },
        agent: { type: "string", description: "当 kind=coding 时指定代理（claude / codex / opencode）；当 kind=mcp 时可传 server.tool" },
        server: { type: "string", description: "当 kind=mcp 时指定 MCP 服务器名称" },
        tool: { type: "string", description: "当 kind=mcp 时指定 MCP 工具名称" },
        arguments: { type: "object", description: "当 kind=mcp 时传给工具的 JSON 参数" },
      },
      required: ["message"],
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
        decision: {
          type: "string",
          enum: ["allow_once", "allow_session", "deny"],
          description: "审批粒度：allow_once（本次允许）/ allow_session（本会话允许此类）/ deny（拒绝）",
        },
      },
      required: ["confirmId", "approved"],
    },
  },
];

export type WireLifecycleEvent =
  | { type: "session.created"; detail?: string }
  | { type: "session.loading"; stage: string; progress?: number | null }
  | { type: "session.queue"; phase: "queued" | "update" | "done"; position?: number; estimatedWaitS?: number }
  | { type: "session.usage"; seconds?: number; contextUsageRatio?: number }
  | { type: "session.closed"; reason: string; fatal?: boolean }
  | { type: "error"; code?: string; message: string };

export type WireInboundEvent =
  | { kind: "lifecycle"; event: WireLifecycleEvent }
  | { kind: "transcript"; role: "user" | "assistant"; text: string; isFinal?: boolean }
  | { kind: "audio"; format: "pcm16" | "float32"; base64: string; sampleRate: number }
  | { kind: "tool_call"; callId: string; name: string; args: string | Record<string, unknown>; parseError?: string }
  | { kind: "interrupt" };

export interface WireConnectionSpec {
  url: string;
  protocols: string[];
}

export interface WireCodec {
  readonly provider: RealtimeProviderId;
  readonly supportsNativeFullDuplex: boolean;
  readonly supportsStandaloneEvents: boolean;

  validateSettings?(settings: AppSettings): string | null;
  buildConnectionSpec(settings: AppSettings, preset: RealtimePreset): WireConnectionSpec;
  encodeHandshake(settings: AppSettings, preset: RealtimePreset, handoffContext?: string): Record<string, unknown>[];
  encodePcm16Audio(pcm16: Int16Array): Record<string, unknown>[];
  encodeFloat32Audio?(chunk: Float32Array): {
    frames: Record<string, unknown>[];
    skippedQuiet: number;
    estimatedContextRatio?: number;
  };
  encodeScreenFrame(frame: ScreenFrameMessage): Record<string, unknown>[];
  encodeContextNote(text: string, speakNow: boolean): Record<string, unknown>[];
  encodeToolResult(callId: string, toolName: string, result: Record<string, unknown>): Record<string, unknown>[];
  encodeClose?(): Record<string, unknown> | null;
  decodeFrame(raw: Record<string, unknown>): WireInboundEvent[];
  reset(): void;
}

/**
 * 将用户填写的任意 Base URL 归一化为 ModelBest MiniCPM-o 5.5 实时 WebSocket URL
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
