import { describe, expect, it } from "vitest";
import {
  DEFAULT_APP_SETTINGS,
  type ConfirmRequestMessage,
  type CursorTargetMessage,
  type ScreenFrameMessage,
  type StatusMessage,
  type TaskEventMessage,
} from "../src/shared/protocol";
import {
  buildSidecarSessionConfig,
  computeFloatingBarHeight,
  deriveStatusBarPresentation,
  FLOATING_BAR_BASE_HEIGHT,
  formatTranscriptCaption,
  isInternalAppName,
  planHotkeyAbort,
  planSidecarMessageEffects,
  planTextSubmission,
  planVoiceToggle,
  reduceVoiceConnectionState,
  resolvePhaseDisplay,
} from "../src/renderer/views/floatingBarLogic";

describe("FloatingBar phase display & status presentation", () => {
  it("resolves all 8 phase states with correct priority and micLevel threshold", () => {
    // 离线优先于一切状态（包括 error 与 acting）
    expect(resolvePhaseDisplay(false, "error", true, 0.9)).toMatchObject({
      label: "SYNC",
      busy: false,
    });
    expect(resolvePhaseDisplay(false, "acting", true, 0.9).label).toBe("SYNC");

    // 引擎核心状态
    expect(resolvePhaseDisplay(true, "error", true, 0.5)).toMatchObject({
      label: "ERROR",
      busy: false,
    });
    expect(resolvePhaseDisplay(true, "waiting_confirm", false, 0)).toMatchObject({
      label: "CONFIRM",
      busy: true,
    });
    expect(resolvePhaseDisplay(true, "planning", false, 0)).toMatchObject({
      label: "PLANNING",
      busy: true,
    });
    expect(resolvePhaseDisplay(true, "acting", true, 0.5)).toMatchObject({
      label: "ACTION",
      busy: true,
    });

    // 空闲/监听态按语音开关与 0.16 麦克风电平阈值切换
    expect(resolvePhaseDisplay(true, "listening", true, 0.16)).toMatchObject({
      label: "LIVE",
      busy: false,
    });
    expect(resolvePhaseDisplay(true, "listening", true, 0.17)).toMatchObject({
      label: "HEARING",
      busy: false,
    });
    expect(resolvePhaseDisplay(true, "idle", false, 0.8)).toMatchObject({
      label: "PAUSED",
      busy: false,
    });
  });

  it("derives status strip visibility, activeApp filtering, placeholder & primary action", () => {
    expect(isInternalAppName("SkyDuplex.exe")).toBe(true);
    expect(isInternalAppName("electron")).toBe(true);
    expect(isInternalAppName("Chrome.exe")).toBe(false);
    expect(isInternalAppName(null)).toBe(false);

    // 忙碌中展示外部 activeApp 与 Stop 按钮
    const acting = deriveStatusBarPresentation({
      sidecarConnected: true,
      engineState: "acting",
      voiceActive: true,
      micLevel: 0.05,
      summary: "点击提交按钮",
      voiceNote: "",
      activeApp: "Chrome",
      inputText: "   ",
      transientCaption: null,
      replyCard: null,
      uipiNotice: null,
    });
    expect(acting.showActiveApp).toBe(true);
    expect(acting.showStatusStrip).toBe(true);
    expect(acting.statusLine).toBe("点击提交按钮");
    expect(acting.primaryAction).toBe("stop");
    expect(acting.placeholder).toContain("纠偏");

    // 忙碌中输入文字切换为 Send 按钮
    const steeringInput = deriveStatusBarPresentation({
      sidecarConnected: true,
      engineState: "planning",
      voiceActive: false,
      micLevel: 0,
      summary: "规划中",
      voiceNote: "",
      activeApp: "SkyDuplex.exe",
      inputText: "点第二个",
      transientCaption: null,
      replyCard: null,
      uipiNotice: null,
    });
    expect(steeringInput.showActiveApp).toBe(false); // 过滤自身应用
    expect(steeringInput.primaryAction).toBe("send");

    // 回答卡片或 UIPI 提示出现时隐藏顶部细长状态胶囊
    const withReply = deriveStatusBarPresentation({
      sidecarConnected: true,
      engineState: "idle",
      voiceActive: true,
      micLevel: 0,
      summary: "",
      voiceNote: "连接中...",
      activeApp: null,
      inputText: "",
      transientCaption: { text: "已完成", done: true },
      replyCard: "这是完整的多行回答",
      uipiNotice: null,
    });
    expect(withReply.showStatusStrip).toBe(false);
    expect(withReply.statusDone).toBe(true);
    expect(withReply.primaryAction).toBe("none");

    // 错误或离线时忽略 transientCaption，强制展示 summary 且 statusDone=false
    const errored = deriveStatusBarPresentation({
      sidecarConnected: true,
      engineState: "error",
      voiceActive: false,
      micLevel: 0,
      summary: "API Key 无效",
      voiceNote: "",
      activeApp: null,
      inputText: "",
      transientCaption: { text: "旧完成提示", done: true },
      replyCard: null,
      uipiNotice: null,
    });
    expect(errored.isErrorOrOffline).toBe(true);
    expect(errored.statusLine).toBe("API Key 无效");
    expect(errored.statusDone).toBe(false);
    expect(errored.showStatusStrip).toBe(true);
  });
});

