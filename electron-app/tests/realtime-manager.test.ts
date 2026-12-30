import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_APP_SETTINGS, type AppSettings } from "../src/shared/protocol";

interface CapturedMicCallbacks {
  onPcmChunk: (pcm16: Int16Array, sampleRate: number) => void;
  onFloat32Chunk?: (pcmF32: Float32Array, sampleRate: number) => void;
  onLevel?: (rms: number) => void;
  onSpeechStart?: () => void;
  onError?: (err: string) => void;
}

const micControl = {
  callbacks: null as CapturedMicCallbacks | null,
  startedRate: 0,
  startCalls: 0,
  stopCalls: 0,
  activeBackend: "windows_system_aec" as "windows_system_aec" | "browser_aec" | null,
};

const playerControl = {
  flushCalls: 0,
  enqueuedFloat32: [] as Array<{ length: number; sampleRate: number }>,
  enqueuedPcm16: [] as Array<{ length: number; sampleRate: number }>,
};

vi.mock("../src/renderer/audio/aecMic", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/renderer/audio/aecMic")>();
  class MockMic {
    get activeBackend() {
      return micControl.activeBackend;
    }
    async start(sampleRate: number, callbacks: CapturedMicCallbacks) {
      micControl.startCalls += 1;
      micControl.startedRate = sampleRate;
      micControl.callbacks = callbacks;
    }
    stop() {
      micControl.stopCalls += 1;
      micControl.callbacks = null;
    }
  }
  class MockPlayer {
    flush() {
      playerControl.flushCalls += 1;
    }
    enqueueFloat32(samples: Float32Array, sampleRate = 24000) {
      playerControl.enqueuedFloat32.push({ length: samples.length, sampleRate });
    }
    enqueuePcm16(samples: Int16Array, sampleRate = 24000) {
      playerControl.enqueuedPcm16.push({ length: samples.length, sampleRate });
    }
  }
  return {
    ...actual,
    AecMicrophoneCapture: MockMic,
    PcmAudioPlayer: MockPlayer,
  };
});

import {
  buildMiniCpmO55WsUrl,
  RealtimeVoiceManager,
  type RealtimeBridgeActions,
} from "../src/renderer/realtime/manager";
import { encodeFloat32Base64, int16ToBase64 } from "../src/renderer/audio/aecMic";

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: MockWebSocket[] = [];

  readonly url: string;
  readonly protocols: string | string[] | undefined;
  readyState = MockWebSocket.CONNECTING;
  sent: Array<string | ArrayBuffer> = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev?: unknown) => void) | null = null;
  onclose: ((ev: { code: number; reason?: string }) => void) | null = null;

  constructor(url: string, protocols?: string | string[]) {
    this.url = url;
    this.protocols = protocols;
    MockWebSocket.instances.push(this);
  }

  send(data: string | ArrayBuffer) {
    this.sent.push(data);
  }

  close(code = 1000, reason = "") {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.({ code, reason });
  }

  triggerOpen() {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.();
  }

  triggerMessage(payload: unknown) {
    const data = typeof payload === "string" ? payload : JSON.stringify(payload);
    this.onmessage?.({ data });
  }

  triggerError() {
    this.onerror?.({});
  }

  triggerClose(code = 1006, reason = "") {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.({ code, reason });
  }

  sentJson(): Array<Record<string, unknown>> {
    return this.sent
      .filter((item): item is string => typeof item === "string")
      .map((item) => JSON.parse(item) as Record<string, unknown>);
  }
}

