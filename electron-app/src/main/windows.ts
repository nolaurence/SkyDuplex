import { BrowserWindow, nativeTheme, screen } from "electron";
import path from "node:path";

function titleBarOverlayOptions(): Electron.TitleBarOverlayOptions {
  const isDark = nativeTheme.shouldUseDarkColors;
  return {
    color: "#00000000",
    symbolColor: isDark ? "#f3f3f3" : "#1a1a1a",
    height: 36,
  };
}

function applyWindowsMica(win: BrowserWindow): void {
  if (process.platform !== "win32") return;
  try {
    win.setBackgroundMaterial("mica");
  } catch {
    // Windows 10 graceful fallback
  }
}

export class WindowManager {
  public barWindow: BrowserWindow | null = null;
  public overlayWindow: BrowserWindow | null = null;
  public settingsWindow: BrowserWindow | null = null;
  public confirmWindow: BrowserWindow | null = null;

  private readonly preloadPath: string;
  private readonly basePageUrl: string;

  constructor(options: { preloadPath: string; basePageUrl: string }) {
    this.preloadPath = options.preloadPath;
    this.basePageUrl = options.basePageUrl;
  }

  private surfaceUrl(hash: string): string {
    return `${this.basePageUrl}#${hash}`;
  }

  private get commonWebPreferences(): Electron.WebPreferences {
    return {
      preload: this.preloadPath,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      backgroundThrottling: false,
    };
  }

  /** OpenSky 风格底部居中 Windows 11 原生 DWM Mica 悬浮控制条 */
  createFloatingBar(): BrowserWindow {
    if (this.barWindow && !this.barWindow.isDestroyed()) {
      this.barWindow.show();
      return this.barWindow;
    }
    const primary = screen.getPrimaryDisplay();
    const { x, y, width, height } = primary.workArea;
    const barW = 668;
    const barH = 98;
    const bx = Math.round(x + (width - barW) / 2);
    const by = Math.round(y + height - barH - 20);
    const isWin = process.platform === "win32";

    const win = new BrowserWindow({
      x: bx,
      y: by,
      width: barW,
      height: barH,
      // Windows 11 原生 DWM Mica 要求 transparent: false + backgroundColor: "#00000000" + titleBarStyle: "hidden"
      // 不设置 titleBarOverlay 以保持悬浮条无系统三键，同时保留 Win11 原生圆角、阴影与真 Mica 材质
      ...(isWin
        ? {
            titleBarStyle: "hidden" as const,
            transparent: false,
            backgroundColor: "#00000000",
            backgroundMaterial: "mica" as const,
            roundedCorners: true,
          }
        : {
            frame: false,
            transparent: true,
          }),
      resizable: false,
      maximizable: false,
      minimizable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      hasShadow: true,
      focusable: true,
      webPreferences: this.commonWebPreferences,
    });

    applyWindowsMica(win);
    win.setAlwaysOnTop(true, "screen-saver");
    // 截屏自排除，防止 Python 侧视觉模型看到悬浮条
    try {
      win.setContentProtection(true);
    } catch {
      // optional on older builds
    }
    void win.loadURL(this.surfaceUrl("bar"));
    win.on("closed", () => {
      this.barWindow = null;
    });
    this.barWindow = win;
    return win;
  }

  /** 全屏点击穿透虚拟光标 + 实时字幕覆盖层 */
  createCursorOverlay(): BrowserWindow {
    if (this.overlayWindow && !this.overlayWindow.isDestroyed()) {
      return this.overlayWindow;
    }
    const primary = screen.getPrimaryDisplay();
    const { x, y, width, height } = primary.bounds;

    const win = new BrowserWindow({
      x,
      y,
      width,
      height,
      frame: false,
      transparent: true,
      resizable: false,
      movable: false,
      focusable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      hasShadow: false,
      webPreferences: this.commonWebPreferences,
    });

    win.setAlwaysOnTop(true, "screen-saver");
    win.setIgnoreMouseEvents(true, { forward: true });
    try {
      win.setContentProtection(true);
    } catch {
      // ignore
    }
    void win.loadURL(this.surfaceUrl("overlay"));
    win.on("closed", () => {
      this.overlayWindow = null;
    });
    this.overlayWindow = win;
    return win;
  }

