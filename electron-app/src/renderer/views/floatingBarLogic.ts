/**
 * FloatingBar 悬浮控制条核心状态派生、消息决策、尺寸计算与输入协调纯逻辑模块
 *
 * 将与 DOM/React 解耦的核心业务逻辑集中于此，供 FloatingBar.tsx 直接复用，
 * 同时便于在 Vitest 环境下进行全路径单元测试。
 */

import {
  isUipiBlockedMessage,
  type AppSettings,
  type ConfirmRequestMessage,
  type CursorTargetMessage,
  type EngineState,
  type ScreenFrameMessage,
  type SessionConfigMessage,
  type SidecarToClientMessage,
  type StatusMessage,
  type TaskEventMessage,
} from "../../shared/protocol";
import type { RealtimeSessionState } from "../realtime/types";

/** 悬浮条收起态基础高度（px） */
export const FLOATING_BAR_BASE_HEIGHT = 92;

export interface PhaseDisplay {
  label: string;
  color: string;
  tint: string;
  border: string;
  busy: boolean;
}

/** 根据 Sidecar 连通性、引擎阶段、语音状态与麦克风电平派生顶部阶段胶囊展示态 */
export function resolvePhaseDisplay(
  sidecarConnected: boolean,
  engineState: EngineState,
  voiceActive: boolean,
  micLevel: number
): PhaseDisplay {
  if (!sidecarConnected) {
    return {
      label: "SYNC",
      color: "var(--ms-amber)",
      tint: "rgba(245, 158, 11, 0.14)",
      border: "rgba(245, 158, 11, 0.55)",
      busy: false,
    };
  }
  if (engineState === "error") {
    return {
      label: "ERROR",
      color: "var(--ms-rose)",
      tint: "rgba(251, 113, 133, 0.15)",
      border: "rgba(251, 113, 133, 0.65)",
      busy: false,
    };
  }
  if (engineState === "waiting_confirm") {
    return {
      label: "CONFIRM",
      color: "var(--ms-amber)",
      tint: "rgba(245, 158, 11, 0.16)",
      border: "rgba(245, 158, 11, 0.72)",
      busy: true,
    };
  }
  if (engineState === "planning") {
    return {
      label: "PLANNING",
      color: "var(--ms-indigo-hi)",
      tint: "rgba(99, 102, 241, 0.16)",
      border: "rgba(99, 102, 241, 0.72)",
      busy: true,
    };
  }
  if (engineState === "acting") {
    return {
      label: "ACTION",
      color: "var(--ms-sky)",
      tint: "rgba(34, 211, 238, 0.16)",
      border: "rgba(34, 211, 238, 0.72)",
      busy: true,
    };
  }
  if (voiceActive) {
    if (micLevel > 0.16) {
      return {
        label: "HEARING",
        color: "var(--ms-sky)",
        tint: "rgba(34, 211, 238, 0.16)",
        border: "rgba(34, 211, 238, 0.72)",
        busy: false,
      };
    }
    return {
      label: "LIVE",
      color: "var(--ms-emerald)",
      tint: "rgba(16, 185, 129, 0.15)",
      border: "rgba(16, 185, 129, 0.68)",
      busy: false,
    };
  }
  return {
    label: "PAUSED",
    color: "var(--ms-muted)",
    tint: "var(--ms-control-bg)",
    border: "var(--ms-border)",
    busy: false,
  };
}

/** 计算悬浮条自适应窗口高度（52px 胶囊 + 10px 内边距 + 8px 间距 + 卡片高度 + 6px 呼吸留白） */
export function computeFloatingBarHeight(
  hasReplyCard: boolean,
  hasUipiNotice: boolean,
  replyCardHeight: number,
  uipiCardHeight: number
): number {
  if (!hasReplyCard && !hasUipiNotice) {
    return FLOATING_BAR_BASE_HEIGHT;
  }
  const replyH = hasReplyCard && replyCardHeight > 0 ? Math.ceil(replyCardHeight) : 0;
  const uipiH = hasUipiNotice && uipiCardHeight > 0 ? Math.ceil(uipiCardHeight) : 0;
  const extraGap = replyH > 0 && uipiH > 0 ? 6 : 0;
  const cardsH = replyH + uipiH + extraGap;
  return Math.max(FLOATING_BAR_BASE_HEIGHT, cardsH + 76);
}

