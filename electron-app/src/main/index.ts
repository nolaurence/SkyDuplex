import { app, dialog, ipcMain, Menu, nativeTheme, session, shell, systemPreferences, Tray } from "electron";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import {
  DEFAULT_APP_SETTINGS,
  type AppSettings,
  type ConfirmRequestMessage,
  type MacOSPermissionsSnapshot,
  type RelaunchAsAdminResult,
  type WindowsElevationStatus,
} from "../shared/protocol";
import {
  buildWindowsElevationPlan,
  detectWindowsElevation,
  launchElevatedWindowsProcess,
} from "./elevation";
import { registerGlobalHotkeys, unregisterGlobalHotkeys } from "./hotkeys";
import { loadSettingsFromDir, persistSettingsToDir } from "./settingsStore";
import { SidecarManager } from "./sidecar";
import { setupTray } from "./tray";
import { resolvePreloadPath, WindowManager } from "./windows";

const MIME_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".woff2": "font/woff2",
};

function startStaticRendererServer(distDir: string): Promise<{ server: http.Server; origin: string }> {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      const reqPath = (req.url || "/").split("?")[0];
      const safeRel = path.normalize(reqPath === "/" ? "/index.html" : reqPath).replace(/^(\.\.(\/|\\|$))+/, "");
      let filePath = path.join(distDir, safeRel);
      if (!fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
        filePath = path.join(distDir, "index.html");
      }
      const ext = path.extname(filePath).toLowerCase();
      try {
        const content = fs.readFileSync(filePath);
        res.writeHead(200, {
          "Content-Type": MIME_TYPES[ext] || "application/octet-stream",
          "Content-Length": content.length,
        });
        res.end(content);
      } catch {
        res.writeHead(404);
        res.end("Not Found");
      }
    });
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      if (!addr || typeof addr === "string") {
        reject(new Error("无法绑定本地静态资源端口"));
        return;
      }
      resolve({ server, origin: `http://127.0.0.1:${addr.port}` });
    });
  });
}

app.setName("SkyDuplex");
// Enable browser-wide AudioService AEC as defense-in-depth for macOS/Linux and fallback capture
app.commandLine.appendSwitch("enable-features", "ChromeWideEchoCancellation");

function loadSettings(): AppSettings {
  return loadSettingsFromDir(app.getPath("userData"));
}

function persistSettings(settings: AppSettings): void {
  persistSettingsToDir(app.getPath("userData"), settings);
}

let currentSettings: AppSettings = DEFAULT_APP_SETTINGS;
let activeConfirmId: string | null = null;
let sidecar: SidecarManager | null = null;
let windows: WindowManager | null = null;
let tray: Tray | null = null;
let staticServer: http.Server | null = null;
let cachedElevationStatus: WindowsElevationStatus | null = null;
let relaunchAsAdminInProgress = false;

function getWindowsElevation(): WindowsElevationStatus {
  if (!cachedElevationStatus) {
    cachedElevationStatus = detectWindowsElevation();
  }
  return cachedElevationStatus;
}