  /** Windows 11 原生 DWM Mica 材质 Fluent UI 设置中心 */
  openSettings(): BrowserWindow {
    if (this.settingsWindow && !this.settingsWindow.isDestroyed()) {
      this.settingsWindow.show();
      this.settingsWindow.focus();
      return this.settingsWindow;
    }
    const isWin = process.platform === "win32";
    const win = new BrowserWindow({
      width: 980,
      height: 720,
      minWidth: 840,
      minHeight: 600,
      title: "MiniSkydive 设置",
      autoHideMenuBar: true,
      backgroundColor: isWin ? "#00000000" : nativeTheme.shouldUseDarkColors ? "#202020" : "#f3f3f3",
      ...(isWin
        ? {
            backgroundMaterial: "mica" as const,
            titleBarStyle: "hidden" as const,
            titleBarOverlay: titleBarOverlayOptions(),
            roundedCorners: true,
          }
        : {}),
      webPreferences: this.commonWebPreferences,
    });
    applyWindowsMica(win);
    void win.loadURL(this.surfaceUrl("settings"));
    win.on("closed", () => {
      this.settingsWindow = null;
    });
    this.settingsWindow = win;
    return win;
  }

  /** 高危操作置顶确认弹窗（同步使用 Win11 Mica 材质） */
  openConfirmDialog(payload: unknown): BrowserWindow {
    if (this.confirmWindow && !this.confirmWindow.isDestroyed()) {
      this.confirmWindow.webContents.send("confirm:payload", payload);
      this.confirmWindow.show();
      this.confirmWindow.focus();
      return this.confirmWindow;
    }
    const primary = screen.getPrimaryDisplay();
    const { x, y, width, height } = primary.workArea;
    const cw = 468;
    const ch = 310;
    const isWin = process.platform === "win32";

    const win = new BrowserWindow({
      x: Math.round(x + (width - cw) / 2),
      y: Math.round(y + (height - ch) / 2),
      width: cw,
      height: ch,
      resizable: false,
      minimizable: false,
      maximizable: false,
      alwaysOnTop: true,
      skipTaskbar: true,
      title: "高危操作安全确认",
      autoHideMenuBar: true,
      backgroundColor: isWin ? "#00000000" : nativeTheme.shouldUseDarkColors ? "#202020" : "#ffffff",
      ...(isWin
        ? {
            backgroundMaterial: "mica" as const,
            titleBarStyle: "hidden" as const,
            titleBarOverlay: titleBarOverlayOptions(),
            roundedCorners: true,
          }
        : {}),
      webPreferences: this.commonWebPreferences,
    });
    applyWindowsMica(win);
    win.setAlwaysOnTop(true, "screen-saver");
    void win.loadURL(this.surfaceUrl("confirm"));
    win.webContents.once("did-finish-load", () => {
      win.webContents.send("confirm:payload", payload);
    });
    win.on("closed", () => {
      this.confirmWindow = null;
    });
    this.confirmWindow = win;
    return win;
  }

  syncThemeOverlay(): void {
    if (process.platform !== "win32") return;
    const overlay = titleBarOverlayOptions();
    for (const w of [this.settingsWindow, this.confirmWindow]) {
      if (w && !w.isDestroyed()) {
        try {
          w.setTitleBarOverlay(overlay);
        } catch {
          // ignore
        }
      }
    }
  }

  closeConfirmDialog(): void {
    if (this.confirmWindow && !this.confirmWindow.isDestroyed()) {
      this.confirmWindow.close();
    }
    this.confirmWindow = null;
  }

  broadcast(channel: string, data: unknown): void {
    const wins = [this.barWindow, this.overlayWindow, this.settingsWindow, this.confirmWindow];
    for (const w of wins) {
      if (w && !w.isDestroyed()) {
        w.webContents.send(channel, data);
      }
    }
  }

  toggleFloatingBar(): void {
    if (!this.barWindow || this.barWindow.isDestroyed()) {
      this.createFloatingBar();
      return;
    }
    if (this.barWindow.isVisible()) {
      this.barWindow.hide();
    } else {
      this.barWindow.show();
      this.barWindow.focus();
    }
  }

  destroyAll(): void {
    for (const w of [this.barWindow, this.overlayWindow, this.settingsWindow, this.confirmWindow]) {
      if (w && !w.isDestroyed()) {
        w.destroy();
      }
    }
  }
}

export function resolvePreloadPath(): string {
  return path.join(__dirname, "preload.js");
}
