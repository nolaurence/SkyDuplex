import { Menu, Tray, nativeImage } from "electron";

export interface TrayActions {
  onToggleBar: () => void;
  onOpenSettings: () => void;
  onEmergencyAbort: () => void;
  onRestartSidecar: () => void;
  onQuit: () => void;
}

function createTrayIcon(): Electron.NativeImage {
  // Crisp 16x16 Fluent Blue badge SVG rendered into NativeImage (zero external binary dependency)
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">
    <defs>
      <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0%" stop-color="#0078D4"/>
        <stop offset="100%" stop-color="#38BDF8"/>
      </linearGradient>
    </defs>
    <rect x="2" y="2" width="28" height="28" rx="8" fill="url(#g)"/>
    <path d="M10 17.5 L15 10 L22 21 L16.2 18.5 Z" fill="#FFFFFF"/>
  </svg>`;
  const dataUrl = `data:image/svg+xml;base64,${Buffer.from(svg, "utf-8").toString("base64")}`;
  return nativeImage.createFromDataURL(dataUrl).resize({ width: 16, height: 16 });
}

export function setupTray(actions: TrayActions): Tray {
  const tray = new Tray(createTrayIcon());
  tray.setToolTip("MiniSkydive — 全双工桌面语音助手");

  const menu = Menu.buildFromTemplate([
    { label: "显示 / 隐藏悬浮控制条", click: actions.onToggleBar },
    { label: "打开设置中心 (Antigravity / 模型)", click: actions.onOpenSettings },
    { type: "separator" },
    { label: "立即急停当前任务 (Ctrl+Shift+Esc)", click: actions.onEmergencyAbort },
    { label: "重启 Python 引擎 (Sidecar)", click: actions.onRestartSidecar },
    { type: "separator" },
    { label: "退出 MiniSkydive", click: actions.onQuit },
  ]);

  tray.setContextMenu(menu);
  tray.on("click", actions.onToggleBar);
  return tray;
}
