/**
 * 可插拔全双工实时语音前台引擎（基于统一 `WireCodec` 层与高内聚控制器）
 *
 * 模块分工：
 * - `codecs/*`：厂商 WebSocket 帧编解码（MiniCPM-o 5.5 / OpenAI / Qwen / GLM / Gemini / Local Omni）
 * - `sessionHandoff.ts`：Preconnect 暖连接（60s 保活）与两阶段无感会话轮转（Session Handoff）
 * - `speculativeDelegation.ts`：推测性提前委派状态机与分段延迟埋点
 * - `speechPreference.ts`：语音静默/完成播报偏好解析与门控
 */

import type {
  ApprovalDecision,
  AppSettings,
  ScreenFrameMessage,
  StatusMessage,
  TaskEventMessage,
  TelemetryReportMessage,
} from "../../shared/protocol";
import {
  AecMicrophoneCapture,
  base64ToInt16,
  decodeFloat32Base64,
  PcmAudioPlayer,
} from "../audio/aecMic";
import {
  buildMiniCpmO55WsUrl,
  createWireCodec,
  REALTIME_PRESETS,
  type RealtimePreset,
  type WireCodec,
  type WireInboundEvent,
} from "./codecs";
import { PreconnectManager, SessionHandoffController } from "./sessionHandoff";
import { SpeculativeDelegationTracker } from "./speculativeDelegation";
import {
  parseLocalSpeechPreference,
  SpeechPreferenceController,
  type SpeechPreferenceMode,
} from "./speechPreference";

export { buildMiniCpmO55WsUrl, REALTIME_PRESETS, type RealtimePreset, type SpeechPreferenceMode };

export interface RealtimeBridgeActions {
  onDispatchIntent: (
    intent: string,
    mode: "fast" | "auto",
    extra?: {
      kind?: "cua" | "coding" | "mcp";
      agent?: string;
      server?: string;
      tool?: string;
      arguments?: Record<string, unknown>;
      callId?: string;
      traceId?: string;
    }
  ) => string;
  onSteerTask: (taskId: string, feedback: string) => void;
  onAbortTask: (reason: string) => void;
  onConfirmDecision: (confirmId: string, approved: boolean, decision?: ApprovalDecision) => void;
  onTranscript: (role: "user" | "assistant", text: string) => void;
  onMicLevel: (level: number) => void;
  onConnectionState: (state: "disconnected" | "connecting" | "connected" | "error", detail?: string) => void;
  onTelemetry?: (report: TelemetryReportMessage) => void;
  onSpeechPreferenceChange?: (mode: SpeechPreferenceMode) => void;
  onPrewarmPlanner?: () => void;
}

export class RealtimeVoiceManager {
  private ws: WebSocket | null = null;
  private codec: WireCodec | null = null;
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

  private preconnectCtrl = new PreconnectManager();
  private handoffCtrl = new SessionHandoffController();
  private speculative = new SpeculativeDelegationTracker();
  private speechPref = new SpeechPreferenceController();

  private contextUsageRatio = 0;
  private sessionStartedAt = 0;
  private quietSkippedTotal = 0;
  private latestRms = 0;
  private lastOutboxMs: number | undefined = undefined;
  private lastTelemetryPushAt = 0;

  constructor(settings: AppSettings, actions: RealtimeBridgeActions) {
    this.settings = settings;
    this.actions = actions;
  }

  get isActive(): boolean {
    return this.active;
  }

  get speechPreference(): SpeechPreferenceMode {
    return this.speechPref.currentMode;
  }

  setSpeechPreference(mode: SpeechPreferenceMode, ttlMs: number | null = null): void {
    this.speechPref.setMode(mode, ttlMs);
    if (mode === "quiet") {
      this.player.flush();
      this.cancelLocalTts();
    }
    this.actions.onSpeechPreferenceChange?.(mode);
  }

  setPendingConfirm(confirmId: string | null): void {
    this.pendingConfirmId = confirmId;
  }

