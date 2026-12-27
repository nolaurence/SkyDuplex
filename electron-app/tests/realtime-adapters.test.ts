import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_APP_SETTINGS, type AppSettings, type ScreenFrameMessage } from "../src/shared/protocol";
import { encodeFloat32Base64, int16ToBase64 } from "../src/renderer/audio/aecMic";
import {
  buildMiniCpmO55WsUrl,
  createRealtimeAdapter,
  GeminiLiveAdapter,
  GlmRealtimeAdapter,
  LocalAsrAdapter,
  LocalOmniAdapter,
  MiniCpmO55Adapter,
  OpenAiRealtimeAdapter,
  QwenOmniAdapter,
} from "../src/renderer/realtime/adapters";
import { REALTIME_PRESETS } from "../src/renderer/realtime/presets";
import {
  executeNonBlockingCuaTool,
  normalizeApiKey,
  parseToolArguments,
  type CuaToolExecutionState,
} from "../src/renderer/realtime/tools";
import type {
  AdapterHostContext,
  RealtimeBridgeActions,
  RealtimeSessionState,
} from "../src/renderer/realtime/types";

interface FakeHostHarness {
  ctx: AdapterHostContext;
  sentJson: Array<Record<string, unknown>>;
  sentBinary: ArrayBufferLike[];
  flushed: number;
  enqueuedFloat32: Array<{ samples: Float32Array; sampleRate?: number }>;
  enqueuedPcm16: Array<{ samples: Int16Array; sampleRate?: number }>;
  stateHistory: Array<{ state: RealtimeSessionState; detail?: string }>;
  transcripts: Array<{ role: "user" | "assistant"; text: string }>;
  toolState: CuaToolExecutionState;
  setSocketOpen: (open: boolean) => void;
  setMicBackend: (backend: "windows_system_aec" | "browser_aec" | null) => void;
  spies: {
    onDispatchIntent: ReturnType<typeof vi.fn>;
    onSteerTask: ReturnType<typeof vi.fn>;
    onAbortTask: ReturnType<typeof vi.fn>;
    onConfirmDecision: ReturnType<typeof vi.fn>;
  };
}

function createHostHarness(overrides: Partial<AppSettings> = {}): FakeHostHarness {
  const settings: AppSettings = {
    ...DEFAULT_APP_SETTINGS,
    realtimeApiKey: "test_api_key_xyz",
    ...overrides,
  };
  const preset = REALTIME_PRESETS[settings.realtimeProvider];
  const sentJson: Array<Record<string, unknown>> = [];
  const sentBinary: ArrayBufferLike[] = [];
  const enqueuedFloat32: Array<{ samples: Float32Array; sampleRate?: number }> = [];
  const enqueuedPcm16: Array<{ samples: Int16Array; sampleRate?: number }> = [];
  const stateHistory: Array<{ state: RealtimeSessionState; detail?: string }> = [];
  const transcripts: Array<{ role: "user" | "assistant"; text: string }> = [];
  const toolState: CuaToolExecutionState = { activeTaskId: null, pendingConfirmId: null };

  let taskSeq = 0;
  let socketOpen = true;
  let micBackend: "windows_system_aec" | "browser_aec" | null = "windows_system_aec";
  let lastError: string | null = null;
  let flushed = 0;

  const onDispatchIntent = vi.fn((_intent: string, _mode: "fast" | "auto") => `task_${++taskSeq}`);
  const onSteerTask = vi.fn();
  const onAbortTask = vi.fn();
  const onConfirmDecision = vi.fn();

  const actions: RealtimeBridgeActions = {
    onDispatchIntent,
    onSteerTask,
    onAbortTask,
    onConfirmDecision,
    onTranscript: (role, text) => transcripts.push({ role, text }),
    onMicLevel: vi.fn(),
    onConnectionState: (state, detail) => stateHistory.push({ state, detail }),
  };

  const harness: FakeHostHarness = {
    sentJson,
    sentBinary,
    get flushed() {
      return flushed;
    },
    enqueuedFloat32,
    enqueuedPcm16,
    stateHistory,
    transcripts,
    toolState,
    setSocketOpen: (open: boolean) => {
      socketOpen = open;
    },
    setMicBackend: (backend) => {
      micBackend = backend;
    },
    spies: {
      onDispatchIntent,
      onSteerTask,
      onAbortTask,
      onConfirmDecision,
    },
    ctx: {
      settings,
      preset,
      actions,
      get micBackend() {
        return micBackend;
      },
      isSocketOpen: () => socketOpen,
      sendJson: (payload) => {
        if (socketOpen) sentJson.push(payload);
      },
      sendBinary: (buffer) => {
        if (socketOpen) sentBinary.push(buffer);
      },
      flushPlayer: () => {
        flushed += 1;
      },
      enqueueFloat32: (samples, sampleRate) => {
        enqueuedFloat32.push({ samples, sampleRate });
      },
      enqueuePcm16: (samples, sampleRate) => {
        enqueuedPcm16.push({ samples, sampleRate });
      },
      executeTool: (name, argsRaw) => executeNonBlockingCuaTool(name, argsRaw, actions, toolState),
      setError: (message) => {
        lastError = message;
      },
      getError: () => lastError,
      reportConnectionState: (state, detail) => {
        stateHistory.push({ state, detail });
      },
    },
  };

  return harness;
}

