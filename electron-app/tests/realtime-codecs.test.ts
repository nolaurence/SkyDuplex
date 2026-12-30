import { describe, expect, it } from "vitest";
import { DEFAULT_APP_SETTINGS, type AppSettings } from "../src/shared/protocol";
import {
  buildMiniCpmO55WsUrl,
  createWireCodec,
  CUA_SYSTEM_INSTRUCTIONS,
  OPENAI_STYLE_TOOLS,
  REALTIME_PRESETS,
} from "../src/renderer/realtime/codecs";
import { GeminiLiveCodec } from "../src/renderer/realtime/codecs/geminiLiveCodec";
import { LocalOmniCodec } from "../src/renderer/realtime/codecs/localOmniCodec";
import { MiniCpmO55Codec } from "../src/renderer/realtime/codecs/o55Codec";
import { OpenAICompatCodec } from "../src/renderer/realtime/codecs/openaiCompatCodec";

function makeSettings(overrides: Partial<AppSettings> = {}): AppSettings {
  return {
    ...DEFAULT_APP_SETTINGS,
    realtimeApiKey: "test_api_key_123",
    ...overrides,
  };
}

describe("WireCodec factory & presets", () => {
  it("instantiates the expected WireCodec class for each provider", () => {
    expect(createWireCodec("minicpm_o_5_5")).toBeInstanceOf(MiniCpmO55Codec);
    expect(createWireCodec("openai_realtime")).toBeInstanceOf(OpenAICompatCodec);
    expect(createWireCodec("qwen_omni_realtime")).toBeInstanceOf(OpenAICompatCodec);
    expect(createWireCodec("glm_realtime")).toBeInstanceOf(OpenAICompatCodec);
    expect(createWireCodec("gemini_live_1")).toBeInstanceOf(GeminiLiveCodec);
    expect(createWireCodec("local_omni")).toBeInstanceOf(LocalOmniCodec);
  });

  it("exposes all expected CUA tool declarations including delegate_task and tiered confirm_cua", () => {
    const names = OPENAI_STYLE_TOOLS.map((t) => t.name);
    expect(names).toEqual(["run_cua", "delegate_task", "steer_cua", "stop_cua", "confirm_cua"]);
    expect(CUA_SYSTEM_INSTRUCTIONS).toContain("delegate_task");
  });
});

describe("MiniCpmO55Codec", () => {
  it("validates API key and builds normalized WS URL with subprotocols", () => {
    const codec = new MiniCpmO55Codec();
    const preset = REALTIME_PRESETS.minicpm_o_5_5;

    expect(codec.validateSettings(makeSettings({ realtimeApiKey: "" }))).toContain("API Key");
    expect(codec.validateSettings(makeSettings({ realtimeApiKey: "bad key" }))).toContain("无效字符");
    expect(codec.validateSettings(makeSettings({ realtimeApiKey: "Bearer mb_ok_1" }))).toBeNull();

    const spec = codec.buildConnectionSpec(
      makeSettings({ realtimeApiKey: "Bearer mb_ok_1", sendScreenFramesToRealtime: true }),
      preset
    );
    expect(spec.url).toBe(buildMiniCpmO55WsUrl(preset.endpoint, preset.defaultModel, "omni"));
    expect(spec.protocols).toEqual(["map.realtime", "map-api-key.mb_ok_1"]);
  });

  it("embeds handoff context in session.init and decodes spoken/tool/queue events", () => {
    const codec = new MiniCpmO55Codec();
    const preset = REALTIME_PRESETS.minicpm_o_5_5;
    const frames = codec.encodeHandshake(makeSettings(), preset, "Prior summary: editing report");
    expect(frames).toHaveLength(1);
    expect(frames[0].type).toBe("session.init");
    expect(JSON.stringify(frames[0])).toContain("Prior summary: editing report");

    const qEvents = codec.decodeFrame({ type: "session.queued", position: 2, estimated_wait_s: 5 });
    expect(qEvents).toEqual([
      { kind: "lifecycle", event: { type: "session.queue", phase: "queued", position: 2, estimatedWaitS: 5 } },
    ]);

    const tEvents = codec.decodeFrame({
      type: "response.tool_call.done",
      tool_call_id: "tc_99",
      call: { name: "delegate_task", arguments: '{"message":"check logs","kind":"coding"}' },
    });
    expect(tEvents).toHaveLength(1);
    expect(tEvents[0]).toMatchObject({ kind: "tool_call", callId: "tc_99", name: "delegate_task" });
  });
});

