import { describe, expect, it } from "vitest";
import {
  base64ToInt16,
  decodeFloat32Base64,
  downsampleFloat32ToInt16,
  encodeFloat32Base64,
  int16ToBase64,
  resampleFloat32,
} from "../src/renderer/audio/aecMic";
import { formatBytes } from "../src/renderer/views/settings/types";
import { DEFAULT_APP_SETTINGS, isUipiBlockedMessage } from "../src/shared/protocol";

describe("shared/protocol", () => {
  it("provides sensible DEFAULT_APP_SETTINGS defaults", () => {
    expect(DEFAULT_APP_SETTINGS.sidecarUrl).toBe("http://127.0.0.1:8790");
    expect(DEFAULT_APP_SETTINGS.realtimeProvider).toBe("minicpm_o_5_5");
    expect(DEFAULT_APP_SETTINGS.localOmniEndpoint).toBe("ws://127.0.0.1:8790/v1/local-omni/ws");
    expect(DEFAULT_APP_SETTINGS.dpiMode).toBe("per_monitor_v2");
    expect(DEFAULT_APP_SETTINGS.safetyConfirmEnabled).toBe(true);
    expect(DEFAULT_APP_SETTINGS.dryRun).toBe(false);
  });

  it("detects Windows UIPI blocked messages accurately", () => {
    expect(
      isUipiBlockedMessage(
        "Windows UIPI blocked: target window 'Task Manager' runs at High/Admin, please click 'Restart as Admin' in Settings."
      )
    ).toBe(true);
    expect(
      isUipiBlockedMessage("Win32 SendInput returned 0 (target window may be running elevated as Administrator)")
    ).toBe(true);
    expect(isUipiBlockedMessage("请点击以管理员身份重启后再试")).toBe(true);
    expect(isUipiBlockedMessage("UIPI blocked input")).toBe(true);

    expect(isUipiBlockedMessage("")).toBe(false);
    expect(isUipiBlockedMessage(null)).toBe(false);
    expect(isUipiBlockedMessage(undefined)).toBe(false);
    expect(isUipiBlockedMessage("正在点击 Chrome 地址栏")).toBe(false);
    expect(isUipiBlockedMessage("模型请求超时，请检查网络")).toBe(false);
  });
});

describe("audio DSP & base64 codecs", () => {
  it("round-trips Int16 PCM base64 encoding/decoding", () => {
    const input = new Int16Array([-32768, -1024, 0, 1024, 32767]);
    const b64 = int16ToBase64(input);
    const decoded = base64ToInt16(b64);
    expect(Array.from(decoded)).toEqual(Array.from(input));
  });

  it("round-trips Float32 little-endian base64 and clamps out-of-range samples", () => {
    const input = new Float32Array([-1.5, -0.5, 0, 0.25, 2.0]);
    const b64 = encodeFloat32Base64(input);
    const decoded = decodeFloat32Base64(`data:audio/pcm;base64,${b64}`);
    expect(decoded.length).toBe(5);
    expect(decoded[0]).toBeCloseTo(-1.0, 5);
    expect(decoded[1]).toBeCloseTo(-0.5, 5);
    expect(decoded[2]).toBeCloseTo(0.0, 5);
    expect(decoded[3]).toBeCloseTo(0.25, 5);
    expect(decoded[4]).toBeCloseTo(1.0, 5);
  });

  it("resamples and downsamples Float32 PCM cleanly", () => {
    const src = new Float32Array([0, 0.5, 1, 0.5, 0, -0.5, -1, -0.5]);
    const same = resampleFloat32(src, 16000, 16000);
    expect(Array.from(same)).toEqual(Array.from(src));

    const down = downsampleFloat32ToInt16(src, 32000, 16000);
    expect(down.length).toBe(4);
    expect(down[0]).toBe(0);
    expect(down[1]).toBe(32767);
  });
});

describe("settings formatBytes helper", () => {
  it("formats zero, bytes, KB, MB, and GB cleanly", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(-5)).toBe("0 B");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2 KB");
    expect(formatBytes(5 * 1024 * 1024)).toBe("5.00 MB");
    expect(formatBytes(1.5 * 1024 * 1024 * 1024)).toBe("1.50 GB");
  });
});
