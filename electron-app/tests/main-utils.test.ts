import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildWindowsElevationPlan,
  detectWindowsElevation,
  escapePowerShellSingleQuoted,
  launchElevatedWindowsProcess,
  quoteWindowsCommandArg,
} from "../src/main/elevation";
import { loadSettingsFromDir, persistSettingsToDir } from "../src/main/settingsStore";
import { SidecarManager } from "../src/main/sidecar";
import { DEFAULT_APP_SETTINGS } from "../src/shared/protocol";

describe("main/elevation", () => {
  it("escapes PowerShell single quotes and Win32 command arguments safely", () => {
    expect(escapePowerShellSingleQuoted("C:\\Users\\O'Brien\\SkyDuplex.exe")).toBe(
      "C:\\Users\\O''Brien\\SkyDuplex.exe"
    );
    expect(quoteWindowsCommandArg("")).toBe('""');
    expect(quoteWindowsCommandArg("--flag")).toBe("--flag");
    expect(quoteWindowsCommandArg("C:\\My App\\dir")).toBe('"C:\\My App\\dir"');
    expect(quoteWindowsCommandArg("C:\\My App\\dir\\")).toBe('"C:\\My App\\dir\\\\"');
    expect(quoteWindowsCommandArg('--title="Sky Duplex"')).toBe('"--title=\\"Sky Duplex\\""');
    expect(quoteWindowsCommandArg('a\\"b c')).toBe('"a\\\\\\"b c"');
  });

  it("builds RunAs plan for packaged executable and dev mode script including spaces & quotes", () => {
    const packagedPlan = buildWindowsElevationPlan({
      isPackaged: true,
      execPath: "C:\\Program Files\\SkyDuplex\\SkyDuplex.exe",
      argv: ["C:\\Program Files\\SkyDuplex\\SkyDuplex.exe"],
      cwd: "C:\\Program Files\\SkyDuplex",
    });
    expect(packagedPlan.argumentList).toEqual([]);
    expect(packagedPlan.powershellCommand).toBe(
      "Start-Process -FilePath 'C:\\Program Files\\SkyDuplex\\SkyDuplex.exe' -WorkingDirectory 'C:\\Program Files\\SkyDuplex' -Verb RunAs"
    );

    const devPlan = buildWindowsElevationPlan({
      isPackaged: false,
      execPath: "F:\\projects\\SkyDuplex\\electron-app\\node_modules\\electron\\dist\\electron.exe",
      argv: ["electron.exe", "."],
      cwd: "F:\\projects\\SkyDuplex\\electron-app",
    });
    expect(devPlan.argumentList).toEqual(["."]);
    expect(devPlan.powershellCommand).toContain("-ArgumentList @('.')");
    expect(devPlan.powershellCommand).toContain("-Verb RunAs");

    const devFallbackPlan = buildWindowsElevationPlan({
      isPackaged: false,
      execPath: "C:\\electron\\electron.exe",
      argv: ["electron.exe"],
      cwd: "C:\\Users\\O'Brien\\My App\\electron-app\\",
    });
    expect(devFallbackPlan.argumentList).toEqual(["C:\\Users\\O'Brien\\My App\\electron-app\\"]);
    expect(devFallbackPlan.powershellCommand).toContain(
      "-ArgumentList @('\"C:\\Users\\O''Brien\\My App\\electron-app\\\\\"')"
    );

    const spacedArgsPlan = buildWindowsElevationPlan({
      isPackaged: true,
      execPath: "C:\\Program Files\\SkyDuplex\\SkyDuplex.exe",
      argv: ["SkyDuplex.exe", "--user-data-dir=C:\\My App\\Data", '--note="hello world"'],
      cwd: "C:\\Program Files\\SkyDuplex",
    });
    expect(spacedArgsPlan.powershellCommand).toContain(
      `-ArgumentList @('"--user-data-dir=C:\\My App\\Data"', '"--note=\\"hello world\\""')`
    );
  });

  it("detects Windows elevation status with fallback and non-Windows guard", () => {
    expect(detectWindowsElevation({ platform: "darwin" })).toEqual({
      platform: "darwin",
      isWindows: false,
      isElevated: false,
    });

    expect(
      detectWindowsElevation({
        platform: "win32",
        runSync: () => ({ status: 0 }),
      })
    ).toEqual({
      platform: "win32",
      isWindows: true,
      isElevated: true,
    });

    expect(
      detectWindowsElevation({
        platform: "win32",
        runSync: () => ({ status: 2 }),
      })
    ).toEqual({
      platform: "win32",
      isWindows: true,
      isElevated: false,
    });

    // When `net` fails with spawn error, falls back to PowerShell principal check
    const fallbackRunner = vi
      .fn()
      .mockReturnValueOnce({ status: null, error: new Error("ENOENT") })
      .mockReturnValueOnce({ status: 0 });
    expect(
      detectWindowsElevation({
        platform: "win32",
        runSync: fallbackRunner,
      })
    ).toEqual({
      platform: "win32",
      isWindows: true,
      isElevated: true,
    });
    expect(fallbackRunner).toHaveBeenCalledTimes(2);
  });

  it("handles elevated process launch success, UAC cancellation, errors and non-Windows rejection", async () => {
    const plan = buildWindowsElevationPlan({
      isPackaged: true,
      execPath: "C:\\SkyDuplex\\SkyDuplex.exe",
      argv: ["C:\\SkyDuplex\\SkyDuplex.exe"],
      cwd: "C:\\SkyDuplex",
    });

    await expect(launchElevatedWindowsProcess(plan, { platform: "linux" })).resolves.toMatchObject({
      ok: false,
      error: expect.stringContaining("仅 Windows"),
    });

    const okRunner = vi.fn(async () => ({ code: 0, stderr: "" }));
    await expect(
      launchElevatedWindowsProcess(plan, { platform: "win32", runAsync: okRunner })
    ).resolves.toEqual({ ok: true });
    expect(okRunner).toHaveBeenCalledWith(
      "powershell.exe",
      expect.arrayContaining(["-NoProfile", "-NonInteractive", "-Command", plan.powershellCommand])
    );

    await expect(
      launchElevatedWindowsProcess(plan, {
        platform: "win32",
        runAsync: async () => ({
          code: 1,
          stderr: "Start-Process : The operation was canceled by the user.",
        }),
      })
    ).resolves.toMatchObject({
      ok: false,
      cancelled: true,
    });

    await expect(
      launchElevatedWindowsProcess(plan, {
        platform: "win32",
        runAsync: async () => ({
          code: 1,
          stderr: "Access denied",
        }),
      })
    ).resolves.toEqual({
      ok: false,
      cancelled: false,
      error: "Access denied",
    });
  });
});

