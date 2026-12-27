/**
 * 智谱 GLM-Realtime 协议适配器
 */

import type { ScreenFrameMessage } from "../../../shared/protocol";
import type { AdapterConnectConfig, AdapterHostContext } from "../types";
import { buildQueryParamRealtimeUrl, OpenAiCompatibleRealtimeAdapter } from "./openaiCompatibleBase";

export class GlmRealtimeAdapter extends OpenAiCompatibleRealtimeAdapter {
  readonly providerId = "glm_realtime" as const;

  buildConnectConfig(ctx: AdapterHostContext): AdapterConnectConfig {
    return {
      url: buildQueryParamRealtimeUrl(ctx, { includeApiKey: true }),
      sampleRate: ctx.preset.sampleRate,
    };
  }

  onScreenFrame(ctx: AdapterHostContext, frame: ScreenFrameMessage): void {
    ctx.sendJson({
      type: "input_image_buffer.append",
      image: frame.data,
    });
  }
}
