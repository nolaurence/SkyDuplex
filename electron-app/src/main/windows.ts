import { BrowserWindow, nativeTheme, screen } from "electron";
import path from "node:path";
import { resolveAppIconPath } from "./tray";

function titleBarOverlayOptions(): Electron.TitleBarOverlayOptions {
  const isDark = nativeTheme.shouldUseDarkColors;
  return {
    color: "#00000000",
    symbolColor: isDark ? "#f3f4f6" : "#1f3249",
    height: 40,
  };
}

function surfaceBgColor(): string {
  return nativeTheme.shouldUseDarkColors ? "#151820" : "#f5f7fb";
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

  /** MiniSkydive 风格底部居中透明毛玻璃胶囊悬浮条（跨平台一致，无方形窗口边框） */
  createFloatingBar(): BrowserWindow {
    if (this.barWindow && !this.barWindow.isDestroyed()) {
      this.barWindow.show();
      return this.barWindow;
    }
    const primary = screen.getPrimaryDisplay();
    const { x, y, width, height } = primary.workArea;
    const barW = 602;
    const barH = 92;
    const bx = Math.round(x + (width - barW) / 2);
    const by = Math.round(y + height - barH - 14);

    const win = new BrowserWindow({
      x: bx,
      y: by,
      width: barW,
      height: barH,
      frame: false,
      transparent: true,
      resizable: false,
      maximizable: false,
      minimizable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      hasShadow: false,
      roundedCorners: false,
      focusable: true,
      autoHideMenuBar: true,
      webPreferences: this.commonWebPreferences,
    });

    win.setMenu(null);
    win.setMenuBarVisibility(false);
    // Prevent agent-injected or stray Ctrl+W / Alt+F4 / Ctrl+Q / Ctrl+R shortcuts from closing or reloading the bar
    win.webContents.on("before-input-event", (event, input) => {
      if (input.type !== "keyDown") return;
      const key = (input.key || "").toLowerCase();
      const ctrlOrCmd = input.control || input.meta;
      if (
        (ctrlOrCmd && (key === "w" || key === "q" || key === "r" || key === "f4")) ||
        (input.alt && key === "f4") ||
        key === "f5"
      ) {
        event.preventDefault();
      }
    });

    win.setHasShadow(false);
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

  /** 全屏点击穿透虚拟光标覆盖层 */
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
      enableLargerThanScreen: true,
      autoHideMenuBar: true,
      webPreferences: this.commonWebPreferences,
    });

    const syncOverlayBounds = () => {
      if (win.isDestroyed()) return;
      const b = screen.getPrimaryDisplay().bounds;
      try {
        win.setBounds({ x: b.x, y: b.y, width: b.width, height: b.height }, false);
      } catch {
        // ignore
      }
    };

    win.setMenu(null);
    win.setHasShadow(false);
    win.setAlwaysOnTop(true, "screen-saver");
    win.setIgnoreMouseEvents(true, { forward: true });
    // Force full display bounds (including taskbar area) so Windows DWM does not clamp overlay height to workArea
    syncOverlayBounds();
    win.once("ready-to-show", syncOverlayBounds);
    screen.on("display-metrics-changed", syncOverlayBounds);
    try {
      win.setContentProtection(true);
    } catch {
      // ignore
    }
    void win.loadURL(this.surfaceUrl("overlay"));
    win.on("closed", () => {
      screen.removeListener("display-metrics-changed", syncOverlayBounds);
      this.overlayWindow = null;
    });
    this.overlayWindow = win;
    return win;
  }

  /** MiniSkydive 风格侧边栏分栏设置窗口 */
  openSettings(): BrowserWindow {
    if (this.settingsWindow && !this.settingsWindow.isDestroyed()) {
      this.settingsWindow.show();
      this.settingsWindow.focus();
      return this.settingsWindow;
    }
    const isWin = process.platform === "win32";
    const isMac = process.platform === "darwin";
    const appIcon = isWin ? resolveAppIconPath() || undefined : undefined;
    const win = new BrowserWindow({
      width: 900,
      height: 660,
      minWidth: 760,
      minHeight: 540,
      title: "SkyDuplex 设置",
      ...(appIcon ? { icon: appIcon } : {}),
      autoHideMenuBar: true,
      backgroundColor: surfaceBgColor(),
      ...(isWin
        ? {
            titleBarStyle: "hidden" as const,
            titleBarOverlay: titleBarOverlayOptions(),
            roundedCorners: true,
          }
        : isMac
          ? {
              titleBarStyle: "hiddenInset" as const,
              trafficLightPosition: { x: 14, y: 14 },
            }
          : {}),
      webPreferences: this.commonWebPreferences,
    });
    void win.loadURL(this.surfaceUrl("settings"));
    win.on("closed", () => {
      this.settingsWindow = null;
    });
    this.settingsWindow = win;
    return win;
  }

  /** 高危操作置顶确认弹窗（MiniSkydive 样式） */
  openConfirmDialog(payload: unknown): BrowserWindow {
    if (this.confirmWindow && !this.confirmWindow.isDestroyed()) {
      this.confirmWindow.webContents.send("confirm:payload", payload);
      this.confirmWindow.show();
      this.confirmWindow.focus();
      return this.confirmWindow;
    }
    const primary = screen.getPrimaryDisplay();
    const { x, y, width, height } = primary.workArea;
    const cw = 460;
    const ch = 296;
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
      backgroundColor: surfaceBgColor(),
      ...(isWin
        ? {
            titleBarStyle: "hidden" as const,
            titleBarOverlay: titleBarOverlayOptions(),
            roundedCorners: true,
          }
        : {}),
      webPreferences: this.commonWebPreferences,
    });
    win.setHasShadow(false);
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
    const bg = surfaceBgColor();
    for (const w of [this.settingsWindow, this.confirmWindow]) {
      if (w && !w.isDestroyed()) {
        try {
          w.setBackgroundColor(bg);
          if (process.platform === "win32") {
            w.setTitleBarOverlay(titleBarOverlayOptions());
          }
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

  blurFloatingBar(): void {
    if (this.barWindow && !this.barWindow.isDestroyed() && this.barWindow.isFocused()) {
      try {
        this.barWindow.blur();
      } catch {
        // ignore
      }
    }
  }

  /** Keep the floating bar bottom-anchored while expanding upward for multi-line reply cards */
  resizeFloatingBar(targetHeight: number): void {
    const win = this.barWindow;
    if (!win || win.isDestroyed()) return;
    const clampedH = Math.max(92, Math.min(340, Math.round(Number(targetHeight) || 92)));
    try {
      const b = win.getBounds();
      if (b.height === clampedH) return;
      const disp = screen.getDisplayMatching(b);
      const bottomY = b.y + b.height;
      const nextY = Math.max(disp.workArea.y + 4, bottomY - clampedH);
      win.setBounds({ x: b.x, y: nextY, width: b.width, height: clampedH }, false);
    } catch {
      // ignore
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