const SAMPLE_FRAME: ScreenFrameMessage = {
  type: "screen_frame",
  seq: 1,
  width: 1920,
  height: 1080,
  mimeType: "image/jpeg",
  data: "aGVsbG8=",
  changeRatio: 0.35,
  timestamp: 1700000000000,
};

describe("realtime/tools & adapter factory", () => {
  it("normalizes API keys and parses malformed or object tool arguments safely", () => {
    expect(normalizeApiKey("  Bearer sk-abc123  ")).toBe("sk-abc123");
    expect(normalizeApiKey("bearer   mb_999")).toBe("mb_999");
    expect(normalizeApiKey("")).toBe("");
    expect(normalizeApiKey(undefined)).toBe("");

    expect(parseToolArguments('{"intent":"打开微信"}')).toEqual({ intent: "打开微信" });
    expect(parseToolArguments("{invalid-json")).toEqual({});
    expect(parseToolArguments("null")).toEqual({});
    expect(parseToolArguments({ feedback: "点左边" })).toEqual({ feedback: "点左边" });
  });

  it("executes all 4 CUA tools synchronously without blocking and handles edge cases", () => {
    const h = createHostHarness();
    // 空 intent 拒绝
    expect(h.ctx.executeTool("run_cua", { intent: "   " })).toEqual({
      accepted: false,
      error: "empty_intent",
    });

    // run_cua 正常异步派发
    expect(h.ctx.executeTool("run_cua", { intent: "打开设置", mode: "fast" })).toMatchObject({
      accepted: true,
      async: true,
      taskId: "task_1",
    });
    expect(h.spies.onDispatchIntent).toHaveBeenCalledWith("打开设置", "fast");
    expect(h.toolState.activeTaskId).toBe("task_1");

    // steer_cua 使用当前 activeTaskId
    expect(h.ctx.executeTool("steer_cua", { feedback: "往上滚一点" })).toMatchObject({
      accepted: true,
      taskId: "task_1",
    });
    expect(h.spies.onSteerTask).toHaveBeenCalledWith("task_1", "往上滚一点");

    // steer_cua 无活动任务时回退为新任务
    h.toolState.activeTaskId = null;
    expect(h.ctx.executeTool("steer_cua", { feedback: "打开日历" })).toMatchObject({
      accepted: true,
      async: true,
      taskId: "task_2",
    });
    expect(h.spies.onDispatchIntent).toHaveBeenLastCalledWith("打开日历", "auto");

    // confirm_cua 无挂起确认时返回错误；有挂起确认时放行并清空
    expect(h.ctx.executeTool("confirm_cua", { approved: true })).toEqual({
      accepted: false,
      error: "no_pending_confirm",
    });
    h.toolState.pendingConfirmId = "cfm_88";
    expect(h.ctx.executeTool("confirm_cua", { approved: false })).toEqual({
      accepted: true,
      confirmId: "cfm_88",
      approved: false,
    });
    expect(h.spies.onConfirmDecision).toHaveBeenCalledWith("cfm_88", false);
    expect(h.toolState.pendingConfirmId).toBeNull();

    // stop_cua 默认停止原因
    expect(h.ctx.executeTool("stop_cua", {})).toMatchObject({ accepted: true });
    expect(h.spies.onAbortTask).toHaveBeenCalledWith("voice_stop");

    // 未知工具名
    expect(h.ctx.executeTool("unknown_fn", {})).toEqual({
      accepted: false,
      error: "unknown_tool:unknown_fn",
    });
  });

  it("instantiates the matching adapter for all 7 providers via createRealtimeAdapter", () => {
    expect(createRealtimeAdapter("minicpm_o_5_5")).toBeInstanceOf(MiniCpmO55Adapter);
    expect(createRealtimeAdapter("qwen_omni_realtime")).toBeInstanceOf(QwenOmniAdapter);
    expect(createRealtimeAdapter("glm_realtime")).toBeInstanceOf(GlmRealtimeAdapter);
    expect(createRealtimeAdapter("openai_realtime")).toBeInstanceOf(OpenAiRealtimeAdapter);
    expect(createRealtimeAdapter("gemini_live_1")).toBeInstanceOf(GeminiLiveAdapter);
    expect(createRealtimeAdapter("local_omni")).toBeInstanceOf(LocalOmniAdapter);
    expect(createRealtimeAdapter("local_asr_fallback")).toBeInstanceOf(LocalAsrAdapter);
  });
});

