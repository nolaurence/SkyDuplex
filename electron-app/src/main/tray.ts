import { app, Menu, Tray, nativeImage } from "electron";
import fs from "node:fs";
import path from "node:path";

export interface TrayActions {
  onToggleBar: () => void;
  onOpenSettings: () => void;
  onEmergencyAbort: () => void;
  onRestartSidecar: () => void;
  onRelaunchAsAdmin?: () => void;
  onQuit: () => void;
}

function createFallbackBitmapIcon(): Electron.NativeImage {
  // Pure BGRA 32x32 bitmap fallback (Electron Windows NativeImage does NOT decode data:image/svg+xml)
  const size = 32;
  const buf = Buffer.alloc(size * size * 4);
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const idx = (y * size + x) * 4;
      const inBox = x >= 2 && x <= 29 && y >= 2 && y <= 29;
      if (!inBox) continue;
      // Rounded corners (r=7)
      const dx = x < 9 ? 9 - x : x > 22 ? x - 22 : 0;
      const dy = y < 9 ? 9 - y : y > 22 ? y - 22 : 0;
      if (dx * dx + dy * dy > 49) continue;

      const t = (x + y) / (2 * size);
      // Indigo (#4f46e5) -> Sky Cyan (#22d3ee) gradient in BGRA order
      let r = Math.round(79 + (34 - 79) * t);
      let g = Math.round(70 + (211 - 70) * t);
      let b = Math.round(229 + (238 - 229) * t);

      // Crisp white chevron/arrow glyph in center
      const nx = (x - 16) / 10;
      const ny = (y - 16) / 10;
      const inGlyph =
        ny >= -0.65 &&
        ny <= 0.55 &&
        Math.abs(nx) <= (ny + 0.72) * 0.72 &&
        !(ny > 0.12 && Math.abs(nx) < (ny - 0.12) * 1.15);
      if (inGlyph) {
        r = 255;
        g = 255;
        b = 255;
      }

      buf[idx] = b;
      buf[idx + 1] = g;
      buf[idx + 2] = r;
      buf[idx + 3] = 255;
    }
  }
  return nativeImage.createFromBitmap(buf, { width: size, height: size });
}

export function resolveAppIconPath(): string | null {
  const candidates = [
    app.isPackaged ? path.join(process.resourcesPath, "icon.ico") : "",
    path.resolve(__dirname, "../../../build/icon.ico"),
    path.resolve(__dirname, "../../build/icon.ico"),
  ].filter(Boolean);
  for (const p of candidates) {
    if (fs.existsSync(p)) {
      return p;
    }
  }
  return null;
}

function createTrayIcon(): Electron.NativeImage {
  // On Windows, nativeImage.createFromDataURL("data:image/svg+xml...") returns an empty image.
  // Load our multi-size icon.ico from disk first, falling back to a raw BGRA bitmap.
  const iconPath = resolveAppIconPath();
  if (iconPath) {
    const img = nativeImage.createFromPath(iconPath);
    if (!img.isEmpty()) {
      return process.platform === "darwin" ? img.resize({ width: 18, height: 18 }) : img;
    }
  }
  const fallback = createFallbackBitmapIcon();
  return process.platform === "darwin" ? fallback.resize({ width: 18, height: 18 }) : fallback;
}

export function setupTray(actions: TrayActions): Tray {
  const tray = new Tray(createTrayIcon());
  tray.setToolTip("SkyDuplex — 全双工桌面语音助手");

  const menu = Menu.buildFromTemplate([
    { label: "显示 / 隐藏悬浮控制条", click: actions.onToggleBar },
    { label: "打开设置中心 (Antigravity / 模型)", click: actions.onOpenSettings },
    { type: "separator" },
    { label: "立即急停当前任务 (Ctrl+Shift+Esc)", click: actions.onEmergencyAbort },
    { label: "重启 Python 引擎 (Sidecar)", click: actions.onRestartSidecar },
    ...(actions.onRelaunchAsAdmin
      ? [{ label: "以管理员身份重启 (Windows UIPI)", click: actions.onRelaunchAsAdmin }]
      : []),
    { type: "separator" },
    { label: "退出 SkyDuplex", click: actions.onQuit },
  ]);

  tray.setContextMenu(menu);
  tray.on("click", actions.onToggleBar);
  return tray;
}
