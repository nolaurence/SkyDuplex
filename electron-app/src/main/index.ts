import { app, dialog, ipcMain, Menu, nativeTheme, session, shell, systemPreferences, Tray } from "electron";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import {
  DEFAULT_APP_SETTINGS,
  type AppSettings,
  type ConfirmRequestMessage,
  type MacOSPermissionsSnapshot,
} from "../shared/protocol";
import { registerGlobalHotkeys, unregisterGlobalHotkeys } from "./hotkeys";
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

function settingsFilePath(): string {
  return path.join(app.getPath("userData"), "settings.json");
}

function loadSettings(): AppSettings {
  try {
    const fp = settingsFilePath();
    if (!fs.existsSync(fp)) {
      // 从旧版 MiniSkydive 配置目录自动迁移已保存的 API Key 与配置
      const legacyFp = path.join(path.dirname(app.getPath("userData")), "MiniSkydive", "settings.json");
      if (fs.existsSync(legacyFp)) {
        fs.mkdirSync(path.dirname(fp), { recursive: true });
        fs.copyFileSync(legacyFp, fp);
      }
    }
    if (fs.existsSync(fp)) {
      const parsed = JSON.parse(fs.readFileSync(fp, "utf-8")) as Partial<AppSettings>;
      const merged = { ...DEFAULT_APP_SETTINGS, ...parsed };
      // 自动迁移旧版失效的 `/backend` 地址到 Sidecar 本地全双工桥接 `/v1/local-omni/ws`
      if (merged.localOmniEndpoint && /127\.0\.0\.1:8795\/backend\/?$/i.test(merged.localOmniEndpoint.trim())) {
        merged.localOmniEndpoint = DEFAULT_APP_SETTINGS.localOmniEndpoint;
      }
      return merged;
    }
  } catch {
    // ignore corrupt settings
  }
  return { ...DEFAULT_APP_SETTINGS };
}

function persistSettings(settings: AppSettings): void {
  const fp = settingsFilePath();
  fs.mkdirSync(path.dirname(fp), { recursive: true });
  fs.writeFileSync(fp, JSON.stringify(settings, null, 2), "utf-8");
}

let currentSettings: AppSettings = DEFAULT_APP_SETTINGS;
let activeConfirmId: string | null = null;
let sidecar: SidecarManager | null = null;
let windows: WindowManager | null = null;
let tray: Tray | null = null;
let staticServer: http.Server | null = null;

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

    tray = setupTray({
      onToggleBar: () => windows?.toggleFloatingBar(),
      onOpenSettings: () => windows?.openSettings(),
      onEmergencyAbort: () => windows?.broadcast("hotkey:abort", null),
      onRestartSidecar: () => void sidecar?.restart(),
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
