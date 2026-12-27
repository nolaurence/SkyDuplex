import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_APP_SETTINGS, type AppSettings } from "../src/shared/protocol";

const electronMockState = vi.hoisted(() => {
  const registeredHotkeys = new Map<string, () => void>();
  const ipcHandleMap = new Map<string, (...args: unknown[]) => unknown>();
  const ipcOnMap = new Map<string, (...args: unknown[]) => unknown>();
  const screenListeners = new Map<string, Set<(...args: unknown[]) => void>>();

  let display = {
    workArea: { x: 0, y: 0, width: 1920, height: 1040 },
    bounds: { x: 0, y: 0, width: 1920, height: 1080 },
  };

  class MockNativeImage {
    readonly source: string;
    readonly empty: boolean;
    resizedTo: { width: number; height: number } | null = null;
    constructor(source: string, empty = false) {
      this.source = source;
      this.empty = empty;
    }
    isEmpty() {
      return this.empty;
    }
    resize(opts: { width: number; height: number }) {
      const next = new MockNativeImage(`${this.source}:resized`, this.empty);
      next.resizedTo = opts;
      return next;
    }
  }

  class MockBrowserWindow {
    static instances: MockBrowserWindow[] = [];
    readonly options: Record<string, unknown>;
    destroyed = false;
    visible = true;
    focused = false;
    bounds: { x: number; y: number; width: number; height: number };
    listeners = new Map<string, Set<(...args: unknown[]) => void>>();
    onceListeners = new Map<string, Set<(...args: unknown[]) => void>>();
    webContentsListeners = new Map<string, Set<(...args: unknown[]) => void>>();
    webContentsOnceListeners = new Map<string, Set<(...args: unknown[]) => void>>();

    setMenu = vi.fn();
    setMenuBarVisibility = vi.fn();
    setHasShadow = vi.fn();
    setAlwaysOnTop = vi.fn();
    setContentProtection = vi.fn();
    setIgnoreMouseEvents = vi.fn();
    setBackgroundColor = vi.fn();
    setTitleBarOverlay = vi.fn();
    loadURL = vi.fn(async () => undefined);
    show = vi.fn(() => {
      this.visible = true;
    });
    hide = vi.fn(() => {
      this.visible = false;
    });
    focus = vi.fn(() => {
      this.focused = true;
    });
    blur = vi.fn(() => {
      this.focused = false;
    });
    close = vi.fn(() => {
      this.destroyed = true;
      this.emit("closed");
    });
    destroy = vi.fn(() => {
      this.destroyed = true;
    });
    setBounds = vi.fn((b: { x: number; y: number; width: number; height: number }) => {
      this.bounds = { ...b };
    });

    webContents = {
      send: vi.fn(),
      on: vi.fn((event: string, cb: (...args: unknown[]) => void) => {
        if (!this.webContentsListeners.has(event)) {
          this.webContentsListeners.set(event, new Set());
        }
        this.webContentsListeners.get(event)!.add(cb);
      }),
      once: vi.fn((event: string, cb: (...args: unknown[]) => void) => {
        if (!this.webContentsOnceListeners.has(event)) {
          this.webContentsOnceListeners.set(event, new Set());
        }
        this.webContentsOnceListeners.get(event)!.add(cb);
      }),
    };

    constructor(options: Record<string, unknown>) {
      this.options = options;
      this.bounds = {
        x: Number(options.x ?? 0),
        y: Number(options.y ?? 0),
        width: Number(options.width ?? 600),
        height: Number(options.height ?? 92),
      };
      MockBrowserWindow.instances.push(this);
    }

    isDestroyed() {
      return this.destroyed;
    }
    isVisible() {
      return this.visible;
    }
    isFocused() {
      return this.focused;
    }
    getBounds() {
      return { ...this.bounds };
    }
    on(event: string, cb: (...args: unknown[]) => void) {
      if (!this.listeners.has(event)) this.listeners.set(event, new Set());
      this.listeners.get(event)!.add(cb);
      return this;
    }
    once(event: string, cb: (...args: unknown[]) => void) {
      if (!this.onceListeners.has(event)) this.onceListeners.set(event, new Set());
      this.onceListeners.get(event)!.add(cb);
      return this;
    }
    emit(event: string, ...args: unknown[]) {
      for (const cb of this.listeners.get(event) ?? []) cb(...args);
      const onces = this.onceListeners.get(event);
      if (onces) {
        this.onceListeners.delete(event);
        for (const cb of onces) cb(...args);
      }
    }
    emitWebContents(event: string, ...args: unknown[]) {
      for (const cb of this.webContentsListeners.get(event) ?? []) cb(...args);
      const onces = this.webContentsOnceListeners.get(event);
      if (onces) {
        this.webContentsOnceListeners.delete(event);
        for (const cb of onces) cb(...args);
      }
    }
  }

  class MockTray {
    static instances: MockTray[] = [];
    readonly icon: MockNativeImage;
    tooltip = "";
    contextMenu: unknown = null;
    listeners = new Map<string, Set<(...args: unknown[]) => void>>();

    setToolTip = vi.fn((tip: string) => {
      this.tooltip = tip;
    });
    setContextMenu = vi.fn((menu: unknown) => {
      this.contextMenu = menu;
    });
    destroy = vi.fn();

    constructor(icon: MockNativeImage) {
      this.icon = icon;
      MockTray.instances.push(this);
    }

    on(event: string, cb: (...args: unknown[]) => void) {
      if (!this.listeners.has(event)) this.listeners.set(event, new Set());
      this.listeners.get(event)!.add(cb);
      return this;
    }

    emit(event: string, ...args: unknown[]) {
      for (const cb of this.listeners.get(event) ?? []) cb(...args);
    }
  }

  const state = {
    MockNativeImage,
    MockBrowserWindow,
    MockTray,
    registeredHotkeys,
    ipcHandleMap,
    ipcOnMap,
    screenListeners,
    iconFromPathReturnsEmpty: false,
    throwOnRegisterKey: null as string | null,
    getDisplay: () => display,
    setDisplay: (next: typeof display) => {
      display = next;
    },
    app: {
      isPackaged: false,
      relaunch: vi.fn(),
      quit: vi.fn(),
    },
    nativeTheme: {
      shouldUseDarkColors: true,
    },
    nativeImage: {
      createFromPath: vi.fn((p: string) => new MockNativeImage(`file:${p}`, state.iconFromPathReturnsEmpty)),
      createFromBitmap: vi.fn(
        (buf: Buffer, opts: { width: number; height: number }) =>
          new MockNativeImage(`bitmap:${opts.width}x${opts.height}:${buf.length}`, false)
      ),
    },
    Menu: {
      buildFromTemplate: vi.fn((template: Array<Record<string, unknown>>) => ({ template })),
    },
    screen: {
      getPrimaryDisplay: vi.fn(() => display),
      getDisplayMatching: vi.fn(() => display),
      on: vi.fn((event: string, cb: (...args: unknown[]) => void) => {
        if (!screenListeners.has(event)) screenListeners.set(event, new Set());
        screenListeners.get(event)!.add(cb);
      }),
      removeListener: vi.fn((event: string, cb: (...args: unknown[]) => void) => {
        screenListeners.get(event)?.delete(cb);
      }),
      emit: (event: string, ...args: unknown[]) => {
        for (const cb of screenListeners.get(event) ?? []) cb(...args);
      },
    },
    globalShortcut: {
      unregisterAll: vi.fn(() => {
        registeredHotkeys.clear();
      }),
      register: vi.fn((accelerator: string, handler: () => void) => {
        if (state.throwOnRegisterKey === accelerator) {
          throw new Error(`Hotkey conflict: ${accelerator}`);
        }
        registeredHotkeys.set(accelerator, handler);
        return true;
      }),
    },
    ipcMain: {
      handle: vi.fn((channel: string, handler: (...args: unknown[]) => unknown) => {
        ipcHandleMap.set(channel, handler);
      }),
      on: vi.fn((channel: string, handler: (...args: unknown[]) => unknown) => {
        ipcOnMap.set(channel, handler);
      }),
    },
    shell: {
      openExternal: vi.fn(async () => undefined),
      openPath: vi.fn(async () => ""),
    },
    dialog: {
      showOpenDialog: vi.fn(async () => ({ canceled: false, filePaths: ["C:\\models"] })),
    },
    systemPreferences: {
      getMediaAccessStatus: vi.fn((_kind: string) => "granted"),
      askForMediaAccess: vi.fn(async () => true),
      isTrustedAccessibilityClient: vi.fn((_prompt: boolean) => true),
    },
  };

  return state;
});