  updateSettings(settings: AppSettings): void {
    const providerChanged =
      settings.realtimeProvider !== this.settings.realtimeProvider ||
      settings.realtimeEndpoint !== this.settings.realtimeEndpoint ||
      settings.realtimeModel !== this.settings.realtimeModel ||
      settings.realtimeApiKey !== this.settings.realtimeApiKey ||
      settings.localOmniEndpoint !== this.settings.localOmniEndpoint ||
      (settings.realtimeProvider === "minicpm_o_5_5" &&
        settings.sendScreenFramesToRealtime !== this.settings.sendScreenFramesToRealtime);
    this.settings = settings;
    if (providerChanged) {
      this.preconnectCtrl.dispose();
    }
    if (this.active && providerChanged) {
      void this.restart();
    }
  }

  /** 语音预连接（不打开麦克风与屏幕流，最长保活 60 秒），用户点击唤醒时直接毫秒级复用。 */
  preconnect(): void {
    this.preconnectCtrl.preconnect(this.settings, this.active, () => {
      this.pushTelemetry(true);
    });
  }

  async start(): Promise<void> {
    if (this.active) return;
    this.active = true;
    this.lastErrorMsg = null;
    this.contextUsageRatio = 0;
    this.sessionStartedAt = Date.now();
    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;

    if (this.settings.realtimeProvider === "local_asr_fallback") {
      this.preconnectCtrl.dispose();
      this.actions.onConnectionState("connecting", `正在连接 ${preset.label}...`);
      await this.startLocalAsrFallback();
      return;
    }

    const adopted = this.preconnectCtrl.adoptIfMatching(this.settings);
    if (adopted) {
      this.attachActiveSocket(adopted.ws, adopted.codec, preset, true, adopted.alreadySessionCreated);
      return;
    }

    this.preconnectCtrl.dispose();
    this.actions.onConnectionState("connecting", `正在连接 ${preset.label}...`);
    await this.startRealtimeSocket(preset);
  }