async function performRelaunchAsAdmin(): Promise<RelaunchAsAdminResult> {
  if (process.platform !== "win32") {
    return { ok: false, error: "仅 Windows 平台支持以管理员身份重启" };
  }
  if (relaunchAsAdminInProgress) {
    return { ok: false, error: "正在等待管理员权限确认..." };
  }
  relaunchAsAdminInProgress = true;
  try {
    // 先优雅停止当前非管理员 Sidecar，避免新管理员实例误复用旧非提权 Sidecar 端口
    if (sidecar) {
      await sidecar.stop();
    }
    // 释放单实例锁，确保新拉起的管理员实例可立即获取单实例锁
    app.releaseSingleInstanceLock();

    const plan = buildWindowsElevationPlan({
      isPackaged: app.isPackaged,
      execPath: process.execPath,
      argv: process.argv,
      cwd: app.isPackaged ? path.dirname(process.execPath) : process.cwd(),
    });
    const res = await launchElevatedWindowsProcess(plan);
    if (res.ok) {
      setImmediate(() => app.quit());
      return res;
    }

    // 用户取消 UAC 或拉起失败时恢复单实例锁与 Sidecar
    app.requestSingleInstanceLock();
    if (sidecar) {
      void sidecar.start();
    }
    return res;
  } finally {
    relaunchAsAdminInProgress = false;
  }
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    windows?.createFloatingBar();
  });

  app.whenReady().then(async () => {
    currentSettings = loadSettings();

    // Remove Electron's default application menu on Windows/Linux so default accelerators
    // (Ctrl+W close window, Ctrl+Q quit, Ctrl+R reload) never close SkyDuplex during agent hotkeys.
    if (process.platform !== "darwin") {
      Menu.setApplicationMenu(null);
    }

    // Auto-grant microphone permission inside our own trusted local origin for Chromium AEC
    session.defaultSession.setPermissionRequestHandler((_wc, permission, callback) => {
      if (permission === "media") {
        callback(true);
      } else {
        callback(false);
      }
    });

    const devServerUrl = process.env.VITE_DEV_SERVER_URL;
    let basePageUrl = devServerUrl || "";
    const allowedOrigins = ["http://127.0.0.1:5173", "http://localhost:5173"];

    if (!basePageUrl) {
      const distRenderer = path.resolve(__dirname, "../../renderer");
      const started = await startStaticRendererServer(distRenderer);
      staticServer = started.server;
      basePageUrl = started.origin;
      allowedOrigins.push(started.origin);
    }

    const repoRoot = app.isPackaged
      ? path.join(process.resourcesPath, "backend")
      : path.resolve(__dirname, "../../../..");
    sidecar = new SidecarManager({
      port: 8790,
      repoRoot,
      allowedOrigins,
      isPackaged: app.isPackaged,
      userDataDir: app.getPath("userData"),
    });
    windows = new WindowManager({
      preloadPath: resolvePreloadPath(),
      basePageUrl,
    });

    sidecar.onStatusChange((st) => {
      windows?.broadcast("sidecar:status", st);
    });

    nativeTheme.on("updated", () => {
      windows?.syncThemeOverlay();
      windows?.broadcast("theme:changed", nativeTheme.shouldUseDarkColors ? "dark" : "light");
    });

    // IPC handlers
    ipcMain.handle("theme:get", () => (nativeTheme.shouldUseDarkColors ? "dark" : "light"));
    ipcMain.handle("settings:get", () => currentSettings);
    ipcMain.handle("settings:save", (_ev, partial: Partial<AppSettings>) => {
      currentSettings = { ...currentSettings, ...partial };
      persistSettings(currentSettings);
      registerHotkeys();
      windows?.broadcast("settings:changed", currentSettings);
      return currentSettings;
    });
    ipcMain.handle("sidecar:status", () => sidecar?.getStatus());
    ipcMain.handle("sidecar:restart", async () => (sidecar ? sidecar.restart() : null));

    const readMacOSPermissions = (): MacOSPermissionsSnapshot => {
      if (process.platform !== "darwin") {
        return {
          platform: process.platform,
          isMacOS: false,
          microphone: "granted",
          screen: "granted",
          accessibility: true,
        };
      }
      const norm = (v: string): MacOSPermissionsSnapshot["microphone"] =>
        v === "granted" || v === "denied" || v === "not-determined" || v === "restricted" ? v : "unknown";
      return {
        platform: process.platform,
        isMacOS: true,
        microphone: norm(systemPreferences.getMediaAccessStatus("microphone")),
        screen: norm(systemPreferences.getMediaAccessStatus("screen")),
        accessibility: systemPreferences.isTrustedAccessibilityClient(false),
      };
    };

    ipcMain.handle("permissions:get-macos", () => readMacOSPermissions());
    ipcMain.handle(
      "permissions:request-macos",
      async (_ev, kind: "microphone" | "screen" | "accessibility") => {
        if (process.platform !== "darwin") {
          return readMacOSPermissions();
        }
        if (kind === "microphone") {
          const cur = systemPreferences.getMediaAccessStatus("microphone");
          if (cur === "not-determined") {
            await systemPreferences.askForMediaAccess("microphone");
          } else if (cur !== "granted") {
            await shell.openExternal(
              "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
            );
          }
        } else if (kind === "accessibility") {
          systemPreferences.isTrustedAccessibilityClient(true);
          await shell.openExternal(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
          );
        } else if (kind === "screen") {
          await shell.openExternal(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
          );
        }
        return readMacOSPermissions();
      }
    );
    ipcMain.handle("permissions:get-windows-elevation", () => getWindowsElevation());
    ipcMain.handle("app:relaunch-as-admin", () => performRelaunchAsAdmin());
    ipcMain.handle("app:relaunch", () => {
      app.relaunch();
      app.quit();
    });
    ipcMain.handle("window:open-settings", () => {
      windows?.openSettings();
    });
    ipcMain.on("window:blur-bar", () => {
      windows?.blurFloatingBar();
    });
    ipcMain.on("window:resize-bar", (_ev, height: number) => {
      windows?.resizeFloatingBar(height);
    });
    ipcMain.handle("shell:open-external", async (_ev, url: string) => {
      if (typeof url === "string" && /^https?:\/\//i.test(url)) {
        await shell.openExternal(url);
      }
    });
    ipcMain.handle("dialog:pick-directory", async (_ev, defaultPath?: string) => {
      const parentWin = windows?.settingsWindow && !windows.settingsWindow.isDestroyed()
        ? windows.settingsWindow
        : undefined;
      const opts: Electron.OpenDialogOptions = {
        title: "选择本地模型存储目录",
        properties: ["openDirectory", "createDirectory"],
        ...(defaultPath && fs.existsSync(defaultPath) ? { defaultPath } : {}),
      };
      const res = parentWin
        ? await dialog.showOpenDialog(parentWin, opts)
        : await dialog.showOpenDialog(opts);
      if (res.canceled || !res.filePaths.length) {
        return null;
      }
      return res.filePaths[0];
    });
    ipcMain.handle("dialog:pick-gguf", async (_ev, defaultPath?: string) => {
      const parentWin = windows?.settingsWindow && !windows.settingsWindow.isDestroyed()
        ? windows.settingsWindow
        : undefined;
      const opts: Electron.OpenDialogOptions = {
        title: "选择本地 GGUF 模型权重文件（可多选主权重与 mmproj）",
        properties: ["openFile", "multiSelections"],
        filters: [{ name: "GGUF 量化模型", extensions: ["gguf"] }],
        ...(defaultPath && fs.existsSync(defaultPath) ? { defaultPath } : {}),
      };
      const res = parentWin
        ? await dialog.showOpenDialog(parentWin, opts)
        : await dialog.showOpenDialog(opts);
      if (res.canceled || !res.filePaths.length) {
        return [];
      }
      return res.filePaths;
    });
    ipcMain.handle("shell:open-path", async (_ev, dirPath: string) => {
      if (typeof dirPath === "string" && dirPath.trim()) {
        fs.mkdirSync(dirPath, { recursive: true });
        await shell.openPath(dirPath);
      }
    });
    ipcMain.on("overlay:cursor", (_ev, target) => {
      windows?.overlayWindow?.webContents.send("overlay:cursor", target);
    });
    ipcMain.handle("confirm:open", (_ev, req: ConfirmRequestMessage) => {
      activeConfirmId = req.confirmId;
      windows?.openConfirmDialog(req);
    });
    ipcMain.handle("confirm:decide", (_ev, data: { confirmId: string; approved: boolean }) => {
      activeConfirmId = null;
      windows?.closeConfirmDialog();
      windows?.broadcast("confirm:decided", data);
    });

    const registerHotkeys = () => {
      registerGlobalHotkeys({
        wakeHotkey: currentSettings.wakeHotkey,
        abortHotkey: currentSettings.abortHotkey,
        onWakeToggle: () => {
          windows?.createFloatingBar();
          windows?.broadcast("hotkey:wake", null);
        },
        onEmergencyAbort: () => {
          windows?.closeConfirmDialog();
          activeConfirmId = null;
          windows?.broadcast("hotkey:abort", null);
        },
        onConfirmApprove: () => {
          if (activeConfirmId) {
            const cid = activeConfirmId;
            activeConfirmId = null;
            windows?.closeConfirmDialog();
            windows?.broadcast("confirm:decided", { confirmId: cid, approved: true });
          }
        },
        onConfirmReject: () => {
          if (activeConfirmId) {
            const cid = activeConfirmId;
            activeConfirmId = null;
            windows?.closeConfirmDialog();
            windows?.broadcast("confirm:decided", { confirmId: cid, approved: false });
          }
        },
      });
    };

    registerHotkeys();

    const winElevation = getWindowsElevation();
    tray = setupTray({
      onToggleBar: () => windows?.toggleFloatingBar(),
      onOpenSettings: () => windows?.openSettings(),
      onEmergencyAbort: () => windows?.broadcast("hotkey:abort", null),
      onRestartSidecar: () => void sidecar?.restart(),
      ...(winElevation.isWindows && !winElevation.isElevated
        ? { onRelaunchAsAdmin: () => void performRelaunchAsAdmin() }
        : {}),
      onQuit: () => app.quit(),
    });

    windows.createCursorOverlay();
    const barWin = windows.createFloatingBar();
    // Never let an accidental WM_CLOSE / Alt+F4 / Ctrl+W kill the entire app; only tray Quit exits.
    barWin.on("close", (event) => {
      if (!isQuitting) {
        event.preventDefault();
        barWin.hide();
      }
    });

    // Start Python Sidecar asynchronously so UI renders immediately
    void sidecar.start();
  });

  let isQuitting = false;
  let cleanupDone = false;

  app.on("before-quit", (event) => {
    if (cleanupDone) {
      return;
    }
    event.preventDefault();
    if (isQuitting) {
      return;
    }
    isQuitting = true;
    unregisterGlobalHotkeys();
    tray?.destroy();
    tray = null;
    windows?.destroyAll();
    staticServer?.close();
    const stopPromise = sidecar ? sidecar.stop() : Promise.resolve();
    void stopPromise.finally(() => {
      cleanupDone = true;
      app.exit(0);
    });
  });

  app.on("will-quit", () => {
    if (!cleanupDone) {
      sidecar?.stopSync();
      cleanupDone = true;
    }
  });

  for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"] as const) {
    process.on(sig, () => {
      if (!cleanupDone) {
        sidecar?.stopSync();
        cleanupDone = true;
      }
      app.exit(0);
    });
  }

  process.on("exit", () => {
    if (!cleanupDone) {
      sidecar?.stopSync();
      cleanupDone = true;
    }
  });

  app.on("window-all-closed", () => {
    if (!isQuitting) {
      app.quit();
    }
  });
}