describe("1. MiniCpmO55Adapter", () => {
  const originalDocument = globalThis.document;
  const originalImage = globalThis.Image;

  beforeEach(() => {
    // 模拟 Canvas 与 Image 以验证 omni 模式下 640x360 占位帧与画面缩放链路
    const fakeCtx = {
      fillStyle: "",
      fillRect: vi.fn(),
      drawImage: vi.fn(),
    };
    const fakeCanvas = {
      width: 0,
      height: 0,
      getContext: vi.fn(() => fakeCtx),
      toDataURL: vi.fn(() => "data:image/jpeg;base64,RkFLRV9GUkFNRQ=="),
    };
    vi.stubGlobal("document", {
      createElement: vi.fn(() => fakeCanvas),
    });
    class FakeImage {
      width = 1280;
      height = 720;
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      set src(_val: string) {
        this.onload?.();
      }
    }
    vi.stubGlobal("Image", FakeImage);
  });

  afterEach(() => {
    vi.stubGlobal("document", originalDocument);
    vi.stubGlobal("Image", originalImage);
  });

  it("validates API key, builds URL/subprotocols, sends FC session.init & packages 1s omni units with video frame", () => {
    const adapter = new MiniCpmO55Adapter();
    expect(buildMiniCpmO55WsUrl("", "", "omni")).toBe(
      "wss://api.modelbest.cn/v1/realtime?model=MiniCPM-o-5.5&mode=omni"
    );

    const hBad = createHostHarness({ realtimeProvider: "minicpm_o_5_5", realtimeApiKey: "bad key" });
    expect(adapter.validateBeforeConnect(hBad.ctx)).toContain("无效字符");

    const h = createHostHarness({
      realtimeProvider: "minicpm_o_5_5",
      realtimeEndpoint: "https://api.modelbest.ai/v1",
      realtimeModel: "MiniCPM-o-5.5",
      realtimeApiKey: "Bearer mb_live_777",
      sendScreenFramesToRealtime: true,
    });
    expect(adapter.validateBeforeConnect(h.ctx)).toBeNull();
    adapter.prepareConnect(h.ctx);
    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe("wss://api.modelbest.ai/v1/realtime?model=MiniCPM-o-5.5&mode=omni");
    expect(cfg.protocols).toEqual(["map.realtime", "map-api-key.mb_live_777"]);
    expect(cfg.sampleRate).toBe(16000);

    // 建连握手
    adapter.onSocketOpen(h.ctx);
    expect(h.sentJson[0]).toMatchObject({
      type: "session.init",
      payload: { fc_duplex: true, generate_audio: true },
    });
    expect(h.stateHistory.at(-1)?.state).toBe("connecting");

    // 未收到 session.created 前忽略音频与上下文注入
    adapter.onMicFloat32(h.ctx, new Float32Array(16000));
    adapter.onInjectContext(h.ctx, "忽略未就绪事件");
    expect(h.sentJson).toHaveLength(1);

    // session.created 就绪后连续喂入 34,000 点，产出 2 个完整 16,000 点 Unit，并附带 video_frames
    adapter.onServerMessage(h.ctx, { type: "session.created" });
    expect(h.stateHistory.at(-1)).toEqual({
      state: "connected",
      detail: expect.stringContaining("音视频"),
    });

    adapter.onScreenFrame(h.ctx, SAMPLE_FRAME);
    adapter.onMicFloat32(h.ctx, new Float32Array(12000).fill(0.1));
    adapter.onMicFloat32(h.ctx, new Float32Array(22000).fill(-0.1));
    const units = h.sentJson.filter((m) => m.type === "input.append");
    expect(units).toHaveLength(2);
    expect((units[0].input as Record<string, unknown>).input_id).toBe("unit_000000");
    expect((units[0].input as Record<string, unknown>).video_frames).toEqual(["RkFLRV9GUkFNRQ=="]);
    expect((units[1].input as Record<string, unknown>).input_id).toBe("unit_000001");

    // 外部上下文注入（单调递增 event_id）
    adapter.onInjectContext(h.ctx, "[任务节点:completed] 完成");
    expect(h.sentJson.at(-1)).toEqual({
      type: "input.standalone_event",
      event_id: "evt_000001",
      content: "[任务节点:completed] 完成",
    });
  });

  it("handles noFC fallback events, turn_eos, session.closed, errors, native barge-in & graceful session.close", () => {
    const adapter = new MiniCpmO55Adapter();
    const h = createHostHarness({
      realtimeProvider: "minicpm_o_5_5",
      sendScreenFramesToRealtime: false,
    });
    adapter.prepareConnect(h.ctx);
    adapter.onServerMessage(h.ctx, { type: "session.created" });

    // 原生全双工开口打断不主动 flush、不发 response.cancel
    adapter.onSpeechStart();
    expect(h.flushed).toBe(0);
    expect(h.sentJson.some((m) => m.type === "response.cancel")).toBe(false);

    // 兼容 noFC 输出事件
    const audioB64 = encodeFloat32Base64(new Float32Array([0.2, -0.2]));
    adapter.onServerMessage(h.ctx, { type: "response.output.delta", kind: "text", text: "你好" });
    adapter.onServerMessage(h.ctx, { type: "response.output.delta", kind: "audio", audio: audioB64, sample_rate: 24000 });
    expect(h.transcripts.at(-1)).toEqual({ role: "assistant", text: "你好" });
    expect(h.enqueuedFloat32).toHaveLength(1);
    adapter.onServerMessage(h.ctx, { type: "response.output.delta", kind: "listen" });

    // turn_eos 推送完整文本
    adapter.onServerMessage(h.ctx, { type: "response.spoken.end", reason: "turn_eos", full_text: "  全部完成  " });
    expect(h.transcripts.at(-1)).toEqual({ role: "assistant", text: "全部完成" });

    // session.closed 非 client_closed 报错；client_closed 静默
    adapter.onServerMessage(h.ctx, { type: "session.closed", reason: "client_closed" });
    expect(h.ctx.getError()).toBeNull();
    adapter.onServerMessage(h.ctx, { type: "session.closed", reason: "server_timeout" });
    expect(h.ctx.getError()).toContain("server_timeout");

    // 主动关闭前发送 session.close
    adapter.onBeforeClientClose(h.ctx);
    expect(h.sentJson.at(-1)).toEqual({ type: "session.close" });

    // 断线与错误提示
    expect(adapter.onSocketError(h.ctx, false)).toContain("握手失败");
    expect(adapter.onSocketError(h.ctx, true)).toContain("连接中断");
    h.ctx.setError(null);
    expect(adapter.onSocketClose(h.ctx, { code: 1006 }, false).state).toBe("error");
    expect(adapter.onSocketClose(h.ctx, { code: 1000 }, true)).toEqual({
      state: "disconnected",
      detail: "Realtime 会话已断开",
    });
  });
});

