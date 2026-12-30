import type { RealtimeProviderId } from "../../../shared/protocol";
import { GeminiLiveCodec } from "./geminiLiveCodec";
import { LocalOmniCodec } from "./localOmniCodec";
import { MiniCpmO55Codec } from "./o55Codec";
import { OpenAICompatCodec } from "./openaiCompatCodec";
import type { WireCodec } from "./types";

export * from "./types";

export function createWireCodec(provider: RealtimeProviderId): WireCodec {
  switch (provider) {
    case "minicpm_o_5_5":
      return new MiniCpmO55Codec();
    case "gemini_live_1":
      return new GeminiLiveCodec();
    case "local_omni":
      return new LocalOmniCodec();
    case "qwen_omni_realtime":
    case "glm_realtime":
    case "openai_realtime":
      return new OpenAICompatCodec(provider);
    default:
      return new MiniCpmO55Codec();
  }
}