describe("FloatingBar window height & sidecar session config", () => {
  it("computes adaptive window height for zero, single, and stacked cards", () => {
    expect(computeFloatingBarHeight(false, false, 0, 0)).toBe(FLOATING_BAR_BASE_HEIGHT);
    expect(computeFloatingBarHeight(false, false, 200, 100)).toBe(FLOATING_BAR_BASE_HEIGHT);

    // 小卡片不低于基础高度 92
    expect(computeFloatingBarHeight(true, false, 10, 0)).toBe(92);

    // 单个回答卡片：ceil(64.2)=65 + 76 = 141
    expect(computeFloatingBarHeight(true, false, 64.2, 0)).toBe(141);

    // 仅 UIPI 提示条：ceil(48)=48 + 76 = 124
    expect(computeFloatingBarHeight(false, true, 0, 48)).toBe(124);

    // 两张卡片并存时增加 6px 间距：ceil(80) + ceil(52) + 6 + 76 = 214
    expect(computeFloatingBarHeight(true, true, 80, 52)).toBe(214);
  });

  it("builds session_config with frameStreamEnabled gated by both setting and voice active state", () => {
    const cfg = {
      ...DEFAULT_APP_SETTINGS,
      sendScreenFramesToRealtime: true,
      frameFps: 1.5,
      dryRun: true,
    };
    expect(buildSidecarSessionConfig(cfg, false)).toMatchObject({
      type: "session_config",
      frameStreamEnabled: false,
      frameFps: 1.5,
      dryRun: true,
    });
    expect(buildSidecarSessionConfig(cfg, true).frameStreamEnabled).toBe(true);

    const disabledCfg = { ...cfg, sendScreenFramesToRealtime: false };
    expect(buildSidecarSessionConfig(disabledCfg, true).frameStreamEnabled).toBe(false);
  });
});