describe("2. QwenOmniAdapter", () => {
  it("builds query-authenticated URL, streams PCM16 & screen frames, handles barge-in, tool calls & reports", () => {
    const adapter = new QwenOmniAdapter();
    const h = createHostHarness({
      realtimeProvider: "qwen_omni_realtime",
      realtimeEndpoint: "wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
      realtimeModel: "qwen-omni-turbo-realtime",
      realtimeApiKey: "sk-qwen-888",
      realtimeVoice: "Ethan",
    });

    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe(
      "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-omni-turbo-realtime&api_key=sk-qwen-888"
    );
    expect(cfg.protocols).toBeUndefined();
    expect(cfg.sampleRate).toBe(16000);

    adapter.onSocketOpen(h.ctx);
    expect(h.sentJson[0]).toMatchObject({
      type: "session.update",
      session: { voice: "Ethan", input_audio_format: "pcm16", output_audio_format: "pcm16" },
    });
    expect(h.stateHistory.at(-1)?.state).toBe("connected");

    // 音频上行与屏幕帧上行
    adapter.onMicPcm16(h.ctx, new Int16Array([10, -20, 30]));
    expect(h.sentJson.at(-1)).toMatchObject({
      type: "input_audio_buffer.append",
      audio: int16ToBase64(new Int16Array([10, -20, 30])),
    });
    adapter.onScreenFrame(h.ctx, SAMPLE_FRAME);
    expect(h.sentJson.at(-1)).toEqual({
      type: "input_image_buffer.append",
      image: SAMPLE_FRAME.data,
    });

    // Barge-in
    adapter.onSpeechStart(h.ctx);
    expect(h.flushed).toBe(1);
    expect(h.sentJson.at(-1)).toEqual({ type: "response.cancel" });

    // 服务端文本、输出音频增量与异步工具调用
    const pcmB64 = int16ToBase64(new Int16Array([50, -50]));
    adapter.onServerMessage(h.ctx, { type: "response.output_audio.delta", delta: pcmB64 });
    adapter.onServerMessage(h.ctx, { type: "response.text.delta", delta: "正在为您查找" });
    expect(h.enqueuedPcm16).toHaveLength(1);
    expect(h.transcripts.at(-1)).toEqual({ role: "assistant", text: "正在为您查找" });

    adapter.onServerMessage(h.ctx, {
      type: "response.function_call_arguments.done",
      call_id: "qwen_c1",
      name: "run_cua",
      arguments: JSON.stringify({ intent: "打开计算器" }),
    });
    expect(h.spies.onDispatchIntent).toHaveBeenCalledWith("打开计算器", "auto");
    expect(h.sentJson.at(-2)).toMatchObject({
      type: "conversation.item.create",
      item: { type: "function_call_output", call_id: "qwen_c1" },
    });
    expect(h.sentJson.at(-1)).toEqual({ type: "response.create" });

    // 任务播报注入
    expect(adapter.shouldReportTaskEvent()).toBe(true);
    adapter.onInjectContext(h.ctx, "[任务节点:completed] 计算器已打开", true);
    expect(h.sentJson.at(-2)).toMatchObject({ type: "conversation.item.create" });
    expect(h.sentJson.at(-1)).toEqual({ type: "response.create" });

    // 静默状态注入不发 response.create
    const beforeSilent = h.sentJson.length;
    adapter.onInjectContext(h.ctx, "[后台桌面状态] planning", false);
    expect(h.sentJson.length).toBe(beforeSilent + 1);
    expect(h.sentJson.at(-1)?.type).toBe("conversation.item.create");

    // 错误与关闭降级
    const errMsg = adapter.onSocketError(h.ctx);
    expect(errMsg).toContain("Qwen-Omni-Realtime");
    h.ctx.setError(errMsg);
    expect(adapter.onSocketClose(h.ctx)).toEqual({ state: "error", detail: errMsg });
  });
});