function createActions(): {
  actions: RealtimeBridgeActions;
  spies: {
    onDispatchIntent: ReturnType<typeof vi.fn>;
    onSteerTask: ReturnType<typeof vi.fn>;
    onAbortTask: ReturnType<typeof vi.fn>;
    onConfirmDecision: ReturnType<typeof vi.fn>;
    onTranscript: ReturnType<typeof vi.fn>;
    onMicLevel: ReturnType<typeof vi.fn>;
    onConnectionState: ReturnType<typeof vi.fn>;
  };
} {
  let taskSeq = 0;
  const onDispatchIntent = vi.fn((_intent: string, _mode: "fast" | "auto") => `task_${++taskSeq}`);
  const onSteerTask = vi.fn();
  const onAbortTask = vi.fn();
  const onConfirmDecision = vi.fn();
  const onTranscript = vi.fn();
  const onMicLevel = vi.fn();
  const onConnectionState = vi.fn();
  return {
    actions: {
      onDispatchIntent,
      onSteerTask,
      onAbortTask,
      onConfirmDecision,
      onTranscript,
      onMicLevel,
      onConnectionState,
    },
    spies: {
      onDispatchIntent,
      onSteerTask,
      onAbortTask,
      onConfirmDecision,
      onTranscript,
      onMicLevel,
      onConnectionState,
    },
  };
}

function makeSettings(overrides: Partial<AppSettings> = {}): AppSettings {
  return {
    ...DEFAULT_APP_SETTINGS,
    realtimeApiKey: "mb_test_key_123",
    ...overrides,
  };
}

describe("buildMiniCpmO55WsUrl", () => {
  it("normalizes https/http/bare host URLs to wss/ws realtime endpoints", () => {
    expect(buildMiniCpmO55WsUrl("https://api.modelbest.cn", "MiniCPM-o-5.5", "omni")).toBe(
      "wss://api.modelbest.cn/v1/realtime?model=MiniCPM-o-5.5&mode=omni"
    );
    expect(buildMiniCpmO55WsUrl("https://api.modelbest.cn/v1/", "MiniCPM-o-5.5", "audio")).toBe(
      "wss://api.modelbest.cn/v1/realtime?model=MiniCPM-o-5.5&mode=audio"
    );
    expect(buildMiniCpmO55WsUrl("http://127.0.0.1:8080/v1", "MiniCPM-o-5.5", "omni")).toBe(
      "ws://127.0.0.1:8080/v1/realtime?model=MiniCPM-o-5.5&mode=omni"
    );
    expect(buildMiniCpmO55WsUrl("api.modelbest.ai/v1", "MiniCPM-o-5.5", "audio")).toBe(
      "wss://api.modelbest.ai/v1/realtime?model=MiniCPM-o-5.5&mode=audio"
    );
  });

  it("preserves explicit path and existing query params", () => {
    expect(
      buildMiniCpmO55WsUrl("wss://custom.host/custom/rt?model=CustomM&mode=audio", "MiniCPM-o-5.5", "omni")
    ).toBe("wss://custom.host/custom/rt?model=CustomM&mode=audio");
  });

  it("rejects unsupported URL protocols", () => {
    expect(() => buildMiniCpmO55WsUrl("ftp://api.modelbest.cn/v1", "MiniCPM-o-5.5", "omni")).toThrow(
      /http\(s\):\/\/ 或 ws\(s\):\/\//
    );
  });
});