describe("main/settingsStore", () => {
  const tempRoots: string[] = [];

  function makeTempDir(): string {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "skyduplex-settings-test-"));
    tempRoots.push(dir);
    return dir;
  }

  afterEach(() => {
    for (const dir of tempRoots.splice(0)) {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("persists and loads settings merged with defaults", () => {
    const root = makeTempDir();
    const userData = path.join(root, "SkyDuplex");
    persistSettingsToDir(userData, {
      ...DEFAULT_APP_SETTINGS,
      realtimeApiKey: "mb_saved_key",
      dryRun: true,
    });
    const loaded = loadSettingsFromDir(userData);
    expect(loaded.realtimeApiKey).toBe("mb_saved_key");
    expect(loaded.dryRun).toBe(true);
    expect(loaded.sidecarUrl).toBe(DEFAULT_APP_SETTINGS.sidecarUrl);
  });

  it("migrates legacy MiniSkydive/settings.json and old 8795/backend localOmniEndpoint", () => {
    const root = makeTempDir();
    const legacyDir = path.join(root, "MiniSkydive");
    const newDir = path.join(root, "SkyDuplex");
    fs.mkdirSync(legacyDir, { recursive: true });
    fs.writeFileSync(
      path.join(legacyDir, "settings.json"),
      JSON.stringify({
        realtimeApiKey: "legacy_key_77",
        localOmniEndpoint: "ws://127.0.0.1:8795/backend",
      }),
      "utf-8"
    );

    const loaded = loadSettingsFromDir(newDir);
    expect(loaded.realtimeApiKey).toBe("legacy_key_77");
    expect(loaded.localOmniEndpoint).toBe(DEFAULT_APP_SETTINGS.localOmniEndpoint);
    expect(fs.existsSync(path.join(newDir, "settings.json"))).toBe(true);
  });

  it("falls back to DEFAULT_APP_SETTINGS when settings.json is corrupted", () => {
    const root = makeTempDir();
    const userData = path.join(root, "SkyDuplex");
    fs.mkdirSync(userData, { recursive: true });
    fs.writeFileSync(path.join(userData, "settings.json"), "{broken json", "utf-8");

    const loaded = loadSettingsFromDir(userData);
    expect(loaded).toEqual(DEFAULT_APP_SETTINGS);
  });
});

describe("main/sidecar SidecarManager utilities", () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    vi.stubGlobal("fetch", originalFetch);
  });

  it("computes URLs, reports health checks, and isolates listener failures", async () => {
    const mgr = new SidecarManager({
      port: 8799,
      repoRoot: os.tmpdir(),
      allowedOrigins: ["http://127.0.0.1:5173"],
    });
    expect(mgr.baseUrl).toBe("http://127.0.0.1:8799");
    expect(mgr.wsUrl).toBe("ws://127.0.0.1:8799/v1/sidecar");

    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    fetchMock.mockResolvedValueOnce({ ok: true });
    await expect(mgr.checkHealth(500)).resolves.toBe(true);

    fetchMock.mockResolvedValueOnce({ ok: false });
    await expect(mgr.checkHealth(500)).resolves.toBe(false);

    fetchMock.mockRejectedValueOnce(new Error("ECONNREFUSED"));
    await expect(mgr.checkHealth(500)).resolves.toBe(false);

    const received: string[] = [];
    mgr.onStatusChange(() => {
      throw new Error("bad listener");
    });
    const unsub = mgr.onStatusChange((st) => received.push(st.state));

    await mgr.stop();
    expect(received).toEqual(["stopped"]);
    expect(mgr.getStatus()).toMatchObject({
      state: "stopped",
      url: "http://127.0.0.1:8799",
      pid: null,
    });
    unsub();
  });
});