describe("3. GlmRealtimeAdapter", () => {
  it("builds GLM URL, handles handshake, frames, barge-in, tool roundtrip & disconnect cleanup", () => {
    const adapter = new GlmRealtimeAdapter();
    const h = createHostHarness({
      realtimeProvider: "glm_realtime",
      realtimeEndpoint: "wss://open.bigmodel.cn/api/paas/v4/realtime",
      realtimeModel: "glm-realtime",
      realtimeApiKey: "glm-key-999",
    });

    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe(
      "wss://open.bigmodel.cn/api/paas/v4/realtime?model=glm-realtime&api_key=glm-key-999"
    );
    expect(cfg.sampleRate).toBe(16000);

    adapter.onSocketOpen(h.ctx);
    expect(h.sentJson[0]?.type).toBe("session.update");

    adapter.onScreenFrame(h.ctx, SAMPLE_FRAME);
    expect(h.sentJson.at(-1)).toEqual({ type: "input_image_buffer.append", image: SAMPLE_FRAME.data });

    adapter.onServerMessage(h.ctx, { type: "input_audio_buffer.speech_started" });
    expect(h.flushed).toBe(1);

    adapter.onServerMessage(h.ctx, {
      type: "conversation.item.input_audio_transcription.completed",
      transcript: "停止任务",
    });
    expect(h.transcripts.at(-1)).toEqual({ role: "user", text: "停止任务" });

    adapter.onServerMessage(h.ctx, {
      type: "response.function_call_arguments.done",
      call_id: "glm_stop",
      name: "stop_cua",
      arguments: JSON.stringify({ reason: "glm_voice_stop" }),
    });
    expect(h.spies.onAbortTask).toHaveBeenCalledWith("glm_voice_stop");

    expect(adapter.onSocketClose(h.ctx)).toEqual({
      state: "disconnected",
      detail: "Realtime 会话已断开",
    });
  });
});