vi.mock("electron", () => ({
  app: electronMockState.app,
  BrowserWindow: electronMockState.MockBrowserWindow,
  Menu: electronMockState.Menu,
  Tray: electronMockState.MockTray,
  nativeImage: electronMockState.nativeImage,
  nativeTheme: electronMockState.nativeTheme,
  screen: electronMockState.screen,
  globalShortcut: electronMockState.globalShortcut,
  ipcMain: electronMockState.ipcMain,
  shell: electronMockState.shell,
  dialog: electronMockState.dialog,
  systemPreferences: electronMockState.systemPreferences,
}));

import { registerGlobalHotkeys, unregisterGlobalHotkeys } from "../src/main/hotkeys";
import { readMacOSPermissionsSnapshot, registerMainIpcHandlers } from "../src/main/ipcHandlers";
import { createAdminRelaunchController } from "../src/main/relaunchAdmin";
import { resolveAppIconPath, setupTray } from "../src/main/tray";
import { resolvePreloadPath, WindowManager } from "../src/main/windows";

const originalPlatform = process.platform;

function setProcessPlatform(platform: NodeJS.Platform) {
  Object.defineProperty(process, "platform", {
    value: platform,
    configurable: true,
  });
}

describe("main/tray", () => {
  beforeEach(() => {
    electronMockState.MockTray.instances = [];
    electronMockState.iconFromPathReturnsEmpty = false;
    electronMockState.app.isPackaged = false;
    setProcessPlatform("win32");
  });

  afterEach(() => {
    setProcessPlatform(originalPlatform);
    vi.restoreAllMocks();
  });

  it("builds menu with and without onRelaunchAsAdmin and triggers all menu & tray click callbacks", () => {
    vi.spyOn(fs, "existsSync").mockReturnValue(true);

    const actions = {
      onToggleBar: vi.fn(),
      onOpenSettings: vi.fn(),
      onEmergencyAbort: vi.fn(),
      onRestartSidecar: vi.fn(),
      onRelaunchAsAdmin: vi.fn(),
      onQuit: vi.fn(),
    };
    const trayWithAdmin = setupTray(actions) as unknown as InstanceType<typeof electronMockState.MockTray>;
    expect(trayWithAdmin.tooltip).toContain("SkyDuplex");

    const tplWithAdmin = (trayWithAdmin.contextMenu as { template: Array<{ label?: string; click?: () => void }> })
      .template;
    expect(tplWithAdmin.some((i) => i.label?.includes("以管理员身份重启"))).toBe(true);

    // 逐项触发菜单回调与左键点击托盘
    for (const item of tplWithAdmin) {
      item.click?.();
    }
    trayWithAdmin.emit("click");

    expect(actions.onToggleBar).toHaveBeenCalledTimes(2);
    expect(actions.onOpenSettings).toHaveBeenCalledTimes(1);
    expect(actions.onEmergencyAbort).toHaveBeenCalledTimes(1);
    expect(actions.onRestartSidecar).toHaveBeenCalledTimes(1);
    expect(actions.onRelaunchAsAdmin).toHaveBeenCalledTimes(1);
    expect(actions.onQuit).toHaveBeenCalledTimes(1);

    // 不传 onRelaunchAsAdmin 时不展示提权菜单项
    const trayNoAdmin = setupTray({
      onToggleBar: vi.fn(),
      onOpenSettings: vi.fn(),
      onEmergencyAbort: vi.fn(),
      onRestartSidecar: vi.fn(),
      onQuit: vi.fn(),
    }) as unknown as InstanceType<typeof electronMockState.MockTray>;
    const tplNoAdmin = (trayNoAdmin.contextMenu as { template: Array<{ label?: string }> }).template;
    expect(tplNoAdmin.some((i) => i.label?.includes("以管理员身份重启"))).toBe(false);
    expect(tplNoAdmin.length).toBe(tplWithAdmin.length - 1);
  });

  it("resolves disk icon, falls back to 32x32 BGRA bitmap when missing/empty & resizes on macOS", () => {
    // 无图标文件 -> resolveAppIconPath 返回 null 并回退 BGRA bitmap
    vi.spyOn(fs, "existsSync").mockReturnValue(false);
    expect(resolveAppIconPath()).toBeNull();
    const trayFallback = setupTray({
      onToggleBar: vi.fn(),
      onOpenSettings: vi.fn(),
      onEmergencyAbort: vi.fn(),
      onRestartSidecar: vi.fn(),
      onQuit: vi.fn(),
    }) as unknown as InstanceType<typeof electronMockState.MockTray>;
    expect(trayFallback.icon.source).toBe("bitmap:32x32:4096");

    // 磁盘图标存在但 createFromPath 返回空图 -> 同样回退 bitmap，且 darwin 下缩放为 18x18
    setProcessPlatform("darwin");
    vi.spyOn(fs, "existsSync").mockReturnValue(true);
    electronMockState.iconFromPathReturnsEmpty = true;
    const trayMac = setupTray({
      onToggleBar: vi.fn(),
      onOpenSettings: vi.fn(),
      onEmergencyAbort: vi.fn(),
      onRestartSidecar: vi.fn(),
      onQuit: vi.fn(),
    }) as unknown as InstanceType<typeof electronMockState.MockTray>;
    expect(trayMac.icon.source).toBe("bitmap:32x32:4096:resized");
    expect(trayMac.icon.resizedTo).toEqual({ width: 18, height: 18 });

    // packaged 模式下优先解析 process.resourcesPath/icon.ico
    electronMockState.app.isPackaged = true;
    Object.defineProperty(process, "resourcesPath", {
      value: "C:\\Program Files\\SkyDuplex\\resources",
      configurable: true,
    });
    expect(resolveAppIconPath()).toBe(path.join("C:\\Program Files\\SkyDuplex\\resources", "icon.ico"));
  });
});

