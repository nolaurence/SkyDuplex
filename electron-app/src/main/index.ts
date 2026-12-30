import { app, Menu, nativeTheme, session, Tray } from "electron";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import {
  DEFAULT_APP_SETTINGS,
  type AppSettings,
  type ConfirmRequestMessage,
  type WindowsElevationStatus,
} from "../shared/protocol";
import { detectWindowsElevation } from "./elevation";
import { registerGlobalHotkeys, unregisterGlobalHotkeys } from "./hotkeys";
import { registerMainIpcHandlers } from "./ipcHandlers";
import { createAdminRelaunchController } from "./relaunchAdmin";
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

function getWindowsElevation(): WindowsElevationStatus {
  if (!cachedElevationStatus) {
    cachedElevationStatus = detectWindowsElevation();
  }
  return cachedElevationStatus;
}

const adminRelaunchController = createAdminRelaunchController({
  isPackaged: () => app.isPackaged,
  execPath: () => process.execPath,
  argv: () => process.argv,
  cwd: () => process.cwd(),
  stopSidecar: async () => {
    if (sidecar) {
      await sidecar.stop();
    }
  },
  startSidecar: () => {
    if (sidecar) {
      void sidecar.start();
    }
  },
  releaseSingleInstanceLock: () => app.releaseSingleInstanceLock(),
  requestSingleInstanceLock: () => app.requestSingleInstanceLock(),
  scheduleQuit: () => {
    setImmediate(() => app.quit());
  },
});

const performRelaunchAsAdmin = () => adminRelaunchController.relaunchAsAdmin();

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

    registerMainIpcHandlers({
      getSettings: () => currentSettings,
      saveSettings: (partial: Partial<AppSettings>) => {
        currentSettings = { ...currentSettings, ...partial };
        persistSettings(currentSettings);
        registerHotkeys();
        windows?.broadcast("settings:changed", currentSettings);
        return currentSettings;
      },
      getSidecarStatus: () => sidecar?.getStatus(),
      restartSidecar: async () => (sidecar ? sidecar.restart() : null),
      getWindows: () => windows,
      getWindowsElevation: () => getWindowsElevation(),
      relaunchAsAdmin: () => performRelaunchAsAdmin(),
      onConfirmOpen: (req: ConfirmRequestMessage) => {
        activeConfirmId = req.confirmId;
        windows?.openConfirmDialog(req);
      },
      onConfirmDecide: (data: { confirmId: string; approved: boolean; decision?: "allow_once" | "allow_session" | "deny" }) => {
        activeConfirmId = null;
        windows?.closeConfirmDialog();
        windows?.broadcast("confirm:decided", data);
      },
    });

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