describe("4. OpenAiRealtimeAdapter", () => {
  it("uses subprotocol auth without leaking api_key in URL, 24kHz rate & input_image message framing", () => {
    const adapter = new OpenAiRealtimeAdapter();
    const h = createHostHarness({
      realtimeProvider: "openai_realtime",
      realtimeEndpoint: "wss://api.openai.com/v1/realtime",
      realtimeModel: "gpt-4o-realtime-preview",
      realtimeApiKey: "Bearer sk-proj-abc",
    });

    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe("wss://api.openai.com/v1/realtime?model=gpt-4o-realtime-preview");
    expect(cfg.url).not.toContain("api_key");
    expect(cfg.protocols).toEqual([
      "realtime",
      "openai-insecure-api-key.sk-proj-abc",
      "openai-beta.realtime-v1",
    ]);
    expect(cfg.sampleRate).toBe(24000);

    // 空 Key 时不附带 subprotocol
    const hNoKey = createHostHarness({
      realtimeProvider: "openai_realtime",
      realtimeEndpoint: "wss://api.openai.com/v1/realtime",
      realtimeApiKey: "",
    });
    expect(adapter.buildConnectConfig(hNoKey.ctx).protocols).toBeUndefined();

    // 屏幕帧以 conversation.item.create + input_image 发送
    adapter.onScreenFrame(h.ctx, SAMPLE_FRAME);
    expect(h.sentJson.at(-1)).toEqual({
      type: "conversation.item.create",
      item: {
        type: "message",
        role: "user",
        content: [
          {
            type: "input_image",
            image_url: `data:${SAMPLE_FRAME.mimeType};base64,${SAMPLE_FRAME.data}`,
          },
        ],
      },
    });

    // 音频增量与转写
    const pcmB64 = int16ToBase64(new Int16Array([1, 2, 3, 4]));
    adapter.onServerMessage(h.ctx, { type: "response.audio.delta", delta: pcmB64 });
    adapter.onServerMessage(h.ctx, { type: "response.audio_transcript.delta", delta: "Done." });
    expect(h.enqueuedPcm16[0]?.samples.length).toBe(4);
    expect(h.transcripts.at(-1)).toEqual({ role: "assistant", text: "Done." });
  });
});