describe("FloatingBar voice connection state transitions", () => {
  const settings = { sendScreenFramesToRealtime: true, frameFps: 1.0 };

  it("transitions cleanly across connecting, connected, disconnected and error without clobbering active tasks", () => {
    const connecting = reduceVoiceConnectionState("connecting", "正在加载...", settings);
    expect(connecting.voiceActive).toBe(true);
    expect(connecting.voiceNote).toBe("正在加载...");
    expect(connecting.clearCaption).toBe(false);
    expect(connecting.nextEngineState("idle")).toBe("idle");

    const connected = reduceVoiceConnectionState("connected", "已连接", settings);
    expect(connected.voiceActive).toBe(true);
    expect(connected.voiceNote).toBe("");
    expect(connected.transientCaption).toEqual({ text: "已连接", done: true, durationMs: 4000 });
    expect(connected.nextEngineState("idle")).toBe("listening");
    expect(connected.nextEngineState("error")).toBe("listening");
    // 任务执行中不覆盖为 listening
    expect(connected.nextEngineState("acting")).toBe("acting");
    expect(connected.nextEngineState("planning")).toBe("planning");
    expect(connected.sidecarFrameConfig).toEqual({
      type: "session_config",
      frameStreamEnabled: true,
      frameFps: 1.0,
    });

    const disconnected = reduceVoiceConnectionState("disconnected", "已断开", settings);
    expect(disconnected.voiceActive).toBe(false);
    expect(disconnected.clearCaption).toBe(true);
    expect(disconnected.nextEngineState("listening")).toBe("idle");
    expect(disconnected.nextEngineState("acting")).toBe("acting");
    expect(disconnected.sidecarFrameConfig).toEqual({
      type: "session_config",
      frameStreamEnabled: false,
    });

    const errored = reduceVoiceConnectionState("error", "握手失败", settings);
    expect(errored.voiceActive).toBe(false);
    expect(errored.clearCaption).toBe(true);
    expect(errored.summaryUpdate).toBe("握手失败");
    expect(errored.nextEngineState("listening")).toBe("error");

    const erroredNoDetail = reduceVoiceConnectionState("error", undefined, settings);
    expect(erroredNoDetail.summaryUpdate).toBeUndefined();
    expect(erroredNoDetail.nextEngineState("idle")).toBe("idle");
  });
});

describe("FloatingBar sidecar message routing, UIPI notice & reply card", () => {
  it("handles status messages including UIPI detection and acting blur", () => {
    const statusMsg: StatusMessage = {
      type: "status",
      state: "acting",
      summary: "Windows UIPI blocked: target window runs at High/Admin",
      activeApp: "Taskmgr.exe",
      taskId: "t_99",
      timestamp: Date.now(),
    };
    const eff = planSidecarMessageEffects(statusMsg, true);
    expect(eff.engineState).toBe("acting");
    expect(eff.activeApp).toBe("Taskmgr.exe");
    expect(eff.hasTaskIdUpdate).toBe(true);
    expect(eff.activeTaskId).toBe("t_99");
    expect(eff.shouldBlurFloatingBar).toBe(true);
    expect(eff.uipiAction).toEqual({ kind: "set", text: statusMsg.summary });
    expect(eff.forwardStatusToRealtime).toBe(statusMsg);
  });

  it("gates cursor_target by virtualCursor, forwards confirm_request and screen_frame", () => {
    const cursorMsg: CursorTargetMessage = {
      type: "cursor_target",
      x: 500,
      y: 300,
      nx: 0.5,
      ny: 0.5,
      action: "click",
      timestamp: Date.now(),
    };
    expect(planSidecarMessageEffects(cursorMsg, false)).toEqual({});
    expect(planSidecarMessageEffects(cursorMsg, true).broadcastCursorTarget).toBe(cursorMsg);

    const confirmMsg: ConfirmRequestMessage = {
      type: "confirm_request",
      confirmId: "cfm_7",
      action: "delete_file",
      description: "删除系统目录",
      riskLevel: "critical",
      timestamp: Date.now(),
    };
    expect(planSidecarMessageEffects(confirmMsg, true)).toEqual({
      pendingConfirmId: "cfm_7",
      openConfirmDialog: confirmMsg,
    });

    const frameMsg: ScreenFrameMessage = {
      type: "screen_frame",
      seq: 2,
      width: 1280,
      height: 720,
      mimeType: "image/jpeg",
      data: "AAAA",
      changeRatio: 0.2,
      timestamp: Date.now(),
    };
    expect(planSidecarMessageEffects(frameMsg, true).forwardScreenFrameToRealtime).toBe(frameMsg);
    expect(planSidecarMessageEffects({ type: "pong", timestamp: 1 }, true)).toEqual({});
  });

  it("handles task_event completion, reply card display, UIPI clear & UIPI override", () => {
    // 正常完成带 reply：清空 taskId、清空 UIPI、清空字幕、弹出 12s 回答卡片
    const doneWithReply: TaskEventMessage = {
      type: "task_event",
      taskId: "t_1",
      event: "completed",
      message: "执行完毕",
      reply: "  今天北京晴，24°C  ",
      timestamp: Date.now(),
    };
    const eff1 = planSidecarMessageEffects(doneWithReply, true);
    expect(eff1.hasTaskIdUpdate).toBe(true);
    expect(eff1.activeTaskId).toBeNull();
    expect(eff1.uipiAction).toEqual({ kind: "clear" });
    expect(eff1.clearCaption).toBe(true);
    expect(eff1.replyCard).toEqual({ text: "今天北京晴，24°C", durationMs: 12000 });
    expect(eff1.transientCaption).toBeUndefined();

    // 失败且含 UIPI 拦截信息：清空 taskId、触发 UIPI 提示、展示字幕
    const failedUipi: TaskEventMessage = {
      type: "task_event",
      taskId: "t_2",
      event: "failed",
      message: "Win32 SendInput returned 0 (elevated as Administrator)",
      timestamp: Date.now(),
    };
    const eff2 = planSidecarMessageEffects(failedUipi, true);
    expect(eff2.activeTaskId).toBeNull();
    expect(eff2.uipiAction).toEqual({ kind: "set", text: failedUipi.message });
    expect(eff2.transientCaption).toEqual({ text: failedUipi.message, done: false });

    // step_done 中间步骤不清空 taskId，不清空 UIPI
    const stepEv: TaskEventMessage = {
      type: "task_event",
      taskId: "t_3",
      event: "step_done",
      message: "已打开设置页",
      timestamp: Date.now(),
    };
    const eff3 = planSidecarMessageEffects(stepEv, true);
    expect(eff3.hasTaskIdUpdate).toBeUndefined();
    expect(eff3.uipiAction).toBeUndefined();
    expect(eff3.transientCaption).toEqual({ text: "已打开设置页", done: false });
  });
});