describe("RealtimeVoiceManager", () => {
  const originalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    MockWebSocket.instances = [];
    micControl.callbacks = null;
    micControl.startedRate = 0;
    micControl.startCalls = 0;
    micControl.stopCalls = 0;
    micControl.activeBackend = "windows_system_aec";
    playerControl.flushCalls = 0;
    playerControl.enqueuedFloat32 = [];
    playerControl.enqueuedPcm16 = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
  });

  afterEach(() => {
    vi.stubGlobal("WebSocket", originalWebSocket);
    vi.useRealTimers();
  });

  describe("MiniCPM-o 5.5 FC Duplex flow", () => {
    it("fails fast on missing or invalid API key without opening WebSocket", async () => {
      const { actions, spies } = createActions();
      const mgrEmpty = new RealtimeVoiceManager(makeSettings({ realtimeApiKey: "   " }), actions);
      await mgrEmpty.start();
      expect(MockWebSocket.instances).toHaveLength(0);
      expect(mgrEmpty.isActive).toBe(false);
      expect(spies.onConnectionState).toHaveBeenLastCalledWith("error", expect.stringContaining("API Key"));

      const mgrBad = new RealtimeVoiceManager(makeSettings({ realtimeApiKey: "bad key\n123" }), actions);
      await mgrBad.start();
      expect(MockWebSocket.instances).toHaveLength(0);
      expect(mgrBad.isActive).toBe(false);
      expect(spies.onConnectionState).toHaveBeenLastCalledWith("error", expect.stringContaining("无效字符"));
    });

    it("completes handshake, streams 1s Float32 units, handles spoken audio, listen flush, tool call dedup & close", async () => {
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({ realtimeApiKey: "Bearer mb_secret_99", sendScreenFramesToRealtime: false }),
        actions
      );

      await mgr.start();
      expect(MockWebSocket.instances).toHaveLength(1);
      const ws = MockWebSocket.instances[0];
      expect(ws.url).toContain("mode=audio");
      expect(ws.protocols).toEqual(["map.realtime", "map-api-key.mb_secret_99"]);

      ws.triggerOpen();
      const initMsg = ws.sentJson()[0];
      expect(initMsg.type).toBe("session.init");
      expect((initMsg.payload as Record<string, unknown>).fc_duplex).toBe(true);

      // Ignore legacy queue_done, then transition on session.created
      ws.triggerMessage({ type: "session.queue_done" });
      ws.triggerMessage({ type: "session.created" });
      expect(spies.onConnectionState).toHaveBeenLastCalledWith(
        "connected",
        expect.stringContaining("纯音频")
      );

      // Native full-duplex must NOT flush or send response.cancel on mic speechStart
      micControl.callbacks?.onSpeechStart?.();
      expect(playerControl.flushCalls).toBe(0);
      expect(ws.sentJson().some((m) => m.type === "response.cancel")).toBe(false);

      // Feed 20,000 samples across two chunks -> should emit exactly one 16,000-sample unit
      micControl.callbacks?.onFloat32Chunk?.(new Float32Array(10000).fill(0.2), 16000);
      expect(ws.sentJson().filter((m) => m.type === "input.append")).toHaveLength(0);
      micControl.callbacks?.onFloat32Chunk?.(new Float32Array(10000).fill(-0.1), 16000);
      const appends = ws.sentJson().filter((m) => m.type === "input.append");
      expect(appends).toHaveLength(1);
      expect((appends[0].input as Record<string, unknown>).input_id).toBe("unit_000000");

      // Tool call dispatch + deduplication
      ws.triggerMessage({
        type: "response.tool_call.done",
        tool_call_id: "tc_1",
        call: { name: "run_cua", arguments: JSON.stringify({ intent: "打开设置", mode: "auto" }) },
      });
      ws.triggerMessage({
        type: "response.tool_call.done",
        tool_call_id: "tc_1",
        call: { name: "run_cua", arguments: JSON.stringify({ intent: "重复调用" }) },
      });
      expect(spies.onDispatchIntent).toHaveBeenCalledTimes(1);
      expect(spies.onDispatchIntent).toHaveBeenCalledWith(
        "打开设置",
        "auto",
        expect.objectContaining({ kind: "cua", callId: "tc_1" })
      );
      const toolResults = ws.sentJson().filter((m) => m.type === "input.tool_result");
      expect(toolResults).toHaveLength(1);
      expect(toolResults[0].tool_call_id).toBe("tc_1");
      expect(JSON.parse(String(toolResults[0].content))).toMatchObject({
        accepted: true,
        async: true,
        taskId: "task_1",
      });

      // Tool call parse error forwarding
      ws.triggerMessage({
        type: "response.tool_call.done",
        tool_call_id: "tc_err",
        error: { code: "bad_json", message: "invalid tool args" },
      });
      const errRes = ws.sentJson().find((m) => m.tool_call_id === "tc_err");
      expect(JSON.parse(String(errRes?.content))).toEqual({
        accepted: false,
        error: "invalid tool args",
      });

      // Spoken delta text + Float32 audio
      const sampleAudio = encodeFloat32Base64(new Float32Array([0.1, -0.2, 0.3, -0.4]));
      ws.triggerMessage({
        type: "response.spoken.delta",
        steps: [{ kind: "text", text: "好的，" }, { kind: "text", text: "正在打开" }],
        audio: sampleAudio,
        sample_rate: 24000,
      });
      expect(spies.onTranscript).toHaveBeenLastCalledWith("assistant", "好的，正在打开");
      expect(playerControl.enqueuedFloat32).toEqual([{ length: 4, sampleRate: 24000 }]);

      // Barge-in listen end flushes audio player
      ws.triggerMessage({ type: "response.spoken.end", reason: "listen" });
      expect(playerControl.flushCalls).toBe(1);

      // Graceful stop sends session.close
      mgr.stop();
      expect(ws.sentJson().some((m) => m.type === "session.close")).toBe(true);
      expect(mgr.isActive).toBe(false);
    });

    it("reports 1006 handshake rejection and server error events", async () => {
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(makeSettings(), actions);
      await mgr.start();
      const ws = MockWebSocket.instances[0];
      ws.triggerClose(1006);
      expect(spies.onConnectionState).toHaveBeenLastCalledWith("error", expect.stringContaining("握手被拒绝"));
      expect(mgr.isActive).toBe(false);

      await mgr.start();
      const ws2 = MockWebSocket.instances[1];
      ws2.triggerOpen();
      ws2.triggerMessage({ type: "error", error: { code: "quota_exceeded", message: "余额不足" } });
      expect(spies.onConnectionState).toHaveBeenLastCalledWith("error", "MiniCPM-o 5.5 错误 (quota_exceeded)：余额不足");
    });
  });

  describe("OpenAI / Qwen / GLM Realtime protocols", () => {
    it("sends session.update, supports barge-in cancel & async function calling", async () => {
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({
          realtimeProvider: "openai_realtime",
          realtimeEndpoint: "wss://api.openai.com/v1/realtime",
          realtimeModel: "gpt-4o-realtime-preview",
          realtimeApiKey: "sk-openai-123",
        }),
        actions
      );

      await mgr.start();
      const ws = MockWebSocket.instances[0];
      expect(ws.protocols).toEqual([
        "realtime",
        "openai-insecure-api-key.sk-openai-123",
        "openai-beta.realtime-v1",
      ]);

      ws.triggerOpen();
      expect(ws.sentJson()[0].type).toBe("session.update");

      // Speech start barge-in flushes player AND sends response.cancel
      micControl.callbacks?.onSpeechStart?.();
      expect(playerControl.flushCalls).toBe(1);
      expect(ws.sentJson().some((m) => m.type === "response.cancel")).toBe(true);

      // Server-side speech_started also flushes player
      ws.triggerMessage({ type: "input_audio_buffer.speech_started" });
      expect(playerControl.flushCalls).toBe(2);

      // Audio delta & transcript
      const pcmB64 = int16ToBase64(new Int16Array([100, -100, 200]));
      ws.triggerMessage({ type: "response.audio.delta", delta: pcmB64 });
      expect(playerControl.enqueuedPcm16).toEqual([{ length: 3, sampleRate: 24000 }]);
      ws.triggerMessage({
        type: "conversation.item.input_audio_transcription.completed",
        transcript: "帮我滚动到底部",
      });
      expect(spies.onTranscript).toHaveBeenLastCalledWith("user", "帮我滚动到底部");

      // Async tool calls: run_cua -> steer_cua -> confirm_cua -> stop_cua
      ws.triggerMessage({
        type: "response.function_call_arguments.done",
        call_id: "call_1",
        name: "run_cua",
        arguments: JSON.stringify({ intent: "向下滚动", mode: "fast" }),
      });
      expect(spies.onDispatchIntent).toHaveBeenCalledWith(
        "向下滚动",
        "fast",
        expect.objectContaining({ kind: "cua", callId: "call_1" })
      );
      expect(ws.sentJson().some((m) => m.type === "conversation.item.create")).toBe(true);
      expect(ws.sentJson().some((m) => m.type === "response.create")).toBe(true);

      ws.triggerMessage({
        type: "response.function_call_arguments.done",
        call_id: "call_2",
        name: "steer_cua",
        arguments: JSON.stringify({ feedback: "停在第二个结果" }),
      });
      expect(spies.onSteerTask).toHaveBeenCalledWith("task_1", "停在第二个结果");

      mgr.setPendingConfirm("cfm_42");
      ws.triggerMessage({
        type: "response.function_call_arguments.done",
        call_id: "call_3",
        name: "confirm_cua",
        arguments: JSON.stringify({ approved: true }),
      });
      expect(spies.onConfirmDecision).toHaveBeenCalledWith("cfm_42", true, "allow_once");

      ws.triggerMessage({
        type: "response.function_call_arguments.done",
        call_id: "call_4",
        name: "stop_cua",
        arguments: JSON.stringify({ reason: "用户喊停" }),
      });
      expect(spies.onAbortTask).toHaveBeenCalledWith("用户喊停");
    });
  });

  describe("Gemini Live, Local Omni & Local ASR Fallback", () => {
    it("handles Gemini Live setup, toolCall roundtrip, barge-in and video frames", async () => {
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({
          realtimeProvider: "gemini_live_1",
          realtimeEndpoint: "wss://generativelanguage.googleapis.com/ws/test",
          realtimeModel: "gemini-live-2.5-flash-preview",
          realtimeApiKey: "gm-key-1",
          sendScreenFramesToRealtime: true,
        }),
        actions
      );

      await mgr.start();
      const ws = MockWebSocket.instances[0];
      expect(ws.url).toContain("key=gm-key-1");
      ws.triggerOpen();
      expect(ws.sentJson()[0]).toHaveProperty("setup");

      // Mic barge-in flushes player but does NOT send OpenAI response.cancel
      micControl.callbacks?.onSpeechStart?.();
      expect(playerControl.flushCalls).toBe(1);
      expect(ws.sentJson().some((m) => m.type === "response.cancel")).toBe(false);

      // Server interrupted flushes player
      ws.triggerMessage({ serverContent: { interrupted: true } });
      expect(playerControl.flushCalls).toBe(2);

      // Tool call roundtrip (steer_cua without active task falls back to new intent)
      ws.triggerMessage({
        toolCall: {
          functionCalls: [{ id: "fc_1", name: "steer_cua", args: { feedback: "点右上角关闭" } }],
        },
      });
      expect(spies.onDispatchIntent).toHaveBeenCalledWith(
        "点右上角关闭",
        "auto",
        expect.objectContaining({ kind: "cua", callId: "fc_1" })
      );
      const toolResp = ws.sentJson().find((m) => "toolResponse" in m);
      expect(toolResp).toBeDefined();

      // Screen frame forwarding
      mgr.forwardScreenFrame({
        type: "screen_frame",
        seq: 1,
        width: 1280,
        height: 720,
        mimeType: "image/jpeg",
        data: "ZmFrZQ==",
        changeRatio: 0.4,
        timestamp: Date.now(),
      });
      expect(ws.sentJson().some((m) => "realtimeInput" in m)).toBe(true);
    });

    it("handles local_omni loading progress, ready state, tool_call and suppresses cloud task reports", async () => {
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({ realtimeProvider: "local_omni", localOmniEndpoint: "ws://127.0.0.1:8790/v1/local-omni/ws" }),
        actions
      );

      await mgr.start();
      const ws = MockWebSocket.instances[0];
      ws.triggerOpen();
      expect(ws.sentJson()[0].type).toBe("session.init");

      ws.triggerMessage({ type: "session.loading", progress: 0.65, stage: "加载权重" });
      expect(spies.onConnectionState).toHaveBeenLastCalledWith("connecting", "加载权重 (65%)");

      ws.triggerMessage({ type: "session.created" });
      expect(spies.onConnectionState).toHaveBeenLastCalledWith(
        "connected",
        expect.stringContaining("系统级回声消除已开启")
      );

      ws.triggerMessage({ type: "user_transcript", text: "你好" });
      expect(spies.onTranscript).toHaveBeenLastCalledWith("user", "你好");

      ws.triggerMessage({ type: "tool_call", name: "run_cua", arguments: { intent: "打开记事本" } });
      expect(spies.onDispatchIntent).toHaveBeenCalledWith(
        "打开记事本",
        "auto",
        expect.objectContaining({ kind: "cua" })
      );

      const sentBefore = ws.sent.length;
      mgr.notifyTaskEvent({
        type: "task_event",
        taskId: "task_1",
        event: "completed",
        message: "已完成",
        reply: "记事本已打开",
        timestamp: Date.now(),
      });
      expect(ws.sent.length).toBe(sentBefore);
    });

    it("handles local_asr_fallback binary PCM streaming and asr.final events", async () => {
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({ realtimeProvider: "local_asr_fallback", sidecarUrl: "http://127.0.0.1:8790" }),
        actions
      );

      await mgr.start();
      const ws = MockWebSocket.instances[0];
      expect(ws.url).toBe("ws://127.0.0.1:8790/v1/stream");
      ws.triggerOpen();

      micControl.callbacks?.onPcmChunk(new Int16Array([1, 2, 3, 4]), 16000);
      expect(ws.sent.some((chunk) => chunk instanceof ArrayBuffer)).toBe(true);

      ws.triggerMessage({ type: "asr.final", data: { text: "截个图" } });
      expect(spies.onTranscript).toHaveBeenLastCalledWith("user", "截个图");

      ws.triggerClose(1006);
      expect(mgr.isActive).toBe(false);
      expect(spies.onConnectionState).toHaveBeenLastCalledWith("disconnected", "本地 ASR 连接已断开");
    });
  });

  describe("Context sync throttling & settings hot-restart", () => {
    it("deduplicates and throttles sidecar status updates except error/waiting_confirm", async () => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
      const { actions } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({ realtimeProvider: "minicpm_o_5_5", sendScreenFramesToRealtime: false }),
        actions
      );
      await mgr.start();
      const ws = MockWebSocket.instances[0];
      ws.triggerOpen();
      ws.triggerMessage({ type: "session.created" });

      mgr.notifySidecarStatus({
        type: "status",
        state: "planning",
        summary: "分析桌面",
        activeApp: "Chrome",
        timestamp: Date.now(),
      });
      expect(ws.sentJson().filter((m) => m.type === "input.standalone_event")).toHaveLength(1);

      // Duplicate summary ignored
      mgr.notifySidecarStatus({
        type: "status",
        state: "planning",
        summary: "分析桌面",
        activeApp: "Chrome",
        timestamp: Date.now(),
      });
      expect(ws.sentJson().filter((m) => m.type === "input.standalone_event")).toHaveLength(1);

      // Different summary within 2.5s throttled for non-critical state
      vi.advanceTimersByTime(1000);
      mgr.notifySidecarStatus({
        type: "status",
        state: "acting",
        summary: "点击按钮",
        activeApp: "Chrome",
        timestamp: Date.now(),
      });
      expect(ws.sentJson().filter((m) => m.type === "input.standalone_event")).toHaveLength(1);

      // waiting_confirm bypasses throttle immediately
      mgr.notifySidecarStatus({
        type: "status",
        state: "waiting_confirm",
        summary: "等待高危确认",
        activeApp: "Chrome",
        timestamp: Date.now(),
      });
      expect(ws.sentJson().filter((m) => m.type === "input.standalone_event")).toHaveLength(2);
    });

    it("restarts active session when provider or key changes, ignores unrelated changes", async () => {
      const { actions } = createActions();
      const base = makeSettings({ realtimeProvider: "minicpm_o_5_5" });
      const mgr = new RealtimeVoiceManager(base, actions);
      await mgr.start();
      expect(MockWebSocket.instances).toHaveLength(1);

      // Unrelated setting change does not restart
      mgr.updateSettings({ ...base, wakeHotkey: "Alt+Space" });
      expect(MockWebSocket.instances).toHaveLength(1);

      // Provider change triggers restart
      mgr.updateSettings({ ...base, realtimeProvider: "qwen_omni_realtime" });
      expect(MockWebSocket.instances).toHaveLength(2);
    });
  });

  describe("Architecture upgrades: preconnect, delegate_task, tiered confirm & speech preference", () => {
    it("supports delegate_task (coding agent) and tiered confirm_cua decisions", async () => {
      const onSpeechPreferenceChange = vi.fn();
      const { actions, spies } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({
          realtimeProvider: "openai_realtime",
          realtimeEndpoint: "wss://api.openai.com/v1/realtime",
          realtimeModel: "gpt-4o-realtime-preview",
          realtimeApiKey: "sk-openai-123",
        }),
        { ...actions, onSpeechPreferenceChange }
      );
      await mgr.start();
      const ws = MockWebSocket.instances[0];
      ws.triggerOpen();

      // delegate_task with kind="coding"
      ws.triggerMessage({
        type: "response.function_call_arguments.done",
        call_id: "call_code_1",
        name: "delegate_task",
        arguments: JSON.stringify({ message: "修复登录单测", kind: "coding", agent: "codex" }),
      });
      expect(spies.onDispatchIntent).toHaveBeenCalledWith(
        "修复登录单测",
        "auto",
        expect.objectContaining({ kind: "coding", agent: "codex", callId: "call_code_1" })
      );

      // confirm_cua with allow_session decision
      mgr.setPendingConfirm("cfm_tier_1");
      ws.triggerMessage({
        type: "response.function_call_arguments.done",
        call_id: "call_cfm_1",
        name: "confirm_cua",
        arguments: JSON.stringify({ approved: true, decision: "allow_session" }),
      });
      expect(spies.onConfirmDecision).toHaveBeenCalledWith("cfm_tier_1", true, "allow_session");

      // Speech preference voice commands
      ws.triggerMessage({
        type: "conversation.item.input_audio_transcription.completed",
        transcript: "先别说话",
      });
      expect(onSpeechPreferenceChange).toHaveBeenLastCalledWith("quiet");

      ws.triggerMessage({
        type: "conversation.item.input_audio_transcription.completed",
        transcript: "恢复默认",
      });
      expect(onSpeechPreferenceChange).toHaveBeenLastCalledWith("default");
    });

    it("reuses warm preconnected WebSocket on start()", async () => {
      const { actions } = createActions();
      const mgr = new RealtimeVoiceManager(
        makeSettings({
          realtimeProvider: "minicpm_o_5_5",
          sendScreenFramesToRealtime: false,
          voicePreconnectEnabled: true,
        }),
        actions
      );
      mgr.preconnect();
      expect(MockWebSocket.instances).toHaveLength(1);
      const warmWs = MockWebSocket.instances[0];
      warmWs.triggerOpen();
      warmWs.triggerMessage({ type: "session.created" });

      await mgr.start();
      // Should adopt the preconnected socket instead of creating a second one
      expect(MockWebSocket.instances).toHaveLength(1);
      expect(mgr.isActive).toBe(true);
      mgr.stop();
    });
  });
});