describe("5. GeminiLiveAdapter", () => {
  it("builds Gemini URL with key, normalizes models/ prefix, streams audio/video, parses audio & toolCall", () => {
    const adapter = new GeminiLiveAdapter();
    const h = createHostHarness({
      realtimeProvider: "gemini_live_1",
      realtimeEndpoint: "wss://generativelanguage.googleapis.com/ws/google.ai.test",
      realtimeModel: "gemini-live-2.5-flash-preview",
      realtimeApiKey: "gm-secret-1",
    });

    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe("wss://generativelanguage.googleapis.com/ws/google.ai.test?key=gm-secret-1");
    expect(cfg.protocols).toBeUndefined();
    expect(cfg.sampleRate).toBe(16000);

    // 握手自动添加 models/ 前缀
    adapter.onSocketOpen(h.ctx);
    const setupMsg = h.sentJson[0] as { setup: { model: string; tools: Array<{ functionDeclarations: unknown[] }> } };
    expect(setupMsg.setup.model).toBe("models/gemini-live-2.5-flash-preview");
    expect(setupMsg.setup.tools[0].functionDeclarations).toHaveLength(4);

    // 已有 models/ 前缀时不重复叠加
    const hPrefixed = createHostHarness({
      realtimeProvider: "gemini_live_1",
      realtimeModel: "models/gemini-live-custom",
    });
    adapter.onSocketOpen(hPrefixed.ctx);
    expect((hPrefixed.sentJson[0] as { setup: { model: string } }).setup.model).toBe(
      "models/gemini-live-custom"
    );

    // 音频与视频帧上行
    const pcm = new Int16Array([100, -100]);
    adapter.onMicPcm16(h.ctx, pcm);
    expect(h.sentJson.at(-1)).toEqual({
      realtimeInput: { audio: { mimeType: "audio/pcm;rate=16000", data: int16ToBase64(pcm) } },
    });
    adapter.onScreenFrame(h.ctx, SAMPLE_FRAME);
    expect(h.sentJson.at(-1)).toEqual({
      realtimeInput: { video: { mimeType: "image/jpeg", data: SAMPLE_FRAME.data } },
    });

    // Barge-in：仅 flush，不发 response.cancel
    adapter.onSpeechStart(h.ctx);
    expect(h.flushed).toBe(1);
    expect(h.sentJson.some((m) => m.type === "response.cancel")).toBe(false);

    // 服务端 modelTurn（文本 + audio/pcm + 忽略非 pcm）与 interrupted
    adapter.onServerMessage(h.ctx, {
      serverContent: {
        modelTurn: {
          parts: [
            { text: "马上处理" },
            { inlineData: { mimeType: "audio/pcm;rate=24000", data: int16ToBase64(new Int16Array([7, 8])) } },
            { inlineData: { mimeType: "image/png", data: "ignored" } },
          ],
        },
      },
    });
    expect(h.transcripts.at(-1)).toEqual({ role: "assistant", text: "马上处理" });
    expect(h.enqueuedPcm16).toHaveLength(1);
    expect(h.enqueuedPcm16[0].sampleRate).toBe(24000);

    adapter.onServerMessage(h.ctx, { serverContent: { interrupted: true } });
    expect(h.flushed).toBe(2);

    // 批量工具调用回传 toolResponse
    adapter.onServerMessage(h.ctx, {
      toolCall: {
        functionCalls: [
          { id: "fc_a", name: "run_cua", args: { intent: "截屏" } },
          { id: "fc_b", name: "stop_cua", args: { reason: "cancel_now" } },
        ],
      },
    });
    const toolResp = h.sentJson.at(-1) as { toolResponse: { functionResponses: Array<{ id: string; name: string }> } };
    expect(toolResp.toolResponse.functionResponses).toHaveLength(2);
    expect(toolResp.toolResponse.functionResponses[0].id).toBe("fc_a");
    expect(h.spies.onAbortTask).toHaveBeenCalledWith("cancel_now");

    // 上下文注入与主动播报
    adapter.onInjectContext(h.ctx, "静默状态", false);
    expect(h.sentJson.at(-1)).toEqual({
      clientContent: { turns: [{ role: "user", parts: [{ text: "静默状态" }] }], turnComplete: false },
    });
    adapter.onInjectContext(h.ctx, "请播报结果", true);
    expect(h.sentJson.at(-1)).toEqual({
      clientContent: { turns: [{ role: "user", parts: [{ text: "请播报结果" }] }], turnComplete: true },
    });
  });
});

