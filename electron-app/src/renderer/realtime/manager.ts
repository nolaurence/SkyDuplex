/**
 * 可插拔全双工实时语音前台引擎编排器
 *
 * 核心设计约束：
 * 1. 绝不阻塞语音主循环：所有 CUA 工具调用（run_cua / steer_cua / stop_cua / confirm_cua）
 *    立即返回 `{ accepted: true, taskId }`，后台由 Python Sidecar 异步执行并通过 task_event 回传。
 * 2. 屏幕上下文同步：接收 Python Sidecar 推送的 status.summary 与低频 screen_frame，
 *    按节奏注入前台语音模型，既避免“盲人传话”也避免碎嘴刷屏（借鉴 task-reporter 思路）。
 * 3. 协议解耦：将 7 种语音协议下沉至 `adapters/`，本模块只负责生命周期、音频采集/播放调度、
 *    上下文节流与统一对外 API 导出。
 */

import type {
  AppSettings,
  ScreenFrameMessage,
  StatusMessage,
  TaskEventMessage,
} from "../../shared/protocol";
import { AecMicrophoneCapture, PcmAudioPlayer } from "../audio/aecMic";
import { buildMiniCpmO55WsUrl, createRealtimeAdapter } from "./adapters";
import { REALTIME_PRESETS } from "./presets";
import { executeNonBlockingCuaTool, type CuaToolExecutionState } from "./tools";
import type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeBridgeActions,
  RealtimePreset,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
} from "./types";

export { buildMiniCpmO55WsUrl, createRealtimeAdapter, REALTIME_PRESETS };
export type {
  AdapterConnectConfig,
  AdapterHostContext,
  RealtimeBridgeActions,
  RealtimePreset,
  RealtimeProtocolAdapter,
  RealtimeSessionState,
};