describe("main/windows WindowManager", () => {
  beforeEach(() => {
    electronMockState.MockBrowserWindow.instances = [];
    electronMockState.screenListeners.clear();
    electronMockState.nativeTheme.shouldUseDarkColors = true;
    electronMockState.setDisplay({
      workArea: { x: 0, y: 0, width: 1920, height: 1040 },
      bounds: { x: 0, y: 0, width: 1920, height: 1080 },
    });
    setProcessPlatform("win32");
  });

  afterEach(() => {
    setProcessPlatform(originalPlatform);
    vi.restoreAllMocks();
  });

  it("creates floating bar with content protection, shortcut blocking, reuse & rebuild after destroy", () => {
    const wm = new WindowManager({
      preloadPath: "/abs/preload.js",
      basePageUrl: "http://127.0.0.1:5173",
    });

    const bar = wm.createFloatingBar() as unknown as InstanceType<
      typeof electronMockState.MockBrowserWindow
    >;
    expect(bar.options).toMatchObject({
      width: 602,
      height: 92,
      frame: false,
      transparent: true,
      alwaysOnTop: true,
    });
    expect(bar.setContentProtection).toHaveBeenCalledWith(true);
    expect(bar.loadURL).toHaveBeenCalledWith("http://127.0.0.1:5173#bar");

    // 校验拦截 Ctrl+W / Alt+F4 / F5 等危险按键，放行普通输入
    const preventCtrlW = vi.fn();
    bar.emitWebContents(
      "before-input-event",
      { preventDefault: preventCtrlW },
      { type: "keyDown", key: "w", control: true, meta: false, alt: false }
    );
    expect(preventCtrlW).toHaveBeenCalledTimes(1);

    const preventAltF4 = vi.fn();
    bar.emitWebContents(
      "before-input-event",
      { preventDefault: preventAltF4 },
      { type: "keyDown", key: "F4", control: false, meta: false, alt: true }
    );
    expect(preventAltF4).toHaveBeenCalledTimes(1);

    const preventNormal = vi.fn();
    bar.emitWebContents(
      "before-input-event",
      { preventDefault: preventNormal },
      { type: "keyDown", key: "a", control: false, meta: false, alt: false }
    );
    expect(preventNormal).not.toHaveBeenCalled();

    // 重复调用复用同一实例并 show()
    const reused = wm.createFloatingBar();
    expect(reused).toBe(bar);
    expect(bar.show).toHaveBeenCalledTimes(1);

    // 销毁后重新创建新窗口
    bar.close();
    expect(wm.barWindow).toBeNull();
    const rebuilt = wm.createFloatingBar();
    expect(rebuilt).not.toBe(bar);
  });

  it("creates full-screen click-through cursor overlay and tracks display metrics until closed", () => {
    const wm = new WindowManager({
      preloadPath: "/abs/preload.js",
      basePageUrl: "http://127.0.0.1:5173",
    });

    const overlay = wm.createCursorOverlay() as unknown as InstanceType<
      typeof electronMockState.MockBrowserWindow
    >;
    expect(overlay.setIgnoreMouseEvents).toHaveBeenCalledWith(true, { forward: true });
    expect(overlay.setContentProtection).toHaveBeenCalledWith(true);
    expect(overlay.loadURL).toHaveBeenCalledWith("http://127.0.0.1:5173#overlay");

    // 重复打开复用
    expect(wm.createCursorOverlay()).toBe(overlay);

    // 显示器分辨率变更自动同步 bounds
    electronMockState.setDisplay({
      workArea: { x: 0, y: 0, width: 2560, height: 1400 },
      bounds: { x: 0, y: 0, width: 2560, height: 1440 },
    });
    electronMockState.screen.emit("display-metrics-changed");
    expect(overlay.bounds).toEqual({ x: 0, y: 0, width: 2560, height: 1440 });

    // 关闭后移除屏幕事件监听并允许重建
    overlay.close();
    expect(electronMockState.screen.removeListener).toHaveBeenCalledWith(
      "display-metrics-changed",
      expect.any(Function)
    );
    expect(wm.overlayWindow).toBeNull();
  });

  it("manages settings & confirm dialogs, clamps resizeFloatingBar & filters destroyed windows on broadcast", () => {
    const wm = new WindowManager({
      preloadPath: "/abs/preload.js",
      basePageUrl: "http://127.0.0.1:5173",
    });

    const bar = wm.createFloatingBar() as unknown as InstanceType<
      typeof electronMockState.MockBrowserWindow
    >;
    const settingsWin = wm.openSettings() as unknown as InstanceType<
      typeof electronMockState.MockBrowserWindow
    >;
    expect(settingsWin.loadURL).toHaveBeenCalledWith("http://127.0.0.1:5173#settings");
    expect(wm.openSettings()).toBe(settingsWin);
    expect(settingsWin.focus).toHaveBeenCalled();

    // 确认弹窗首次在 did-finish-load 后发送 payload，复用时立即发送
    const payload1 = { confirmId: "c1", action: "rm" };
    const confirmWin = wm.openConfirmDialog(payload1) as unknown as InstanceType<
      typeof electronMockState.MockBrowserWindow
    >;
    expect(confirmWin.webContents.send).not.toHaveBeenCalled();
    confirmWin.emitWebContents("did-finish-load");
    expect(confirmWin.webContents.send).toHaveBeenCalledWith("confirm:payload", payload1);

    const payload2 = { confirmId: "c2", action: "format" };
    expect(wm.openConfirmDialog(payload2)).toBe(confirmWin);
    expect(confirmWin.webContents.send).toHaveBeenLastCalledWith("confirm:payload", payload2);

    // resizeFloatingBar 高度裁剪（下限 92，上限 340，向上扩展保持底边对齐）
    bar.bounds = { x: 659, y: 934, width: 602, height: 92 };
    bar.setBounds.mockClear();
    wm.resizeFloatingBar(50); // 裁剪回 92，等高不调用 setBounds
    expect(bar.setBounds).not.toHaveBeenCalled();

    wm.resizeFloatingBar(500); // 裁剪至 340，bottomY = 1026 -> nextY = 686
    expect(bar.bounds).toEqual({ x: 659, y: 686, width: 602, height: 340 });

    // 顶部边界保护：不超出 workArea.y + 4
    bar.bounds = { x: 659, y: 20, width: 602, height: 92 };
    wm.resizeFloatingBar(300);
    expect(bar.bounds.y).toBe(4);
    expect(bar.bounds.height).toBe(300);

    // broadcast 仅发送到未销毁窗口
    confirmWin.destroyed = true;
    wm.broadcast("settings:changed", { dryRun: true });
    expect(bar.webContents.send).toHaveBeenCalledWith("settings:changed", { dryRun: true });
    expect(settingsWin.webContents.send).toHaveBeenCalledWith("settings:changed", { dryRun: true });
    expect(confirmWin.webContents.send).not.toHaveBeenCalledWith("settings:changed", expect.anything());

    // toggleFloatingBar / blurFloatingBar / syncThemeOverlay / destroyAll / resolvePreloadPath
    bar.focused = true;
    wm.blurFloatingBar();
    expect(bar.blur).toHaveBeenCalledTimes(1);

    bar.visible = true;
    wm.toggleFloatingBar();
    expect(bar.hide).toHaveBeenCalledTimes(1);
    wm.toggleFloatingBar();
    expect(bar.show).toHaveBeenCalled();
    expect(bar.focus).toHaveBeenCalled();

    wm.syncThemeOverlay();
    expect(settingsWin.setBackgroundColor).toHaveBeenCalledWith("#151820");
    expect(settingsWin.setTitleBarOverlay).toHaveBeenCalled();

    wm.closeConfirmDialog();
    expect(wm.confirmWindow).toBeNull();

    wm.destroyAll();
    expect(bar.destroy).toHaveBeenCalledTimes(1);
    expect(settingsWin.destroy).toHaveBeenCalledTimes(1);

    expect(resolvePreloadPath().endsWith(`${path.sep}preload.js`)).toBe(true);
  });
});

