/**
 * 语音预连接（Preconnect）与两阶段无感会话轮转（Session Handoff）控制器
 */

import type { AppSettings, ScreenFrameMessage } from "../../shared/protocol";
import { createWireCodec, REALTIME_PRESETS, type WireCodec } from "./codecs";

export const PRECONNECT_IDLE_TTL_MS = 60_000;

export function buildSettingsFingerprint(settings: AppSettings): string {
  return [
    settings.realtimeProvider,
    settings.realtimeEndpoint,
    settings.realtimeModel,
    settings.realtimeApiKey,
    String(settings.sendScreenFramesToRealtime),
    settings.localOmniEndpoint,
  ].join("|");
}

export class PreconnectManager {
  private ws: WebSocket | null = null;
  private codec: WireCodec | null = null;
  private key = "";
  private ready = false;
  private timer: ReturnType<typeof setTimeout> | null = null;

  get isReady(): boolean {
    return this.ready;
  }

  preconnect(settings: AppSettings, active: boolean, onReady?: () => void): void {
    if (active || !settings.voicePreconnectEnabled) return;
    if (settings.realtimeProvider === "local_asr_fallback") return;

    const fp = buildSettingsFingerprint(settings);
    if (this.ws && this.key === fp && this.ws.readyState <= WebSocket.OPEN) {
      return;
    }
    this.dispose();

    const preset = REALTIME_PRESETS[settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;
    const codec = createWireCodec(settings.realtimeProvider);
    if (codec.validateSettings?.(settings)) {
      return;
    }

    let spec: { url: string; protocols: string[] };
    try {
      spec = codec.buildConnectionSpec(settings, preset);
    } catch {
      return;
    }

    try {
      const ws = spec.protocols.length > 0 ? new WebSocket(spec.url, spec.protocols) : new WebSocket(spec.url);
      this.ws = ws;
      this.codec = codec;
      this.key = fp;
      this.ready = false;

      ws.onopen = () => {
        for (const frame of codec.encodeHandshake(settings, preset)) {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(frame));
        }
        if (settings.realtimeProvider !== "minicpm_o_5_5" && settings.realtimeProvider !== "local_omni") {
          this.ready = true;
          onReady?.();
        }
      };
      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
          for (const item of codec.decodeFrame(parsed)) {
            if (item.kind === "lifecycle" && item.event.type === "session.created") {
              this.ready = true;
              onReady?.();
            }
          }
        } catch {
          // ignore
        }
      };
      ws.onclose = () => {
        if (this.ws === ws) this.dispose();
      };
      ws.onerror = () => {
        if (this.ws === ws) this.dispose();
      };

      this.timer = globalThis.setTimeout(() => {
        this.dispose();
      }, PRECONNECT_IDLE_TTL_MS);
    } catch {
      this.dispose();
    }
  }

  adoptIfMatching(
    settings: AppSettings
  ): { ws: WebSocket; codec: WireCodec; alreadySessionCreated: boolean } | null {
    const fp = buildSettingsFingerprint(settings);
    if (!this.ws || !this.codec || this.key !== fp || this.ws.readyState !== WebSocket.OPEN) {
      return null;
    }
    const result = {
      ws: this.ws,
      codec: this.codec,
      alreadySessionCreated: this.ready,
    };
    if (this.timer !== null) {
      globalThis.clearTimeout(this.timer);
      this.timer = null;
    }
    this.ws = null;
    this.codec = null;
    this.ready = false;
    this.key = "";
    return result;
  }

  dispose(): void {
    if (this.timer !== null) {
      globalThis.clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      try {
        const closeFrame = this.codec?.encodeClose?.();
        if (closeFrame && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify(closeFrame));
        }
        ws.close(1000, "preconnect_idle_release");
      } catch {
        // ignore
      }
    }
    this.codec = null;
    this.ready = false;
    this.key = "";
  }
}

export class SessionHandoffController {
  private rotating = false;
  private standbyWs: WebSocket | null = null;
  private standbyCodec: WireCodec | null = null;
  private standbyReady = false;
  rotationCount = 0;