export class RealtimeVoiceManager {
  private ws: WebSocket | null = null;
  private adapter: RealtimeProtocolAdapter | null = null;
  private activeCtx: AdapterHostContext | null = null;
  private mic = new AecMicrophoneCapture();
  private player = new PcmAudioPlayer();
  private settings: AppSettings;
  private actions: RealtimeBridgeActions;
  private toolState: CuaToolExecutionState = {
    activeTaskId: null,
    pendingConfirmId: null,
  };
  private lastReportMs = 0;
  private lastSummary = "";
  private lastErrorMsg: string | null = null;
  private active = false;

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
    this.toolState.pendingConfirmId = confirmId;
  }

  get isActive(): boolean {
    return this.active;
  }

  async start(): Promise<void> {
    if (this.active) return;
    this.active = true;
    this.lastErrorMsg = null;

    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;
    const adapter = createRealtimeAdapter(preset.id);
    const ctx = this.createHostContext(preset);
    this.adapter = adapter;
    this.activeCtx = ctx;

    this.actions.onConnectionState("connecting", `正在连接 ${preset.label}...`);

    const validationError = adapter.validateBeforeConnect?.(ctx);
    if (validationError) {
      this.lastErrorMsg = validationError;
      this.actions.onConnectionState("error", validationError);
      this.active = false;
      this.adapter = null;
      this.activeCtx = null;
      return;
    }

    adapter.prepareConnect?.(ctx);

    let connectConfig: AdapterConnectConfig;
    try {
      connectConfig = adapter.buildConnectConfig(ctx);
    } catch (err) {
      this.actions.onConnectionState("error", `Realtime 地址无效：${String(err)}`);
      this.active = false;
      this.adapter = null;
      this.activeCtx = null;
      return;
    }

    const ws =
      connectConfig.protocols && connectConfig.protocols.length > 0
        ? new WebSocket(connectConfig.url, connectConfig.protocols)
        : new WebSocket(connectConfig.url);
    this.ws = ws;
    let opened = false;

    ws.onopen = async () => {
      opened = true;
      adapter.onSocketOpen(ctx);
      await this.mic.start(
        connectConfig.sampleRate,
        {
          onPcmChunk: (pcm16) => {
            if (this.ws === ws && ws.readyState === WebSocket.OPEN) {
              adapter.onMicPcm16?.(ctx, pcm16);
            }
          },
          onFloat32Chunk: (pcmF32) => {
            if (this.ws === ws && ws.readyState === WebSocket.OPEN) {
              adapter.onMicFloat32?.(ctx, pcmF32);
            }
          },
          onLevel: (lvl) => this.actions.onMicLevel(lvl),
          onSpeechStart: () => {
            adapter.onSpeechStart?.(ctx);
          },
          onError: (err) => {
            const msg = `麦克风启动失败：${err}`;
            this.lastErrorMsg = msg;
            this.actions.onConnectionState("error", msg);
          },
        },
        { sidecarUrl: this.settings.sidecarUrl }
      );
    };

    ws.onmessage = (ev) => {
      try {
        const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
        adapter.onServerMessage(ctx, parsed);
      } catch {
        // 忽略非 JSON 数据帧
      }
    };

    ws.onerror = () => {
      const errDetail = adapter.onSocketError?.(ctx, opened);
      if (errDetail) {
        this.lastErrorMsg = errDetail;
        this.actions.onConnectionState("error", errDetail);
      }
    };

    ws.onclose = (ev) => {
      this.mic.stop();
      this.player.flush();
      adapter.reset?.();
      if (this.ws === ws) {
        this.ws = null;
        this.adapter = null;
        this.activeCtx = null;
      }
      if (this.active) {
        const outcome = adapter.onSocketClose(ctx, ev, opened);
        this.actions.onConnectionState(outcome.state, outcome.detail);
        this.active = false;
      }
    };
  }

  stop(): void {
    this.active = false;
    this.mic.stop();
    this.player.flush();

    const ws = this.ws;
    const adapter = this.adapter;
    const ctx = this.activeCtx;

    if (ws && adapter && ctx) {
      try {
        adapter.onBeforeClientClose?.(ctx);
      } catch {
        // 忽略发送关闭帧时的异常
      }
    }
    adapter?.reset?.();

    this.ws = null;
    this.adapter = null;
    this.activeCtx = null;

    if (ws) {
      try {
        ws.close(1000, "client_close");
      } catch {
        // 忽略关闭异常
      }
    }
    this.actions.onConnectionState("disconnected", "语音未开启");
  }

  async restart(): Promise<void> {
    this.stop();
    await this.start();
  }

  /** 将 Python Sidecar 推送的精简状态同步给前台语音模型（避免“盲人传话”） */
  notifySidecarStatus(msg: StatusMessage): void {
    if (msg.taskId) this.toolState.activeTaskId = msg.taskId;
    if (!this.isSocketOpen() || !this.adapter || !this.activeCtx) return;
    if (msg.summary === this.lastSummary) return;
    this.lastSummary = msg.summary;

    const now = Date.now();
    // 节流：常规状态最多每 2.5s 静默同步一次上下文（不主动触发播报）
    if (now - this.lastReportMs < 2500 && msg.state !== "waiting_confirm" && msg.state !== "error") {
      return;
    }
    this.lastReportMs = now;
    const contextText = `[后台桌面状态] state=${msg.state} app=${msg.activeApp || "unknown"} summary=${msg.summary}`;
    this.adapter.onInjectContext?.(this.activeCtx, contextText, msg.state === "waiting_confirm");
  }

  /** 仅在关键节点（完成/失败/急停）向云端 Realtime 同步简短播报（本地模式由悬浮卡片直接展示） */
  notifyTaskEvent(ev: TaskEventMessage): void {
    const kind = ev.event || ev.eventType;
    if (kind === "started") {
      this.toolState.activeTaskId = ev.taskId;
      return;
    }
    if (kind === "completed" || kind === "aborted" || kind === "failed") {
      if (this.toolState.activeTaskId === ev.taskId) {
        this.toolState.activeTaskId = null;
      }
      if (!this.adapter || !this.activeCtx || !this.isSocketOpen()) return;
      if (!this.adapter.shouldReportTaskEvent(this.activeCtx)) return;
      const replyText = (ev.reply || "").trim();
      if (replyText) {
        this.adapter.onInjectContext?.(
          this.activeCtx,
          `[后台回答，请简短口头转达给用户] ${replyText}`,
          true
        );
      } else {
        this.adapter.onInjectContext?.(this.activeCtx, `[任务节点:${kind}] ${ev.message}`, true);
      }
    }
  }

  /** 转发 Python Sidecar 捕获的低频（~1 FPS）屏幕帧给多模态 Realtime API */
  forwardScreenFrame(frame: ScreenFrameMessage): void {
    if (!this.active || !this.settings.sendScreenFramesToRealtime) return;
    if (!this.isSocketOpen() || !this.adapter || !this.activeCtx) return;
    this.adapter.onScreenFrame?.(this.activeCtx, frame);
  }

  private isSocketOpen(): boolean {
    return Boolean(this.ws && this.ws.readyState === WebSocket.OPEN);
  }

  private sendJson(payload: Record<string, unknown>): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
    }
  }

  private sendBinary(buffer: ArrayBufferLike): void {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(buffer);
    }
  }

  private createHostContext(preset: RealtimePreset): AdapterHostContext {
    const manager = this;
    return {
      get settings() {
        return manager.settings;
      },
      preset,
      actions: this.actions,
      get micBackend() {
        return manager.mic.activeBackend;
      },
      isSocketOpen: () => this.isSocketOpen(),
      sendJson: (payload) => this.sendJson(payload),
      sendBinary: (buffer) => this.sendBinary(buffer),
      flushPlayer: () => this.player.flush(),
      enqueueFloat32: (samples, sampleRate) => this.player.enqueueFloat32(samples, sampleRate),
      enqueuePcm16: (samples, sampleRate) => this.player.enqueuePcm16(samples, sampleRate),
      executeTool: (name, argsRaw) =>
        executeNonBlockingCuaTool(name, argsRaw, this.actions, this.toolState),
      setError: (message) => {
        this.lastErrorMsg = message;
      },
      getError: () => this.lastErrorMsg,
      reportConnectionState: (state, detail) => {
        this.actions.onConnectionState(state, detail);
      },
    };
  }
}
