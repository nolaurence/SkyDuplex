/**
 * Electron 主进程 IPC Handler 注册与系统权限快照辅助模块
 */

import { app, dialog, ipcMain, nativeTheme, shell, systemPreferences } from "electron";
import fs from "node:fs";
import type {
  AppSettings,
  ConfirmRequestMessage,
  MacOSPermissionsSnapshot,
  RelaunchAsAdminResult,
  SidecarHealth,
  WindowsElevationStatus,
} from "../shared/protocol";
import type { WindowManager } from "./windows";

/** 读取 macOS 麦克风 / 屏幕录制 / 辅助功能权限快照（非 macOS 返回全授权） */
export function readMacOSPermissionsSnapshot(
  platform: NodeJS.Platform = process.platform,
  sysPrefs: Pick<
    typeof systemPreferences,
    "getMediaAccessStatus" | "isTrustedAccessibilityClient"
  > = systemPreferences
): MacOSPermissionsSnapshot {
  if (platform !== "darwin") {
    return {
      platform,
      isMacOS: false,
      microphone: "granted",
      screen: "granted",
      accessibility: true,
    };
  }
  const norm = (v: string): MacOSPermissionsSnapshot["microphone"] =>
    v === "granted" || v === "denied" || v === "not-determined" || v === "restricted"
      ? v
      : "unknown";
  return {
    platform,
    isMacOS: true,
    microphone: norm(sysPrefs.getMediaAccessStatus("microphone")),
    screen: norm(sysPrefs.getMediaAccessStatus("screen")),
    accessibility: sysPrefs.isTrustedAccessibilityClient(false),
  };
}

export interface MainIpcDeps {
  platform?: NodeJS.Platform;
  getSettings: () => AppSettings;
  saveSettings: (partial: Partial<AppSettings>) => AppSettings;
  getSidecarStatus: () => SidecarHealth | undefined;
  restartSidecar: () => Promise<SidecarHealth | null>;
  getWindows: () => WindowManager | null;
  getWindowsElevation: () => WindowsElevationStatus;
  relaunchAsAdmin: () => Promise<RelaunchAsAdminResult>;
  onConfirmOpen: (req: ConfirmRequestMessage) => void;
  onConfirmDecide: (data: { confirmId: string; approved: boolean; decision?: "allow_once" | "allow_session" | "deny" }) => void;
}

/** 统一注册主进程全部 ipcMain.handle / ipcMain.on 通道 */
export function registerMainIpcHandlers(deps: MainIpcDeps): void {
  const platform = deps.platform ?? process.platform;

  ipcMain.handle("theme:get", () => (nativeTheme.shouldUseDarkColors ? "dark" : "light"));
  ipcMain.handle("settings:get", () => deps.getSettings());
  ipcMain.handle("settings:save", (_ev, partial: Partial<AppSettings>) => deps.saveSettings(partial));
  ipcMain.handle("sidecar:status", () => deps.getSidecarStatus());
  ipcMain.handle("sidecar:restart", async () => deps.restartSidecar());

  ipcMain.handle("permissions:get-macos", () => readMacOSPermissionsSnapshot(platform));
  ipcMain.handle(
    "permissions:request-macos",
    async (_ev, kind: "microphone" | "screen" | "accessibility") => {
      if (platform !== "darwin") {
        return readMacOSPermissionsSnapshot(platform);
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
      return readMacOSPermissionsSnapshot(platform);
    }
  );

  ipcMain.handle("permissions:get-windows-elevation", () => deps.getWindowsElevation());
  ipcMain.handle("app:relaunch-as-admin", () => deps.relaunchAsAdmin());
  ipcMain.handle("app:relaunch", () => {
    app.relaunch();
    app.quit();
  });

  ipcMain.handle("window:open-settings", () => {
    deps.getWindows()?.openSettings();
  });
  ipcMain.on("window:blur-bar", () => {
    deps.getWindows()?.blurFloatingBar();
  });
  ipcMain.on("window:resize-bar", (_ev, height: number) => {
    deps.getWindows()?.resizeFloatingBar(height);
  });

  ipcMain.handle("shell:open-external", async (_ev, url: string) => {
    if (typeof url === "string" && /^https?:\/\//i.test(url)) {
      await shell.openExternal(url);
    }
  });

  ipcMain.handle("dialog:pick-directory", async (_ev, defaultPath?: string) => {
    const wins = deps.getWindows();
    const parentWin =
      wins?.settingsWindow && !wins.settingsWindow.isDestroyed() ? wins.settingsWindow : undefined;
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
    const wins = deps.getWindows();
    const parentWin =
      wins?.settingsWindow && !wins.settingsWindow.isDestroyed() ? wins.settingsWindow : undefined;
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
    deps.getWindows()?.overlayWindow?.webContents.send("overlay:cursor", target);
  });

  ipcMain.handle("confirm:open", (_ev, req: ConfirmRequestMessage) => {
    deps.onConfirmOpen(req);
  });

  ipcMain.handle(
    "confirm:decide",
    (_ev, data: { confirmId: string; approved: boolean; decision?: "allow_once" | "allow_session" | "deny" }) => {
      deps.onConfirmDecide(data);
    }
  );
}