describe("6. LocalOmniAdapter", () => {
  it("handles local bridge URL, loading states, AEC readiness notice, audio/video/tool_call & suppresses cloud reports", () => {
    const adapter = new LocalOmniAdapter();
    const h = createHostHarness({
      realtimeProvider: "local_omni",
      localOmniEndpoint: "ws://127.0.0.1:9999/v1/local-omni/ws",
    });

    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe("ws://127.0.0.1:9999/v1/local-omni/ws");
    expect(cfg.sampleRate).toBe(16000);

    adapter.onSocketOpen(h.ctx);
    expect(h.sentJson[0]).toMatchObject({
      type: "session.init",
      payload: { mode: "full_duplex", use_tts: true },
    });
    expect(h.stateHistory.at(-1)?.state).toBe("connecting");

    // 音频带 sample_rate: 16000、屏幕帧使用 input_image_buffer.append
    const pcm = new Int16Array([3, -3]);
    adapter.onMicPcm16(h.ctx, pcm);
    expect(h.sentJson.at(-1)).toEqual({
      type: "input_audio_buffer.append",
      audio: int16ToBase64(pcm),
      sample_rate: 16000,
    });
    adapter.onScreenFrame(h.ctx, SAMPLE_FRAME);
    expect(h.sentJson.at(-1)).toEqual({ type: "input_image_buffer.append", image: SAMPLE_FRAME.data });

    // 原生全双工不触发本地打断 flush 与 cancel
    adapter.onSpeechStart();
    expect(h.flushed).toBe(0);
    expect(h.sentJson.some((m) => m.type === "response.cancel")).toBe(false);

    // session.loading（含越界进度裁剪与无进度默认文案）
    adapter.onServerMessage(h.ctx, { type: "session.loading", progress: 1.4, stage: "初始化 TTS" });
    expect(h.stateHistory.at(-1)).toEqual({ state: "connecting", detail: "初始化 TTS (100%)" });
    adapter.onServerMessage(h.ctx, { type: "session.loading" });
    expect(h.stateHistory.at(-1)?.detail).toContain("正在加载本地全双工模型");

    // browser_aec 下提示不带系统级回声消除文案；windows_system_aec 带提示
    h.setMicBackend("browser_aec");
    adapter.onServerMessage(h.ctx, { type: "session.created" });
    expect(h.stateHistory.at(-1)?.detail).toBe("本地全双工已就绪（MiniCPM-o 4.5 · 请直接说话）");

    h.setMicBackend("windows_system_aec");
    adapter.onServerMessage(h.ctx, { type: "session.created" });
    expect(h.stateHistory.at(-1)?.detail).toContain("系统级回声消除已开启");

    // 输出文本与音频、用户转写、工具调用、错误消息
    adapter.onServerMessage(h.ctx, {
      type: "response.output.delta",
      text: " 收到 ",
      audio: int16ToBase64(new Int16Array([11, 22])),
    });
    expect(h.transcripts.at(-1)).toEqual({ role: "assistant", text: "收到" });
    expect(h.enqueuedPcm16).toHaveLength(1);

    adapter.onServerMessage(h.ctx, { type: "tool_call", name: "run_cua", arguments: { intent: "打开终端" } });
    expect(h.spies.onDispatchIntent).toHaveBeenCalledWith("打开终端", "auto");

    adapter.onServerMessage(h.ctx, { type: "error", message: "显存不足" });
    expect(h.ctx.getError()).toBe("显存不足");
    expect(h.stateHistory.at(-1)).toEqual({ state: "error", detail: "显存不足" });

    // 本地模式不上报任务事件也不注入上下文
    expect(adapter.shouldReportTaskEvent()).toBe(false);
    const lenBefore = h.sentJson.length;
    adapter.onInjectContext();
    expect(h.sentJson.length).toBe(lenBefore);
  });
});

describe("7. LocalAsrAdapter", () => {
  it("converts sidecar URL to ws /v1/stream, streams sliced binary PCM16, parses asr.final & handles close/error", () => {
    const adapter = new LocalAsrAdapter();
    const h = createHostHarness({
      realtimeProvider: "local_asr_fallback",
      sidecarUrl: "https://127.0.0.1:8790",
    });

    const cfg = adapter.buildConnectConfig(h.ctx);
    expect(cfg.url).toBe("wss://127.0.0.1:8790/v1/stream");
    expect(cfg.sampleRate).toBe(16000);

    adapter.onSocketOpen(h.ctx);
    expect(h.stateHistory.at(-1)).toEqual({
      state: "connected",
      detail: expect.stringContaining("SenseVoice"),
    });

    // 验证非零 byteOffset 的子视图精确切片上行
    const backing = new Int16Array([999, 10, 20, 30, 888]);
    const subView = backing.subarray(1, 4);
    adapter.onMicPcm16(h.ctx, subView);
    expect(h.sentBinary).toHaveLength(1);
    const sentArr = new Int16Array(h.sentBinary[0]);
    expect(Array.from(sentArr)).toEqual([10, 20, 30]);

    // Barge-in flush 播放器
    adapter.onSpeechStart(h.ctx);
    expect(h.flushed).toBe(1);

    // 解析 asr.final，忽略空文本或非最终事件
    adapter.onServerMessage(h.ctx, { type: "asr.partial", data: { text: "临时" } });
    adapter.onServerMessage(h.ctx, { type: "asr.final", data: { text: "" } });
    expect(h.transcripts).toHaveLength(0);

    adapter.onServerMessage(h.ctx, { type: "asr.final", data: { text: "帮我打开浏览器" } });
    expect(h.transcripts).toEqual([{ role: "user", text: "帮我打开浏览器" }]);

    // 不上报任务事件
    expect(adapter.shouldReportTaskEvent()).toBe(false);

    // 正常断开 vs 错误断开
    expect(adapter.onSocketClose(h.ctx)).toEqual({
      state: "disconnected",
      detail: "本地 ASR 连接已断开",
    });
    const err = adapter.onSocketError();
    h.ctx.setError(err);
    expect(adapter.onSocketClose(h.ctx)).toEqual({ state: "error", detail: err });
  });
});
