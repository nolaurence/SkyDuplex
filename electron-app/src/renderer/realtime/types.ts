/**
 * 全双工实时语音引擎公共类型与协议适配器接口定义
 */

import type {
  AppSettings,
  RealtimeProviderId,
  ScreenFrameMessage,
} from "../../shared/protocol";
import type { MicCaptureBackend } from "../audio/aecMic";

/** 实时语音会话连接状态 */
export type RealtimeSessionState =
  | "disconnected"
  | "connecting"
  | "connected"
  | "error";

/** 预设语音服务商元信息 */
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

/** 前台语音引擎向 UI / Sidecar 桥接层抛出的动作回调 */
export interface RealtimeBridgeActions {
  onDispatchIntent: (intent: string, mode: "fast" | "auto") => string;
  onSteerTask: (taskId: string, feedback: string) => void;
  onAbortTask: (reason: string) => void;
  onConfirmDecision: (confirmId: string, approved: boolean) => void;
  onTranscript: (role: "user" | "assistant", text: string) => void;
  onMicLevel: (level: number) => void;
  onConnectionState: (state: RealtimeSessionState, detail?: string) => void;
}

/** 非阻塞 CUA 工具调用的即时回执对象 */
export type ToolExecutionResult = Record<string, unknown>;

/** WebSocket 建连配置 */
export interface AdapterConnectConfig {
  url: string;
  protocols?: string[];
  sampleRate: number;
}

/** 宿主向协议适配器暴露的受控能力上下文 */
export interface AdapterHostContext {
  readonly settings: AppSettings;
  readonly preset: RealtimePreset;
  readonly actions: RealtimeBridgeActions;
  readonly micBackend: MicCaptureBackend | null;
  isSocketOpen(): boolean;
  sendJson(payload: Record<string, unknown>): void;
  sendBinary(buffer: ArrayBufferLike): void;
  flushPlayer(): void;
  enqueueFloat32(samples: Float32Array, sampleRate?: number): void;
  enqueuePcm16(samples: Int16Array, sampleRate?: number): void;
  executeTool(name: string, argsRaw: string | Record<string, unknown>): ToolExecutionResult;
  setError(message: string | null): void;
  getError(): string | null;
  reportConnectionState(state: RealtimeSessionState, detail?: string): void;
}

/** 统一实时语音协议适配器接口 */
export interface RealtimeProtocolAdapter {
  readonly providerId: RealtimeProviderId;
  /** 建连前参数校验；返回错误字符串表示阻断建连，返回 null 表示通过 */
  validateBeforeConnect?(ctx: AdapterHostContext): string | null;
  /** 建连前准备（如重置缓冲状态、准备占位帧） */
  prepareConnect?(ctx: AdapterHostContext): void;
  /** 构建 WebSocket URL、子协议列表与麦克风目标采样率 */
  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig;
  /** WebSocket 打开后的握手与状态通知 */
  onSocketOpen(ctx: AdapterHostContext): void;
  /** 麦克风 Int16 PCM 块上行 */
  onMicPcm16?(ctx: AdapterHostContext, pcm16: Int16Array): void;
  /** 麦克风 Float32 PCM 块上行 */
  onMicFloat32?(ctx: AdapterHostContext, pcmF32: Float32Array): void;
  /** 本地 VAD 检测到用户开口时的打断（barge-in）处理 */
  onSpeechStart?(ctx: AdapterHostContext): void;
  /** 转发 Sidecar 捕获的低频屏幕画面帧 */
  onScreenFrame?(ctx: AdapterHostContext, frame: ScreenFrameMessage): void;
  /** 静默或主动播报注入后台桌面上下文 */
  onInjectContext?(ctx: AdapterHostContext, text: string, speakNow: boolean): void;
  /** 解析服务端推送的 JSON 事件 */
  onServerMessage(ctx: AdapterHostContext, ev: Record<string, unknown>): void;
  /** 是否需要在任务完成/失败/急停节点向语音前台注入播报 */
  shouldReportTaskEvent(ctx: AdapterHostContext): boolean;
  /** WebSocket 底层错误事件处理，返回需要展示的错误文案（可选） */
  onSocketError?(ctx: AdapterHostContext, opened: boolean): string | null;
  /** WebSocket 关闭时决策最终状态与提示文案 */
  onSocketClose(
    ctx: AdapterHostContext,
    ev: { code: number; reason?: string },
    opened: boolean
  ): { state: RealtimeSessionState; detail: string };
  /** 客户端主动关闭前钩子（如发送 session.close） */
  onBeforeClientClose?(ctx: AdapterHostContext): void;
  /** 清理适配器内部缓存与会话状态 */
  reset?(): void;
}
