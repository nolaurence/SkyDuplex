/**
 * 7 种全双工实时语音服务商预设配置表
 */

import type { RealtimeProviderId } from "../../shared/protocol";
import type { RealtimePreset } from "./types";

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
    label: "本地全双工语音（MiniCPM-o 4.5 · llama-omni-server）",
    endpoint: "ws://127.0.0.1:8790/v1/local-omni/ws",
    defaultModel: "minicpm-o-4.5",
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