  stop(): void {
    this.active = false;
    this.mic.stop();
    this.player.flush();
    this.cancelLocalTts();
    this.handoffCtrl.dispose();
    this.codec?.reset();
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      try {
        const closeFrame = this.codec?.encodeClose?.();
        if (closeFrame && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify(closeFrame));
        }
        ws.close(1000, "client_close");
      } catch {
        // ignore
      }
    }
    this.codec = null;
    this.actions.onConnectionState("disconnected", "语音未开启");
  }

  async restart(): Promise<void> {
    this.stop();
    await this.start();
  }

  /** 将 Python Sidecar 推送的精简状态同步给前台语音模型 */
  notifySidecarStatus(msg: StatusMessage): void {
    if (msg.taskId) this.activeTaskId = msg.taskId;
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN || !this.codec) return;
    if (msg.summary === this.lastSummary) return;
    this.lastSummary = msg.summary;

    const now = Date.now();
    if (now - this.lastReportMs < 2500 && msg.state !== "waiting_confirm" && msg.state !== "error") {
      return;
    }
    this.lastReportMs = now;
    const contextText = `[后台桌面状态] state=${msg.state} app=${msg.activeApp || "unknown"} summary=${msg.summary}`;
    const speakNow = msg.state === "waiting_confirm" && this.speechPref.shouldSpeakFor("confirm");
    this.injectContextNote(contextText, speakNow);
  }

  private speakLocalTts(text: string): void {
    if (!this.speechPref.shouldSpeakFor("completed")) return;
    const clean = (text || "").trim();
    if (!clean || typeof window === "undefined" || !("speechSynthesis" in window)) return;
    try {
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(clean);
      utter.lang = /[\u4e00-\u9fff]/.test(clean) ? "zh-CN" : "en-US";
      utter.rate = 1.08;
      window.speechSynthesis.speak(utter);
    } catch {
      // ignore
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
      const allowSpeak = this.speechPref.shouldSpeakFor(kind === "failed" ? "failed" : "completed");
      if (replyText && (p === "local_omni" || p === "local_asr_fallback")) {
        this.actions.onTranscript("assistant", replyText);
        if (this.active && allowSpeak) {
          this.speakLocalTts(replyText);
        }
        return;
      }
      if (!allowSpeak) {
        this.injectContextNote(`[静默模式·仅供上下文参考勿朗读] 任务(${kind}): ${replyText || ev.message}`, false);
        return;
      }
      if (replyText) {
        this.injectContextNote(`[后台回答，请简短口头转达给用户] ${replyText}`, true);
      } else {
        this.injectContextNote(`[任务节点:${kind}] ${ev.message}`, true);
      }
    }
  }

  forwardScreenFrame(frame: ScreenFrameMessage): void {
    if (!this.active || !this.settings.sendScreenFramesToRealtime) return;
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN || !this.codec) return;
    for (const f of this.codec.encodeScreenFrame(frame)) {
      this.sendJson(f);
    }
    this.handoffCtrl.mirrorScreenFrame(frame);
  }

  private sendJson(obj: Record<string, unknown>, targetWs?: WebSocket | null): void {
    const sock = targetWs ?? this.ws;
    if (sock && sock.readyState === WebSocket.OPEN) {
      const t0 = performance.now();
      sock.send(JSON.stringify(obj));
      this.lastOutboxMs = Math.max(0.1, performance.now() - t0);
    }
  }

  private injectContextNote(text: string, speakNow: boolean): void {
    if (!this.codec || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    for (const f of this.codec.encodeContextNote(text, speakNow)) {
      this.sendJson(f);
    }
  }

  private pushTelemetry(force = false): void {
    if (!this.actions.onTelemetry) return;
    const now = Date.now();
    if (!force && now - this.lastTelemetryPushAt < 1200) return;
    this.lastTelemetryPushAt = now;
    this.actions.onTelemetry({
      type: "telemetry_report",
      traceId: this.speculative.currentTurnTraceId || undefined,
      provider: this.settings.realtimeProvider,
      uplinkRms: Number(this.latestRms.toFixed(4)),
      outboxMs: this.lastOutboxMs !== undefined ? Number(this.lastOutboxMs.toFixed(1)) : undefined,
      ttfaMs: this.speculative.lastTtfaMs !== undefined ? Number(this.speculative.lastTtfaMs.toFixed(1)) : undefined,
      firstToolCallMs:
        this.speculative.lastFirstToolCallMs !== undefined
          ? Number(this.speculative.lastFirstToolCallMs.toFixed(1))
          : undefined,
      contextUsageRatio: Number(this.contextUsageRatio.toFixed(4)),
      quietSkipped: this.quietSkippedTotal,
      rotations: this.handoffCtrl.rotationCount,
      preconnectReady: this.preconnectCtrl.isReady,
    });
  }

  private evaluateSpeculativeDelegation(micLevel: number): void {
    const tick = this.speculative.onMicLevel(micLevel, {
      enabled: this.settings.speculativeDelegationEnabled,
      active: this.active,
      supportsStandaloneEvents: Boolean(this.codec?.supportsStandaloneEvents),
      hasPendingConfirm: Boolean(this.pendingConfirmId),
    });
    if (tick.startedSpeech) {
      this.actions.onPrewarmPlanner?.();
    }
    if (tick.shouldRemind) {
      this.injectContextNote(
        "[早期意图预判提示] 若已听清明确的第一步安全桌面意图，可立即异步调用 run_cua，否则继续倾听不要打断用户。",
        false
      );
    }
    if (tick.endedSpeech) {
      this.maybePromoteStandbyRotation();
    }
  }

  private maybeStartSessionRotation(): void {
    const check = this.handoffCtrl.shouldTriggerRotation(this.settings, {
      active: this.active,
      contextUsageRatio: this.contextUsageRatio,
      sessionStartedAt: this.sessionStartedAt,
    });
    this.contextUsageRatio = check.effectiveRatio;
    if (!check.trigger) return;
    void this.handoffCtrl.prepareStandby(
      this.settings,
      () => this.active,
      () => this.maybePromoteStandbyRotation()
    );
  }

  private maybePromoteStandbyRotation(): void {
    if (!this.active || !this.handoffCtrl.isStandbyReady) return;
    if (!this.speculative.isQuietForCutover()) return;
    const taken = this.handoffCtrl.takeReadyStandby();
    if (!taken) return;

    const oldWs = this.ws;
    const oldCodec = this.codec;
    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;

    this.ws = taken.ws;
    this.codec = taken.codec;
    this.contextUsageRatio = 0;
    this.sessionStartedAt = Date.now();
    this.bindSocketHandlers(taken.ws, taken.codec, preset, true);

    if (oldWs) {
      try {
        const closeFrame = oldCodec?.encodeClose?.();
        if (closeFrame && oldWs.readyState === WebSocket.OPEN) {
          oldWs.send(JSON.stringify(closeFrame));
        }
        oldWs.onclose = null;
        oldWs.onerror = null;
        oldWs.onmessage = null;
        oldWs.close(1000, "session_rotated");
      } catch {
        // ignore
      }
    }
    this.pushTelemetry(true);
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
          onLevel: (lvl) => {
            this.latestRms = lvl;
            this.actions.onMicLevel(lvl);
          },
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
          this.handleUserTranscript(msg.data.text);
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

  private async startRealtimeSocket(preset: RealtimePreset): Promise<void> {
    const codec = createWireCodec(this.settings.realtimeProvider);
    const validationErr = codec.validateSettings?.(this.settings);
    if (validationErr) {
      this.lastErrorMsg = validationErr;
      this.actions.onConnectionState("error", validationErr);
      this.active = false;
      return;
    }

    let spec: { url: string; protocols: string[] };
    try {
      spec = codec.buildConnectionSpec(this.settings, preset);
    } catch (err) {
      this.actions.onConnectionState("error", `Realtime 地址无效：${String(err)}`);
      this.active = false;
      return;
    }

    const ws = spec.protocols.length > 0 ? new WebSocket(spec.url, spec.protocols) : new WebSocket(spec.url);
    this.attachActiveSocket(ws, codec, preset, false, false);
  }

  private attachActiveSocket(
    ws: WebSocket,
    codec: WireCodec,
    preset: RealtimePreset,
    alreadyOpen: boolean,
    alreadySessionCreated: boolean
  ): void {
    this.ws = ws;
    this.codec = codec;
    this.bindSocketHandlers(ws, codec, preset, alreadyOpen);

    const startMic = async () => {
      await this.mic.start(
        preset.sampleRate,
        {
          onPcmChunk: (pcm16) => {
            if (this.settings.realtimeProvider === "minicpm_o_5_5") return;
            if (!this.codec || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
            for (const frame of this.codec.encodePcm16Audio(pcm16)) {
              this.sendJson(frame);
            }
          },
          onFloat32Chunk: (pcmF32) => {
            if (!this.codec?.encodeFloat32Audio || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
            const res = this.codec.encodeFloat32Audio(pcmF32);
            this.quietSkippedTotal += res.skippedQuiet;
            if (res.estimatedContextRatio !== undefined) {
              this.contextUsageRatio = Math.max(this.contextUsageRatio, res.estimatedContextRatio);
              this.maybeStartSessionRotation();
            }
            for (const frame of res.frames) {
              this.sendJson(frame);
            }
          },
          onLevel: (lvl) => {
            this.latestRms = lvl;
            this.actions.onMicLevel(lvl);
            this.evaluateSpeculativeDelegation(lvl);
            this.pushTelemetry(false);
          },
          onSpeechStart: () => {
            this.cancelLocalTts();
            if (!codec.supportsNativeFullDuplex) {
              this.player.flush();
              if (codec.provider !== "gemini_live_1") {
                this.sendJson({ type: "response.cancel" });
              }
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

    if (alreadyOpen) {
      if (alreadySessionCreated) {
        this.actions.onConnectionState("connected", `已复用预连接 · ${preset.label}（请直接说话）`);
      } else {
        this.actions.onConnectionState("connecting", `正在激活预连接 ${preset.label}...`);
      }
      void startMic();
    } else {
      ws.onopen = async () => {
        for (const frame of codec.encodeHandshake(this.settings, preset)) {
          this.sendJson(frame, ws);
        }
        if (codec.provider === "local_omni") {
          this.actions.onConnectionState("connecting", "正在初始化本地全双工引擎（加载音视频与 TTS）...");
        } else if (codec.provider === "minicpm_o_5_5") {
          this.actions.onConnectionState("connecting", "正在初始化 MiniCPM-o 5.5 FC 全双工会话...");
        } else {
          this.actions.onConnectionState("connected", `已连接 ${preset.label}（AEC 已开启）`);
        }
        await startMic();
      };
    }
  }

  private bindSocketHandlers(
    ws: WebSocket,
    codec: WireCodec,
    preset: RealtimePreset,
    initiallyOpened: boolean
  ): void {
    let opened = initiallyOpened;
    const origOpen = ws.onopen;
    ws.onopen = (ev) => {
      opened = true;
      if (origOpen) (origOpen as (e: Event) => void).call(ws, ev);
    };

    ws.onmessage = (ev) => {
      if (this.ws !== ws) return;
      try {
        const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
        for (const item of codec.decodeFrame(parsed)) {
          this.dispatchInboundEvent(item, codec, preset);
        }
      } catch {
        // ignore non-json frame
      }
    };

    ws.onerror = () => {
      if (this.ws !== ws) return;
      this.lastErrorMsg =
        codec.provider === "minicpm_o_5_5"
          ? opened
            ? "MiniCPM-o 5.5 实时连接中断"
            : "MiniCPM-o 5.5 握手失败，请检查 Base URL、API Key 或账户积分余额"
          : `连接 ${preset.label} 失败，请检查 API Key、网络或本地模型服务`;
      this.actions.onConnectionState("error", this.lastErrorMsg);
    };

    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      this.mic.stop();
      this.player.flush();
      codec.reset();
      if (this.active) {
        if (this.lastErrorMsg) {
          this.actions.onConnectionState("error", this.lastErrorMsg);
        } else if (codec.provider === "minicpm_o_5_5" && !opened && ev.code === 1006) {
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

  private handleUserTranscript(text: string): void {
    const clean = text.trim();
    if (!clean) return;
    const pref = parseLocalSpeechPreference(clean);
    if (pref) {
      this.setSpeechPreference(pref.mode, pref.ttlMs);
    }
    this.actions.onTranscript("user", clean);
    void fetch(`${this.settings.sidecarUrl.replace(/\/+$/, "")}/v1/memory/turn`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role: "user", text: clean, kind: "speech" }),
    }).catch(() => undefined);
  }

  private dispatchInboundEvent(item: WireInboundEvent, codec: WireCodec, _preset: RealtimePreset): void {
    if (item.kind === "interrupt") {
      this.player.flush();
      return;
    }

    if (item.kind === "audio") {
      if (this.speculative.recordAssistantAudio()) {
        this.pushTelemetry(true);
      }
      if (this.speechPreference === "quiet") return;
      try {
        if (item.format === "float32") {
          this.player.enqueueFloat32(decodeFloat32Base64(item.base64), item.sampleRate);
        } else {
          this.player.enqueuePcm16(base64ToInt16(item.base64), item.sampleRate);
        }
      } catch {
        // ignore malformed audio frame
      }
      return;
    }

    if (item.kind === "transcript") {
      if (item.role === "user") {
        this.handleUserTranscript(item.text);
      } else {
        this.speculative.assistantSpokeInUtterance = true;
        this.actions.onTranscript("assistant", item.text);
        if (item.isFinal) {
          void fetch(`${this.settings.sidecarUrl.replace(/\/+$/, "")}/v1/memory/turn`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ role: "assistant", text: item.text, kind: "speech" }),
          }).catch(() => undefined);
          this.maybePromoteStandbyRotation();
        }
      }
      return;
    }

    if (item.kind === "tool_call") {
      this.speculative.recordToolCall();
      const result = item.parseError
        ? { accepted: false, error: item.parseError }
        : this.executeNonBlockingTool(item.name, item.args, item.callId);
      for (const frame of codec.encodeToolResult(item.callId, item.name, result)) {
        this.sendJson(frame);
      }
      this.pushTelemetry(true);
      return;
    }

    if (item.kind === "lifecycle") {
      const ev = item.event;
      if (ev.type === "session.queue") {
        if (ev.phase === "queued" || ev.phase === "update") {
          const posText = ev.position !== undefined ? `第 ${ev.position} 位` : "";
          const waitText = ev.estimatedWaitS !== undefined ? `（预计 ${ev.estimatedWaitS.toFixed(0)}s）` : "";
          this.actions.onConnectionState("connecting", `网关排队中 ${posText}${waitText}...`);
        }
        return;
      }
      if (ev.type === "session.loading") {
        const pct =
          ev.progress !== null && ev.progress !== undefined
            ? Math.round(Math.max(0, Math.min(1, ev.progress)) * 100)
            : null;
        this.actions.onConnectionState("connecting", pct !== null ? `${ev.stage} (${pct}%)` : ev.stage);
        return;
      }
      if (ev.type === "session.created") {
        this.lastErrorMsg = null;
        if (codec.provider === "local_omni") {
          const aecNote =
            this.mic.activeBackend === "windows_system_aec"
              ? "系统级回声消除已开启 · 请直接说话"
              : "请直接说话";
          this.actions.onConnectionState("connected", `本地全双工已就绪（${aecNote}）`);
        } else {
          this.actions.onConnectionState("connected", ev.detail || "实时语音已就绪，请直接说话");
        }
        return;
      }
      if (ev.type === "session.usage") {
        if (ev.contextUsageRatio !== undefined) {
          this.contextUsageRatio = Math.max(this.contextUsageRatio, ev.contextUsageRatio);
          this.maybeStartSessionRotation();
          this.pushTelemetry(false);
        }
        return;
      }
      if (ev.type === "session.closed") {
        if (ev.fatal) {
          this.lastErrorMsg = `实时会话已结束：${ev.reason}`;
          this.actions.onConnectionState("error", this.lastErrorMsg);
        }
        return;
      }
      if (ev.type === "error") {
        this.lastErrorMsg = ev.message;
        this.actions.onConnectionState("error", ev.message);
      }
    }
  }

  /** 非阻塞执行前台模型发起的 CUA/Coding/MCP 工具调用，立即返回接受回执 */
  private executeNonBlockingTool(
    name: string,
    argsRaw: string | Record<string, unknown>,
    callId?: string
  ): Record<string, unknown> {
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

    const traceId = this.speculative.currentTurnTraceId || `tr_${Date.now().toString(36)}`;

    if (name === "run_cua") {
      const intent = String(args.intent || "").trim();
      const mode = args.mode === "fast" ? "fast" : "auto";
      if (!intent) return { accepted: false, error: "empty_intent" };
      const taskId = this.actions.onDispatchIntent(intent, mode, { kind: "cua", callId, traceId });
      this.activeTaskId = taskId;
      return { accepted: true, async: true, taskId, message: "任务已异步提交给后台执行引擎" };
    }

    if (name === "delegate_task") {
      const message = String(args.message || args.intent || "").trim();
      if (!message) return { accepted: false, error: "empty_message" };
      const kind: "cua" | "coding" | "mcp" =
        args.kind === "coding" ? "coding" : args.kind === "mcp" ? "mcp" : "cua";
      const agent = typeof args.agent === "string" ? args.agent : undefined;
      const server = typeof args.server === "string" ? args.server : undefined;
      const tool = typeof args.tool === "string" ? args.tool : undefined;
      const toolArgs =
        args.arguments && typeof args.arguments === "object" && !Array.isArray(args.arguments)
          ? (args.arguments as Record<string, unknown>)
          : undefined;
      const taskId = this.actions.onDispatchIntent(message, "auto", {
        kind,
        agent,
        server,
        tool,
        arguments: toolArgs,
        callId,
        traceId,
      });
      this.activeTaskId = taskId;
      return {
        accepted: true,
        async: true,
        taskId,
        kind,
        message:
          kind === "coding"
            ? "已异步委派给本地编程智能体"
            : kind === "mcp"
              ? "已异步调用外部 MCP 工具"
              : "任务已异步提交给后台执行引擎",
      };
    }

    if (name === "steer_cua") {
      const feedback = String(args.feedback || "").trim();
      const tid = String(args.taskId || this.activeTaskId || "");
      if (feedback) {
        if (tid) {
          this.actions.onSteerTask(tid, feedback);
        } else {
          const newTid = this.actions.onDispatchIntent(feedback, "auto", { kind: "cua", callId, traceId });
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
      const rawDecision = typeof args.decision === "string" ? args.decision : undefined;
      const decision: ApprovalDecision =
        rawDecision === "allow_session" || rawDecision === "allow_once" || rawDecision === "deny"
          ? rawDecision
          : approved
            ? "allow_once"
            : "deny";
      if (confirmId) {
        this.actions.onConfirmDecision(confirmId, decision !== "deny", decision);
        this.pendingConfirmId = null;
        return { accepted: true, confirmId, approved: decision !== "deny", decision };
      }
      return { accepted: false, error: "no_pending_confirm" };
    }

    return { accepted: false, error: `unknown_tool:${name}` };
  }
}