describe("FloatingBar text submission, voice toggle, transcript & hotkey abort", () => {
  it("routes text submission to steer while planning/acting with active task, else dispatches new intent", () => {
    expect(planTextSubmission("   ", "t_1", "acting")).toEqual({ kind: "noop" });

    expect(planTextSubmission("  不对，点左边  ", "t_1", "acting")).toEqual({
      kind: "steer",
      taskId: "t_1",
      text: "不对，点左边",
      caption: "纠偏：不对，点左边",
    });

    expect(planTextSubmission("换成导出 PDF", "t_1", "planning")).toEqual({
      kind: "steer",
      taskId: "t_1",
      text: "换成导出 PDF",
      caption: "纠偏：换成导出 PDF",
    });

    // 无 activeTaskId 或非执行态时一律发起新任务
    expect(planTextSubmission("打开浏览器", null, "acting")).toEqual({
      kind: "intent",
      text: "打开浏览器",
      mode: "auto",
      caption: "你：打开浏览器",
    });
    expect(planTextSubmission("查一下天气", "t_old", "idle")).toEqual({
      kind: "intent",
      text: "查一下天气",
      mode: "auto",
      caption: "你：查一下天气",
    });
  });

  it("formats transcripts, toggles voice state and plans hotkey emergency abort", () => {
    expect(formatTranscriptCaption("user", "  你好  ")).toBe("你：你好");
    expect(formatTranscriptCaption("assistant", "  收到  ")).toBe("AI：收到");
    expect(formatTranscriptCaption("user", "   ")).toBeNull();

    expect(planVoiceToggle(true)).toBe("stop");
    expect(planVoiceToggle(false)).toBe("start");

    expect(planHotkeyAbort("task_55")).toEqual({
      reason: "hotkey_emergency_stop",
      taskId: "task_55",
      clearPendingConfirm: true,
      clearActiveTask: true,
    });
    expect(planHotkeyAbort(null).taskId).toBeUndefined();
  });
});