  get isStandbyReady(): boolean {
    return this.standbyReady;
  }

  get isRotating(): boolean {
    return this.rotating;
  }

  mirrorScreenFrame(frame: ScreenFrameMessage): void {
    if (this.standbyCodec) {
      this.standbyCodec.encodeScreenFrame(frame);
    }
  }

  shouldTriggerRotation(
    settings: AppSettings,
    opts: { active: boolean; contextUsageRatio: number; sessionStartedAt: number },
    now: number = Date.now()
  ): { trigger: boolean; effectiveRatio: number } {
    const elapsedRatio = Math.min(1, Math.max(0, now - opts.sessionStartedAt) / (8 * 60_000));
    const effectiveRatio = Math.max(opts.contextUsageRatio, elapsedRatio);
    if (
      !settings.sessionRotationEnabled ||
      !opts.active ||
      this.rotating ||
      settings.realtimeProvider === "local_asr_fallback" ||
      settings.realtimeProvider === "local_omni"
    ) {
      return { trigger: false, effectiveRatio };
    }
    const threshold = Math.max(0.45, Math.min(0.95, settings.sessionRotationThreshold || 0.8));
    return { trigger: effectiveRatio >= threshold, effectiveRatio };
  }

  async prepareStandby(
    settings: AppSettings,
    isStillActive: () => boolean,
    onReadyForCutover: () => void
  ): Promise<void> {
    if (this.rotating || !isStillActive()) return;
    this.rotating = true;
    const preset = REALTIME_PRESETS[settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;

    let handoffPrompt = "";
    try {
      const resp = await fetch(`${settings.sidecarUrl.replace(/\/+$/, "")}/v1/memory/handoff`);
      if (resp.ok) {
        const data = (await resp.json()) as { handoffPrompt?: string };
        handoffPrompt = String(data.handoffPrompt || "");
      }
    } catch {
      // continue with empty handoff context
    }
    if (!isStillActive()) {
      this.rotating = false;
      return;
    }

    const nextCodec = createWireCodec(settings.realtimeProvider);
    let spec: { url: string; protocols: string[] };
    try {
      spec = nextCodec.buildConnectionSpec(settings, preset);
    } catch {
      this.rotating = false;
      return;
    }

    try {
      const ws = spec.protocols.length > 0 ? new WebSocket(spec.url, spec.protocols) : new WebSocket(spec.url);
      this.standbyWs = ws;
      this.standbyCodec = nextCodec;
      this.standbyReady = false;

      ws.onopen = () => {
        for (const frame of nextCodec.encodeHandshake(settings, preset, handoffPrompt)) {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(frame));
        }
        if (settings.realtimeProvider !== "minicpm_o_5_5") {
          this.standbyReady = true;
          onReadyForCutover();
        }
      };
      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data)) as Record<string, unknown>;
          for (const item of nextCodec.decodeFrame(parsed)) {
            if (item.kind === "lifecycle" && item.event.type === "session.created") {
              this.standbyReady = true;
              onReadyForCutover();
            }
          }
        } catch {
          // ignore
        }
      };
      ws.onerror = () => {
        if (this.standbyWs === ws) this.dispose();
      };
      ws.onclose = () => {
        if (this.standbyWs === ws) this.dispose();
      };
    } catch {
      this.dispose();
    }
  }

  takeReadyStandby(): { ws: WebSocket; codec: WireCodec } | null {
    if (!this.standbyReady || !this.standbyWs || !this.standbyCodec) {
      return null;
    }
    const taken = { ws: this.standbyWs, codec: this.standbyCodec };
    this.standbyWs = null;
    this.standbyCodec = null;
    this.standbyReady = false;
    this.rotating = false;
    this.rotationCount += 1;
    return taken;
  }

  dispose(): void {
    this.rotating = false;
    this.standbyReady = false;
    if (this.standbyWs) {
      const ws = this.standbyWs;
      this.standbyWs = null;
      try {
        ws.close(1000, "standby_cancel");
      } catch {
        // ignore
      }
    }
    this.standbyCodec = null;
  }
}