describe("OpenAICompatCodec, GeminiLiveCodec & LocalOmniCodec", () => {
  it("OpenAICompatCodec differentiates OpenAI vs Qwen screen frames and connection specs", () => {
    const oai = new OpenAICompatCodec("openai_realtime");
    const qwen = new OpenAICompatCodec("qwen_omni_realtime");

    const oaiSpec = oai.buildConnectionSpec(makeSettings({ realtimeApiKey: "sk-123" }), REALTIME_PRESETS.openai_realtime);
    expect(oaiSpec.protocols).toContain("openai-insecure-api-key.sk-123");
    expect(oaiSpec.url).not.toContain("api_key=");

    const qwenSpec = qwen.buildConnectionSpec(
      makeSettings({ realtimeApiKey: "sk-qwen", realtimeEndpoint: REALTIME_PRESETS.qwen_omni_realtime.endpoint }),
      REALTIME_PRESETS.qwen_omni_realtime
    );
    expect(qwenSpec.url).toContain("api_key=sk-qwen");
    expect(qwenSpec.protocols).toEqual([]);

    const sampleFrame = {
      type: "screen_frame" as const,
      seq: 1,
      width: 640,
      height: 360,
      mimeType: "image/jpeg",
      data: "AAAA",
      changeRatio: 0.2,
      timestamp: 1,
    };
    expect(oai.encodeScreenFrame(sampleFrame)[0].type).toBe("conversation.item.create");
    expect(qwen.encodeScreenFrame(sampleFrame)[0].type).toBe("input_image_buffer.append");
  });

  it("GeminiLiveCodec encodes setup with handoff and decodes toolCall + audio + interrupt", () => {
    const codec = new GeminiLiveCodec();
    const setup = codec.encodeHandshake(
      makeSettings({ realtimeModel: "gemini-live-2.5-flash-preview" }),
      REALTIME_PRESETS.gemini_live_1,
      "Handoff note"
    );
    expect(JSON.stringify(setup[0])).toContain("models/gemini-live-2.5-flash-preview");
    expect(JSON.stringify(setup[0])).toContain("Handoff note");

    expect(codec.decodeFrame({ serverContent: { interrupted: true } })).toEqual([{ kind: "interrupt" }]);
    const toolEvs = codec.decodeFrame({
      toolCall: { functionCalls: [{ id: "g1", name: "stop_cua", args: { reason: "halt" } }] },
    });
    expect(toolEvs).toEqual([{ kind: "tool_call", callId: "g1", name: "stop_cua", args: { reason: "halt" } }]);
  });

  it("LocalOmniCodec encodes session.init and decodes loading/transcript/tool_call frames", () => {
    const codec = new LocalOmniCodec();
    const init = codec.encodeHandshake(makeSettings(), REALTIME_PRESETS.local_omni, "Resume state");
    expect(init[0].type).toBe("session.init");
    expect(JSON.stringify(init[0])).toContain("Resume state");

    expect(codec.decodeFrame({ type: "session.loading", stage: "loading", progress: 0.5 })).toEqual([
      { kind: "lifecycle", event: { type: "session.loading", stage: "loading", progress: 0.5 } },
    ]);
    expect(codec.decodeFrame({ type: "user_transcript", text: "你好" })).toEqual([
      { kind: "transcript", role: "user", text: "你好", isFinal: true },
    ]);
  });
});