describe("main/hotkeys", () => {
  beforeEach(() => {
    electronMockState.registeredHotkeys.clear();
    electronMockState.throwOnRegisterKey = null;
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("registers all configured hotkeys, tolerates conflicts & unregisters cleanly", () => {
    const onWakeToggle = vi.fn();
    const onEmergencyAbort = vi.fn();
    const onConfirmApprove = vi.fn();
    const onConfirmReject = vi.fn();

    registerGlobalHotkeys({
      wakeHotkey: "CommandOrControl+Shift+Space",
      abortHotkey: "CommandOrControl+Shift+Escape",
      onWakeToggle,
      onEmergencyAbort,
      onConfirmApprove,
      onConfirmReject,
    });

    expect(electronMockState.globalShortcut.unregisterAll).toHaveBeenCalledTimes(1);
    expect(Array.from(electronMockState.registeredHotkeys.keys())).toEqual([
      "CommandOrControl+Shift+Space",
      "CommandOrControl+Shift+Escape",
      "Alt+Y",
      "Alt+N",
    ]);

    electronMockState.registeredHotkeys.get("CommandOrControl+Shift+Space")?.();
    electronMockState.registeredHotkeys.get("CommandOrControl+Shift+Escape")?.();
    electronMockState.registeredHotkeys.get("Alt+Y")?.();
    electronMockState.registeredHotkeys.get("Alt+N")?.();
    expect(onWakeToggle).toHaveBeenCalledTimes(1);
    expect(onEmergencyAbort).toHaveBeenCalledTimes(1);
    expect(onConfirmApprove).toHaveBeenCalledTimes(1);
    expect(onConfirmReject).toHaveBeenCalledTimes(1);

    // 单个快捷键注册失败时捕获警告，不阻断其余快捷键注册，空字符串跳过
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    electronMockState.throwOnRegisterKey = "Alt+Y";
    registerGlobalHotkeys({
      wakeHotkey: "",
      abortHotkey: "Ctrl+Shift+X",
      onWakeToggle,
      onEmergencyAbort,
      onConfirmApprove,
      onConfirmReject,
    });
    expect(warnSpy).toHaveBeenCalledTimes(1);
    expect(electronMockState.registeredHotkeys.has("Ctrl+Shift+X")).toBe(true);
    expect(electronMockState.registeredHotkeys.has("Alt+Y")).toBe(false);
    expect(electronMockState.registeredHotkeys.has("Alt+N")).toBe(true);

    unregisterGlobalHotkeys();
    expect(electronMockState.registeredHotkeys.size).toBe(0);
  });
});

describe("main/relaunchAdmin controller", () => {
  it("rejects non-Windows platforms and blocks concurrent re-entry", async () => {
    const nonWin = createAdminRelaunchController({
      platform: "darwin",
      isPackaged: () => true,
      execPath: () => "/Applications/SkyDuplex",
      argv: () => ["/Applications/SkyDuplex"],
      cwd: () => "/Applications",
      stopSidecar: vi.fn(async () => undefined),
      startSidecar: vi.fn(),
      releaseSingleInstanceLock: vi.fn(),
      requestSingleInstanceLock: vi.fn(() => true),
      scheduleQuit: vi.fn(),
    });
    await expect(nonWin.relaunchAsAdmin()).resolves.toMatchObject({
      ok: false,
      error: expect.stringContaining("仅 Windows"),
    });

    // 并发防重入
    let resolveLaunch!: (r: { ok: boolean }) => void;
    const stopSidecar = vi.fn(async () => undefined);
    const releaseLock = vi.fn();
    const scheduleQuit = vi.fn();
    const controller = createAdminRelaunchController({
      platform: "win32",
      isPackaged: () => true,
      execPath: () => "C:\\SkyDuplex\\SkyDuplex.exe",
      argv: () => ["C:\\SkyDuplex\\SkyDuplex.exe"],
      cwd: () => "C:\\SkyDuplex",
      stopSidecar,
      startSidecar: vi.fn(),
      releaseSingleInstanceLock: releaseLock,
      requestSingleInstanceLock: vi.fn(() => true),
      scheduleQuit,
      launchElevated: () =>
        new Promise((resolve) => {
          resolveLaunch = resolve;
        }),
    });

    const first = controller.relaunchAsAdmin();
    expect(controller.isInProgress()).toBe(true);
    await expect(controller.relaunchAsAdmin()).resolves.toEqual({
      ok: false,
      error: "正在等待管理员权限确认...",
    });

    resolveLaunch({ ok: true });
    await expect(first).resolves.toEqual({ ok: true });
    expect(stopSidecar).toHaveBeenCalledTimes(1);
    expect(releaseLock).toHaveBeenCalledTimes(1);
    expect(scheduleQuit).toHaveBeenCalledTimes(1);
    expect(controller.isInProgress()).toBe(false);
  });

  it("restores single-instance lock and sidecar when UAC is cancelled or launch fails", async () => {
    const startSidecar = vi.fn();
    const requestLock = vi.fn(() => true);
    const scheduleQuit = vi.fn();

    const controller = createAdminRelaunchController({
      platform: "win32",
      isPackaged: () => false,
      execPath: () => "C:\\electron\\electron.exe",
      argv: () => ["electron.exe", "."],
      cwd: () => "F:\\projects\\SkyDuplex\\electron-app",
      stopSidecar: vi.fn(async () => undefined),
      startSidecar,
      releaseSingleInstanceLock: vi.fn(),
      requestSingleInstanceLock: requestLock,
      scheduleQuit,
      launchElevated: vi.fn(async () => ({
        ok: false,
        cancelled: true,
        error: "用户取消了管理员权限确认（UAC）",
      })),
    });

    const res = await controller.relaunchAsAdmin();
    expect(res).toMatchObject({ ok: false, cancelled: true });
    expect(requestLock).toHaveBeenCalledTimes(1);
    expect(startSidecar).toHaveBeenCalledTimes(1);
    expect(scheduleQuit).not.toHaveBeenCalled();
    expect(controller.isInProgress()).toBe(false);
  });
});

describe("main/ipcHandlers", () => {
  const tempDirs: string[] = [];

  beforeEach(() => {
    electronMockState.ipcHandleMap.clear();
    electronMockState.ipcOnMap.clear();
    electronMockState.MockBrowserWindow.instances = [];
    electronMockState.nativeTheme.shouldUseDarkColors = true;
    electronMockState.shell.openExternal.mockClear();
    electronMockState.shell.openPath.mockClear();
    electronMockState.dialog.showOpenDialog.mockClear();
    electronMockState.app.relaunch.mockClear();
    electronMockState.app.quit.mockClear();
  });

  afterEach(() => {
    for (const d of tempDirs.splice(0)) {
      fs.rmSync(d, { recursive: true, force: true });
    }
    vi.restoreAllMocks();
  });

  it("reads macOS permission snapshots for non-darwin and darwin with status normalization", () => {
    expect(readMacOSPermissionsSnapshot("win32")).toEqual({
      platform: "win32",
      isMacOS: false,
      microphone: "granted",
      screen: "granted",
      accessibility: true,
    });

    const fakePrefs = {
      getMediaAccessStatus: vi.fn((kind: string) => (kind === "microphone" ? "not-determined" : "weird_state")),
      isTrustedAccessibilityClient: vi.fn(() => false),
    };
    expect(readMacOSPermissionsSnapshot("darwin", fakePrefs as never)).toEqual({
      platform: "darwin",
      isMacOS: true,
      microphone: "not-determined",
      screen: "unknown",
      accessibility: false,
    });
  });

  it("registers and executes main IPC channels with URL allowlist, dialogs, windows & macOS requests", async () => {
    let settings: AppSettings = { ...DEFAULT_APP_SETTINGS };
    const wm = new WindowManager({ preloadPath: "/preload.js", basePageUrl: "http://127.0.0.1:5173" });
    const overlay = wm.createCursorOverlay() as unknown as InstanceType<
      typeof electronMockState.MockBrowserWindow
    >;
    const bar = wm.createFloatingBar() as unknown as InstanceType<typeof electronMockState.MockBrowserWindow>;
    bar.focused = true;

    const restartSidecar = vi.fn(async () => ({
      running: true,
      managed: true,
      url: "http://127.0.0.1:8790",
      pid: 1234,
      state: "running",
      lastError: null,
      restartCount: 0,
    }));
    const relaunchAsAdmin = vi.fn(async () => ({ ok: true }));
    const onConfirmOpen = vi.fn();
    const onConfirmDecide = vi.fn();

    registerMainIpcHandlers({
      platform: "darwin",
      getSettings: () => settings,
      saveSettings: (partial) => {
        settings = { ...settings, ...partial };
        return settings;
      },
      getSidecarStatus: () => ({
        running: true,
        managed: true,
        url: "http://127.0.0.1:8790",
        pid: 100,
        state: "running",
        lastError: null,
        restartCount: 0,
      }),
      restartSidecar,
      getWindows: () => wm,
      getWindowsElevation: () => ({ platform: "darwin", isWindows: false, isElevated: false }),
      relaunchAsAdmin,
      onConfirmOpen,
      onConfirmDecide,
    });

    const invoke = (ch: string, ...args: unknown[]) => electronMockState.ipcHandleMap.get(ch)?.({}, ...args);
    const emit = (ch: string, ...args: unknown[]) => electronMockState.ipcOnMap.get(ch)?.({}, ...args);

    expect(invoke("theme:get")).toBe("dark");
    expect(invoke("settings:save", { dryRun: true })).toMatchObject({ dryRun: true });
    expect(invoke("settings:get")).toMatchObject({ dryRun: true });
    expect(invoke("sidecar:status")).toMatchObject({ pid: 100 });
    await expect(invoke("sidecar:restart")).resolves.toMatchObject({ pid: 1234 });
    await expect(invoke("app:relaunch-as-admin")).resolves.toEqual({ ok: true });

    invoke("app:relaunch");
    expect(electronMockState.app.relaunch).toHaveBeenCalledTimes(1);
    expect(electronMockState.app.quit).toHaveBeenCalledTimes(1);

    // 窗口操作与光标广播
    invoke("window:open-settings");
    expect(wm.settingsWindow).not.toBeNull();
    emit("window:blur-bar");
    expect(bar.blur).toHaveBeenCalledTimes(1);
    emit("window:resize-bar", 200);
    expect(bar.bounds.height).toBe(200);
    emit("overlay:cursor", { x: 10, y: 20 });
    expect(overlay.webContents.send).toHaveBeenCalledWith("overlay:cursor", { x: 10, y: 20 });

    // 外链仅放行 http/https，拒绝危险协议
    await invoke("shell:open-external", "https://example.com/docs");
    await invoke("shell:open-external", "file:///etc/passwd");
    await invoke("shell:open-external", "javascript:alert(1)");
    expect(electronMockState.shell.openExternal).toHaveBeenCalledTimes(1);
    expect(electronMockState.shell.openExternal).toHaveBeenCalledWith("https://example.com/docs");

    // macOS 权限请求路径（microphone not-determined / denied, accessibility, screen）
    electronMockState.systemPreferences.getMediaAccessStatus.mockReturnValueOnce("not-determined");
    await invoke("permissions:request-macos", "microphone");
    expect(electronMockState.systemPreferences.askForMediaAccess).toHaveBeenCalledWith("microphone");

    electronMockState.systemPreferences.getMediaAccessStatus.mockReturnValueOnce("denied");
    await invoke("permissions:request-macos", "microphone");
    await invoke("permissions:request-macos", "accessibility");
    await invoke("permissions:request-macos", "screen");
    expect(electronMockState.systemPreferences.isTrustedAccessibilityClient).toHaveBeenCalledWith(true);
    expect(electronMockState.shell.openExternal).toHaveBeenCalledWith(
      expect.stringContaining("Privacy_ScreenCapture")
    );

    // 文件对话框：目录选择（成功与取消）和 GGUF 多选
    electronMockState.dialog.showOpenDialog.mockResolvedValueOnce({
      canceled: false,
      filePaths: ["D:\\Models"],
    });
    await expect(invoke("dialog:pick-directory")).resolves.toBe("D:\\Models");
    electronMockState.dialog.showOpenDialog.mockResolvedValueOnce({ canceled: true, filePaths: [] });
    await expect(invoke("dialog:pick-directory")).resolves.toBeNull();

    electronMockState.dialog.showOpenDialog.mockResolvedValueOnce({
      canceled: false,
      filePaths: ["a.gguf", "mmproj.gguf"],
    });
    await expect(invoke("dialog:pick-gguf")).resolves.toEqual(["a.gguf", "mmproj.gguf"]);

    // shell:open-path 自动创建目录并打开
    const tmpDir = path.join(os.tmpdir(), `skyduplex-open-path-${Date.now()}`);
    tempDirs.push(tmpDir);
    await invoke("shell:open-path", tmpDir);
    expect(fs.existsSync(tmpDir)).toBe(true);
    expect(electronMockState.shell.openPath).toHaveBeenCalledWith(tmpDir);

    // 高危确认弹窗通道
    invoke("confirm:open", { confirmId: "c_9" });
    invoke("confirm:decide", { confirmId: "c_9", approved: true });
    expect(onConfirmOpen).toHaveBeenCalledWith({ confirmId: "c_9" });
    expect(onConfirmDecide).toHaveBeenCalledWith({ confirmId: "c_9", approved: true });
  });
});
