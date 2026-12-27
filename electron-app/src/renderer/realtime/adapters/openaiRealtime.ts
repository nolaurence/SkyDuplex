/**
 * OpenAI Realtime 协议适配器（24kHz PCM16 + WebSocket 子协议认证 + conversation.item.create 图像输入）
 */

import type { ScreenFrameMessage } from "../../../shared/protocol";
import { normalizeApiKey } from "../tools";
import type { AdapterConnectConfig, AdapterHostContext } from "../types";
import { buildQueryParamRealtimeUrl, OpenAiCompatibleRealtimeAdapter } from "./openaiCompatibleBase";

export class OpenAiRealtimeAdapter extends OpenAiCompatibleRealtimeAdapter {
  readonly providerId = "openai_realtime" as const;

  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig {
    const normalizedKey = normalizeApiKey(ctx.settings.realtimeApiKey);
    const protocols = normalizedKey
      ? ["realtime", `openai-insecure-api-key.${normalizedKey}`, "openai-beta.realtime-v1"]
      : undefined;
    return {
      url: buildQueryParamRealtimeUrl(ctx, { includeApiKey: false }),
      protocols,
      sampleRate: ctx.preset.sampleRate,
    };
  }

  onScreenFrame(ctx: AdapterHostContext, frame: ScreenFrameMessage): void {
    ctx.sendJson({
      type: "conversation.item.create",
      item: {
        type: "message",
        role: "user",
        content: [{ type: "input_image", image_url: `data:${frame.mimeType};base64,${frame.data}` }],
      },
    });
  }
}