/** 构造同步给 Python Sidecar 的 session_config 消息 */
export function buildSidecarSessionConfig(
  cfg: AppSettings,
  realtimeActive: boolean
): SessionConfigMessage {
  return {
    type: "session_config",
    provider: cfg.backendProvider,
    vlmEndpoint: cfg.vlmEndpoint,
    model: cfg.vlmModel,
    antigravityModel: cfg.antigravityModel,
    apiKey: cfg.vlmApiKey,
    dpiMode: cfg.dpiMode,
    safetyConfirmEnabled: cfg.safetyConfirmEnabled,
    dryRun: cfg.dryRun,
    screenshotMode: cfg.screenshotMode,
    opsGroupEnabled: cfg.opsGroupEnabled,
    plannerPrewarmEnabled: cfg.plannerPrewarmEnabled,
    frameStreamEnabled: cfg.sendScreenFramesToRealtime && realtimeActive,
    frameFps: cfg.frameFps,
  };
}

/** 判断活动应用名称是否为 SkyDuplex / Electron 自身（状态条不展示自身进程名） */
export function isInternalAppName(appName: string | null | undefined): boolean {
  if (!appName) return false;
  return /^(skyduplex|electron)(\.exe)?$/i.test(appName.trim());
}

export interface StatusBarPresentationInput {
  sidecarConnected: boolean;
  engineState: EngineState;
  voiceActive: boolean;
  micLevel: number;
  summary: string;
  voiceNote: string;
  activeApp: string | null;
  inputText: string;
  transientCaption: { text: string; done: boolean } | null;
  replyCard: string | null;
  uipiNotice: string | null;
}

export interface StatusBarPresentation {
  phase: PhaseDisplay;
  hasText: boolean;
  isErrorOrOffline: boolean;
  statusLine: string;
  statusDone: boolean;
  showActiveApp: boolean;
  showStatusStrip: boolean;
  placeholder: string;
  primaryAction: "stop" | "send" | "none";
}

/** 统一派生悬浮条状态胶囊、输入框提示词与主动作按钮展示态 */
export function deriveStatusBarPresentation(
  input: StatusBarPresentationInput
): StatusBarPresentation {
  const phase = resolvePhaseDisplay(
    input.sidecarConnected,
    input.engineState,
    input.voiceActive,
    input.micLevel
  );
  const hasText = input.inputText.trim().length > 0;
  const isErrorOrOffline = !input.sidecarConnected || input.engineState === "error";
  const statusLine = isErrorOrOffline
    ? input.summary
    : input.transientCaption?.text || (phase.busy ? input.summary : input.voiceActive ? input.voiceNote : "");
  const statusDone = !isErrorOrOffline && Boolean(input.transientCaption?.done);
  const showActiveApp = Boolean(
    input.activeApp &&
      phase.busy &&
      !input.transientCaption &&
      !isInternalAppName(input.activeApp)
  );
  const showStatusStrip = Boolean(statusLine) && !input.replyCard && !input.uipiNotice;
  const placeholder = phase.busy
    ? "执行中：输入纠偏指令，或直接开口..."
    : "向 SkyDuplex 提问，或直接开口说话...";
  const primaryAction: "stop" | "send" | "none" =
    phase.busy && !hasText ? "stop" : hasText ? "send" : "none";

  return {
    phase,
    hasText,
    isErrorOrOffline,
    statusLine,
    statusDone,
    showActiveApp,
    showStatusStrip,
    placeholder,
    primaryAction,
  };
}

export interface VoiceConnectionTransition {
  voiceActive: boolean;
  voiceNote: string;
  nextEngineState: (prev: EngineState) => EngineState;
  summaryUpdate?: string;
  transientCaption?: { text: string; done: boolean; durationMs: number };
  clearCaption: boolean;
  sidecarFrameConfig?: SessionConfigMessage;
}

/** 计算实时语音引擎连接状态变更时的 UI 与 Sidecar 帧流副作用 */
export function reduceVoiceConnectionState(
  state: RealtimeSessionState,
  detail: string | undefined,
  settings: Pick<AppSettings, "sendScreenFramesToRealtime" | "frameFps">
): VoiceConnectionTransition {
  const voiceActive = state === "connected" || state === "connecting";

  if (state === "connecting") {
    return {
      voiceActive,
      voiceNote: detail || "",
      nextEngineState: (prev) => prev,
      clearCaption: false,
    };
  }

  if (state === "connected") {
    return {
      voiceActive,
      voiceNote: "",
      nextEngineState: (prev) => (prev === "idle" || prev === "error" ? "listening" : prev),
      transientCaption: detail ? { text: detail, done: true, durationMs: 4000 } : undefined,
      clearCaption: false,
      sidecarFrameConfig: {
        type: "session_config",
        frameStreamEnabled: settings.sendScreenFramesToRealtime,
        frameFps: settings.frameFps,
      },
    };
  }

  if (state === "disconnected") {
    return {
      voiceActive,
      voiceNote: "",
      nextEngineState: (prev) => (prev === "listening" ? "idle" : prev),
      clearCaption: true,
      sidecarFrameConfig: {
        type: "session_config",
        frameStreamEnabled: false,
      },
    };
  }

  // state === "error"
  return {
    voiceActive: false,
    voiceNote: "",
    nextEngineState: (prev) => (detail ? "error" : prev),
    summaryUpdate: detail || undefined,
    clearCaption: true,
  };
}

