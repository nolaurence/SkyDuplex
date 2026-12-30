/**
 * 可插拔全双工实时语音前台引擎（基于统一 `WireCodec` 层）
 *
 * 核心能力：
 * 1. 协议与业务彻底解耦：各厂商帧编解码下沉至 `codecs/*`，本管理器只处理统一语义事件；
 *    严格分离 `taskId` 与瞬时模型 `callId`。
 * 2. 语音预连接（Preconnect）：待命时可提前握手建连（不开麦克风，保留 60s），唤醒时零延迟复用。
 * 3. 推测性提前委派（Speculative Early Delegation）：说话 1.8s 短停顿或 3.0s 连续发言时，
 *    发送轻量预热提醒并预热后台 Planner，压低首动作延迟。
 * 4. 无感会话轮转（Session Handoff）：上下文占用逼近阈值时，拉取 Sidecar SQLite 记忆包
 *    预热新连接，待自然停顿无缝切换（保留进行中 `taskId`）。
 * 5. 语音静默偏好与分段延迟埋点：`uplinkRms`、`outboxMs`、`firstToolCallMs`、`ttfaMs`。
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

export { buildMiniCpmO55WsUrl, REALTIME_PRESETS, type RealtimePreset };

export type SpeechPreferenceMode = "default" | "announce_on_finish" | "quiet";

const PRECONNECT_IDLE_TTL_MS = 60_000;
const SPECULATIVE_PAUSE_MIN_MS = 1800;
const SPECULATIVE_CONTINUOUS_MS = 3000;
const SPECULATIVE_RETRY_COOLDOWN_MS = 3500;
const SPECULATIVE_MAX_REMINDERS = 2;

export interface RealtimeBridgeActions {
  onDispatchIntent: (
    intent: string,
    mode: "fast" | "auto",
    extra?: { kind?: "cua" | "coding"; agent?: string; callId?: string; traceId?: string }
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

function parseLocalSpeechPreference(text: string): { mode: SpeechPreferenceMode; ttlMs: number | null } | null {
  const s = (text || "").trim();
  if (!s || s.length > 48) return null;
  if (/(?:恢复默认|恢复语音|恢复播报|可以说话了|restore\s+defaults)/i.test(s)) {
    return { mode: "default", ttlMs: null };
  }
  if (/(?:先别说话|暂时别说话|先安静一下|暂时静音|先不要播报|stay\s+quiet\s+for\s+now)/i.test(s)) {
    return { mode: "quiet", ttlMs: 300_000 };
  }
  if (/(?:保持安静|全程静音|不要语音播报|关掉播报|不要出声|stay\s+silent)/i.test(s)) {
    return { mode: "quiet", ttlMs: null };
  }
  if (/(?:完成时告诉我|做完告诉我|每个任务完成告诉我|汇报结果|tell\s+me\s+when\s+you\s+finish)/i.test(s)) {
    return { mode: "announce_on_finish", ttlMs: null };
  }
  return null;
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

  // Preconnect warm standby socket (no mic opened)
  private preconnectWs: WebSocket | null = null;
  private preconnectCodec: WireCodec | null = null;
  private preconnectKey = "";
  private preconnectReady = false;
  private preconnectTimer: ReturnType<typeof setTimeout> | null = null;

  // Seamless session rotation (two-stage handoff)
  private rotating = false;
  private standbyWs: WebSocket | null = null;
  private standbyCodec: WireCodec | null = null;
  private standbyReady = false;
  private rotationCount = 0;
  private contextUsageRatio = 0;
  private sessionStartedAt = 0;

  // Speculative early delegation state
  private speechStartedAt = 0;
  private lastSpeechActiveAt = 0;
  private lastReminderAt = 0;
  private remindersInUtterance = 0;
  private delegatedInUtterance = false;
  private assistantSpokeInUtterance = false;
  private lastAudioOutAt = 0;
  private currentTurnTraceId: string | null = null;
  private firstAudioRecorded = false;

  // Speech reply preference
  private speechPrefMode: SpeechPreferenceMode = "default";
  private speechPrefExpiresAt: number | null = null;

  // Telemetry counters
  private quietSkippedTotal = 0;
  private lastTelemetryPushAt = 0;
  private latestRms = 0;
  private lastOutboxMs: number | undefined;
  private lastTtfaMs: number | undefined;
  private lastFirstToolCallMs: number | undefined;

  constructor(settings: AppSettings, actions: RealtimeBridgeActions) {
    this.settings = settings;
    this.actions = actions;
  }

  get isActive(): boolean {
    return this.active;
  }

  get speechPreference(): SpeechPreferenceMode {
    if (this.speechPrefExpiresAt !== null && Date.now() >= this.speechPrefExpiresAt) {
      this.speechPrefMode = "default";
      this.speechPrefExpiresAt = null;
      this.actions.onSpeechPreferenceChange?.("default");
    }
    return this.speechPrefMode;
  }

  setSpeechPreference(mode: SpeechPreferenceMode, ttlMs: number | null = null): void {
    this.speechPrefMode = mode;
    this.speechPrefExpiresAt = ttlMs ? Date.now() + ttlMs : null;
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
      (settings.realtimeProvider === "minicpm_o_5_5" &&
        settings.sendScreenFramesToRealtime !== this.settings.sendScreenFramesToRealtime);
    this.settings = settings;
    if (providerChanged) {
      this.disposePreconnect();
    }
    if (this.active && providerChanged) {
      void this.restart();
    }
  }

  private settingsFingerprint(): string {
    return [
      this.settings.realtimeProvider,
      this.settings.realtimeEndpoint,
      this.settings.realtimeModel,
      this.settings.realtimeApiKey,
      String(this.settings.sendScreenFramesToRealtime),
      this.settings.localOmniEndpoint,
    ].join("|");
  }

  /**
   * 语音预连接（不打开麦克风与屏幕流，最长保活 60 秒），用户点击唤醒时直接毫秒级复用。
   */
  preconnect(): void {
    if (this.active || !this.settings.voicePreconnectEnabled) return;
    if (this.settings.realtimeProvider === "local_asr_fallback") return;

    const fp = this.settingsFingerprint();
    if (this.preconnectWs && this.preconnectKey === fp && this.preconnectWs.readyState <= WebSocket.OPEN) {
      return;
    }
    this.disposePreconnect();

    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;
    const codec = createWireCodec(this.settings.realtimeProvider);
    if (codec.validateSettings?.(this.settings)) {
      return;
    }

    let spec: { url: string; protocols: string[] };
    try {
      spec = codec.buildConnectionSpec(this.settings, preset);
    } catch {
      return;
    }

    try {
      const ws = spec.protocols.length > 0 ? new WebSocket(spec.url, spec.protocols) : new WebSocket(spec.url);
      this.preconnectWs = ws;
      this.preconnectCodec = codec;
      this.preconnectKey = fp;
      this.preconnectReady = false;

      ws.onopen = () => {
        for (const frame of codec.encodeHandshake(this.settings, preset)) {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(frame));
        }
        if (this.settings.realtimeProvider !== "minicpm_o_5_5" && this.settings.realtimeProvider !== "local_omni") {
          this.preconnectReady = true;
          this.pushTelemetry(true);
        }
      };
      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
          for (const item of codec.decodeFrame(parsed)) {
            if (item.kind === "lifecycle" && item.event.type === "session.created") {
              this.preconnectReady = true;
              this.pushTelemetry(true);
            }
          }
        } catch {
          // ignore
        }
      };
      ws.onclose = () => {
        if (this.preconnectWs === ws) {
          this.disposePreconnect();
        }
      };
      ws.onerror = () => {
        if (this.preconnectWs === ws) {
          this.disposePreconnect();
        }
      };

      this.preconnectTimer = globalThis.setTimeout(() => {
        this.disposePreconnect();
      }, PRECONNECT_IDLE_TTL_MS);
    } catch {
      this.disposePreconnect();
    }
  }

  private disposePreconnect(): void {
    if (this.preconnectTimer !== null) {
      globalThis.clearTimeout(this.preconnectTimer);
      this.preconnectTimer = null;
    }
    if (this.preconnectWs) {
      const ws = this.preconnectWs;
      this.preconnectWs = null;
      try {
        const closeFrame = this.preconnectCodec?.encodeClose?.();
        if (closeFrame && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify(closeFrame));
        }
        ws.close(1000, "preconnect_idle_release");
      } catch {
        // ignore
      }
    }
    this.preconnectCodec = null;
    this.preconnectReady = false;
    this.preconnectKey = "";
  }

  private disposeStandby(): void {
    this.rotating = false;
    this.standbyReady = false;
    if (this.standbyWs) {
      const ws = this.standbyWs;
      this.standbyWs = null;
      try {
        ws.close(1000, "standby_cancel");
      } catch {
        // ignore
      }
    }
    this.standbyCodec = null;
  }

  async start(): Promise<void> {
    if (this.active) return;
    this.active = true;
    this.lastErrorMsg = null;
    this.contextUsageRatio = 0;
    this.sessionStartedAt = Date.now();
    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;

    if (this.settings.realtimeProvider === "local_asr_fallback") {
      this.disposePreconnect();
      this.actions.onConnectionState("connecting", `正在连接 ${preset.label}...`);
      await this.startLocalAsrFallback();
      return;
    }

    // Reuse warm preconnected socket if config matches & socket is open
    const fp = this.settingsFingerprint();
    if (
      this.preconnectWs &&
      this.preconnectCodec &&
      this.preconnectKey === fp &&
      this.preconnectWs.readyState === WebSocket.OPEN
    ) {
      const warmWs = this.preconnectWs;
      const warmCodec = this.preconnectCodec;
      const alreadyReady = this.preconnectReady;
      if (this.preconnectTimer !== null) {
        globalThis.clearTimeout(this.preconnectTimer);
        this.preconnectTimer = null;
      }
      this.preconnectWs = null;
      this.preconnectCodec = null;
      this.preconnectReady = false;
      this.preconnectKey = "";
      this.attachActiveSocket(warmWs, warmCodec, preset, true, alreadyReady);
      return;
    }

    this.disposePreconnect();
    this.actions.onConnectionState("connecting", `正在连接 ${preset.label}...`);
    await this.startRealtimeSocket(preset);
  }

  stop(): void {
    this.active = false;
    this.mic.stop();
    this.player.flush();
    this.cancelLocalTts();
    this.disposeStandby();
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
    const speakNow = msg.state === "waiting_confirm" && this.shouldSpeakFor("confirm");
    this.injectContextNote(contextText, speakNow);
  }

  private shouldSpeakFor(eventKind: "step" | "completed" | "failed" | "confirm"): boolean {
    const mode = this.speechPreference;
    if (mode === "quiet") return false;
    if (mode === "announce_on_finish") {
      return eventKind === "completed" || eventKind === "failed" || eventKind === "confirm";
    }
    return true;
  }

  private speakLocalTts(text: string): void {
    if (!this.shouldSpeakFor("completed")) return;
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
      const allowSpeak = this.shouldSpeakFor(kind === "failed" ? "failed" : "completed");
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
    const outbound = this.codec.encodeScreenFrame(frame);
    for (const f of outbound) {
      this.sendJson(f);
    }
    // Also mirror latest screen frame to standby codec during handoff warm-up
    if (this.standbyCodec) {
      this.standbyCodec.encodeScreenFrame(frame);
    }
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
    const frames = this.codec.encodeContextNote(text, speakNow);
    for (const f of frames) {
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
      traceId: this.currentTurnTraceId || undefined,
      provider: this.settings.realtimeProvider,
      uplinkRms: Number(this.latestRms.toFixed(4)),
      outboxMs: this.lastOutboxMs !== undefined ? Number(this.lastOutboxMs.toFixed(1)) : undefined,
      ttfaMs: this.lastTtfaMs !== undefined ? Number(this.lastTtfaMs.toFixed(1)) : undefined,
      firstToolCallMs:
        this.lastFirstToolCallMs !== undefined ? Number(this.lastFirstToolCallMs.toFixed(1)) : undefined,
      contextUsageRatio: Number(this.contextUsageRatio.toFixed(4)),
      quietSkipped: this.quietSkippedTotal,
      rotations: this.rotationCount,
      preconnectReady: this.preconnectReady,
    });
  }

  /**
   * 推测性提前委派检测（参考 LivePilot）：
   * 说话持续 >= 3.0s 或说话 >= 1.8s 后出现短停顿且尚未委派/回复时，
   * 发送轻量预提醒并通知后台预热 Planner（不抢占已入队任务，最多 2 次，间隔 >= 3.5s）。
   */
  private evaluateSpeculativeDelegation(micLevel: number): void {
    if (!this.settings.speculativeDelegationEnabled || !this.active || !this.codec?.supportsStandaloneEvents) {
      return;
    }
    const now = Date.now();
    const isTalking = micLevel > 0.08;
    if (isTalking) {
      if (this.speechStartedAt === 0) {
        this.speechStartedAt = now;
        this.remindersInUtterance = 0;
        this.delegatedInUtterance = false;
        this.assistantSpokeInUtterance = false;
        this.firstAudioRecorded = false;
        this.currentTurnTraceId = `tr_${now.toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
        this.actions.onPrewarmPlanner?.();
      }
      this.lastSpeechActiveAt = now;
    }
    if (this.speechStartedAt === 0 || this.pendingConfirmId) return;

    const spokenMs = now - this.speechStartedAt;
    const silenceMs = now - this.lastSpeechActiveAt;
    const sinceReminder = now - this.lastReminderAt;

    if (
      !this.delegatedInUtterance &&
      !this.assistantSpokeInUtterance &&
      this.remindersInUtterance < SPECULATIVE_MAX_REMINDERS &&
      sinceReminder >= SPECULATIVE_RETRY_COOLDOWN_MS &&
      ((spokenMs >= SPECULATIVE_PAUSE_MIN_MS && silenceMs >= 320 && silenceMs <= 1200) ||
        (isTalking && spokenMs >= SPECULATIVE_CONTINUOUS_MS))
    ) {
      this.remindersInUtterance += 1;
      this.lastReminderAt = now;
      this.injectContextNote(
        "[早期意图预判提示] 若已听清明确的第一步安全桌面意图，可立即异步调用 run_cua，否则继续倾听不要打断用户。",
        false
      );
    }

    if (!isTalking && silenceMs > 1800) {
      this.speechStartedAt = 0;
      this.maybePromoteStandbyRotation();
    }
  }

  /**
   * 检查上下文用量是否达到轮转阈值；达到时后台拉取 SQLite handoff 上下文并预热新连接。
   */
  private maybeStartSessionRotation(): void {
    if (
      !this.settings.sessionRotationEnabled ||
      !this.active ||
      this.rotating ||
      this.settings.realtimeProvider === "local_asr_fallback" ||
      this.settings.realtimeProvider === "local_omni"
    ) {
      return;
    }
    const threshold = Math.max(0.45, Math.min(0.95, this.settings.sessionRotationThreshold || 0.8));
    const elapsedRatio = Math.min(1, (Date.now() - this.sessionStartedAt) / (8 * 60_000));
    const effectiveRatio = Math.max(this.contextUsageRatio, elapsedRatio);
    this.contextUsageRatio = effectiveRatio;
    if (effectiveRatio < threshold) return;

    void this.prepareStandbyRotation();
  }

  private async prepareStandbyRotation(): Promise<void> {
    if (this.rotating || !this.active) return;
    this.rotating = true;
    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;

    let handoffPrompt = "";
    try {
      const resp = await fetch(`${this.settings.sidecarUrl.replace(/\/+$/, "")}/v1/memory/handoff`);
      if (resp.ok) {
        const data = (await resp.json()) as { handoffPrompt?: string };
        handoffPrompt = String(data.handoffPrompt || "");
      }
    } catch {
      // continue with empty handoff context
    }
    if (!this.active) {
      this.rotating = false;
      return;
    }

    const nextCodec = createWireCodec(this.settings.realtimeProvider);
    let spec: { url: string; protocols: string[] };
    try {
      spec = nextCodec.buildConnectionSpec(this.settings, preset);
    } catch {
      this.rotating = false;
      return;
    }

    try {
      const ws = spec.protocols.length > 0 ? new WebSocket(spec.url, spec.protocols) : new WebSocket(spec.url);
      this.standbyWs = ws;
      this.standbyCodec = nextCodec;
      this.standbyReady = false;

      ws.onopen = () => {
        for (const frame of nextCodec.encodeHandshake(this.settings, preset, handoffPrompt)) {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(frame));
        }
        if (this.settings.realtimeProvider !== "minicpm_o_5_5") {
          this.standbyReady = true;
          this.maybePromoteStandbyRotation();
        }
      };
      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
          for (const item of nextCodec.decodeFrame(parsed)) {
            if (item.kind === "lifecycle" && item.event.type === "session.created") {
              this.standbyReady = true;
              this.maybePromoteStandbyRotation();
            }
          }
        } catch {
          // ignore
        }
      };
      ws.onerror = () => {
        if (this.standbyWs === ws) this.disposeStandby();
      };
      ws.onclose = () => {
        if (this.standbyWs === ws) this.disposeStandby();
      };
    } catch {
      this.disposeStandby();
    }
  }

  private maybePromoteStandbyRotation(): void {
    if (!this.standbyReady || !this.standbyWs || !this.standbyCodec || !this.active) return;
    // Wait for a natural pause (neither user speaking nor assistant audio playing right now)
    const now = Date.now();
    if (this.speechStartedAt > 0 || now - this.lastAudioOutAt < 1000) return;

    const oldWs = this.ws;
    const oldCodec = this.codec;
    const nextWs = this.standbyWs;
    const nextCodec = this.standbyCodec;

    this.standbyWs = null;
    this.standbyCodec = null;
    this.standbyReady = false;
    this.rotating = false;

    const preset = REALTIME_PRESETS[this.settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;
    this.ws = nextWs;
    this.codec = nextCodec;
    this.contextUsageRatio = 0;
    this.sessionStartedAt = now;
    this.rotationCount += 1;

    this.bindSocketHandlers(nextWs, nextCodec, preset, true);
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
        const events = codec.decodeFrame(parsed);
        for (const item of events) {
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
    // Persist user transcript to SQLite foreground memory asynchronously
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
      this.lastAudioOutAt = Date.now();
      this.assistantSpokeInUtterance = true;
      if (!this.firstAudioRecorded && this.speechStartedAt > 0) {
        this.firstAudioRecorded = true;
        this.lastTtfaMs = Math.max(1, Date.now() - this.speechStartedAt);
        this.pushTelemetry(true);
      }
      if (this.speechPreference === "quiet") {
        return;
      }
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
        this.assistantSpokeInUtterance = true;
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
      this.delegatedInUtterance = true;
      if (this.speechStartedAt > 0) {
        this.lastFirstToolCallMs = Math.max(1, Date.now() - this.speechStartedAt);
      }
      let result: Record<string, unknown>;
      if (item.parseError) {
        result = { accepted: false, error: item.parseError };
      } else {
        result = this.executeNonBlockingTool(item.name, item.args, item.callId);
      }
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
        const pct = ev.progress !== null && ev.progress !== undefined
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

  /** 非阻塞执行前台模型发起的 CUA/Coding 工具调用，立即返回接受回执 */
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

    const traceId = this.currentTurnTraceId || `tr_${Date.now().toString(36)}`;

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
      const kind = args.kind === "coding" ? "coding" : "cua";
      const agent = typeof args.agent === "string" ? args.agent : undefined;
      const taskId = this.actions.onDispatchIntent(message, "auto", { kind, agent, callId, traceId });
      this.activeTaskId = taskId;
      return {
        accepted: true,
        async: true,
        taskId,
        kind,
        message: kind === "coding" ? "已异步委派给本地编程智能体" : "任务已异步提交给后台执行引擎",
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
