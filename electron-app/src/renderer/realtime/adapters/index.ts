/**
 * 7 种实时语音协议适配器工厂与统一导出
 */

import type { RealtimeProviderId } from "../../../shared/protocol";
import type { RealtimeProtocolAdapter } from "../types";
import { GeminiLiveAdapter } from "./geminiLive";
import { GlmRealtimeAdapter } from "./glmRealtime";
import { LocalAsrAdapter } from "./localAsr";
import { LocalOmniAdapter } from "./localOmni";
import { buildMiniCpmO55WsUrl, MiniCpmO55Adapter } from "./minicpmO55";
import { OpenAiRealtimeAdapter } from "./openaiRealtime";
import { QwenOmniAdapter } from "./qwenOmni";

export {
  buildMiniCpmO55WsUrl,
  GeminiLiveAdapter,
  GlmRealtimeAdapter,
  LocalAsrAdapter,
  LocalOmniAdapter,
  MiniCpmO55Adapter,
  OpenAiRealtimeAdapter,
  QwenOmniAdapter,
};

/** 根据服务商标识创建对应的协议适配器实例 */
export function createRealtimeAdapter(providerId: RealtimeProviderId): RealtimeProtocolAdapter {
  switch (providerId) {
    case "minicpm_o_5_5":
      return new MiniCpmO55Adapter();
    case "qwen_omni_realtime":
      return new QwenOmniAdapter();
    case "glm_realtime":
      return new GlmRealtimeAdapter();
    case "openai_realtime":
      return new OpenAiRealtimeAdapter();
    case "gemini_live_1":
      return new GeminiLiveAdapter();
    case "local_omni":
      return new LocalOmniAdapter();
    case "local_asr_fallback":
      return new LocalAsrAdapter();
    default:
      return new MiniCpmO55Adapter();
  }
}