export interface SidecarMessageEffects {
  engineState?: EngineState;
  summary?: string;
  activeApp?: string | null;
  hasTaskIdUpdate?: boolean;
  activeTaskId?: string | null;
  uipiAction?: { kind: "set"; text: string } | { kind: "clear" };
  shouldBlurFloatingBar?: boolean;
  broadcastCursorTarget?: CursorTargetMessage;
  pendingConfirmId?: string;
  openConfirmDialog?: ConfirmRequestMessage;
  clearCaption?: boolean;
  replyCard?: { text: string; durationMs: number };
  transientCaption?: { text: string; done: boolean };
  forwardStatusToRealtime?: StatusMessage;
  forwardTaskEventToRealtime?: TaskEventMessage;
  forwardScreenFrameToRealtime?: ScreenFrameMessage;
}

/** 规划收到 Python Sidecar 下行消息时悬浮条需要执行的状态更新与桥接动作 */
export function planSidecarMessageEffects(
  msg: SidecarToClientMessage,
  virtualCursor: boolean
): SidecarMessageEffects {
  if (msg.type === "status") {
    const effects: SidecarMessageEffects = {
      engineState: msg.state,
      summary: msg.summary,
      activeApp: msg.activeApp || null,
      shouldBlurFloatingBar: msg.state === "acting",
      forwardStatusToRealtime: msg,
    };
    if (msg.taskId !== undefined) {
      effects.hasTaskIdUpdate = true;
      effects.activeTaskId = msg.taskId || null;
    }
    if (isUipiBlockedMessage(msg.summary)) {
      effects.uipiAction = { kind: "set", text: msg.summary };
    }
    return effects;
  }

  if (msg.type === "cursor_target") {
    return virtualCursor ? { broadcastCursorTarget: msg } : {};
  }

  if (msg.type === "confirm_request") {
    return {
      pendingConfirmId: msg.confirmId,
      openConfirmDialog: msg,
    };
  }

  if (msg.type === "task_event") {
    const kind = msg.event || msg.eventType;
    const effects: SidecarMessageEffects = {
      forwardTaskEventToRealtime: msg,
    };
    if (kind === "completed" || kind === "aborted" || kind === "failed") {
      effects.hasTaskIdUpdate = true;
      effects.activeTaskId = null;
    }
    if (kind === "completed") {
      effects.uipiAction = { kind: "clear" };
    }
    if (isUipiBlockedMessage(msg.message) || isUipiBlockedMessage(msg.reply)) {
      effects.uipiAction = { kind: "set", text: (msg.message || msg.reply || "").trim() };
    }
    const replyText = msg.reply?.trim();
    if (replyText) {
      effects.clearCaption = true;
      effects.replyCard = { text: replyText, durationMs: 12000 };
    } else if (msg.message?.trim()) {
      effects.transientCaption = { text: msg.message, done: kind === "completed" };
    }
    return effects;
  }

  if (msg.type === "screen_frame") {
    return { forwardScreenFrameToRealtime: msg };
  }

  return {};
}

export type TextSubmissionPlan =
  | { kind: "noop" }
  | { kind: "steer"; taskId: string; text: string; caption: string }
  | { kind: "intent"; text: string; mode: "auto"; caption: string };

/** 规划文本提交动作：执行中自动转为中途纠偏，其余状态派发新任务 */
export function planTextSubmission(
  rawInput: string,
  activeTaskId: string | null,
  engineState: EngineState
): TextSubmissionPlan {
  const text = rawInput.trim();
  if (!text) return { kind: "noop" };

  if (activeTaskId && (engineState === "planning" || engineState === "acting")) {
    return {
      kind: "steer",
      taskId: activeTaskId,
      text,
      caption: `纠偏：${text}`,
    };
  }

  return {
    kind: "intent",
    text,
    mode: "auto",
    caption: `你：${text}`,
  };
}

/** 格式化实时语音转写字幕文本 */
export function formatTranscriptCaption(
  role: "user" | "assistant",
  text: string
): string | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  return role === "assistant" ? `AI：${trimmed}` : `你：${trimmed}`;
}

/** 规划全双工语音开关动作 */
export function planVoiceToggle(isActive: boolean): "stop" | "start" {
  return isActive ? "stop" : "start";
}

/** 规划全局热键急停动作 */
export function planHotkeyAbort(activeTaskId: string | null): {
  reason: "hotkey_emergency_stop";
  taskId: string | undefined;
  clearPendingConfirm: true;
  clearActiveTask: true;
} {
  return {
    reason: "hotkey_emergency_stop",
    taskId: activeTaskId || undefined,
    clearPendingConfirm: true,
    clearActiveTask: true,
  };
}
