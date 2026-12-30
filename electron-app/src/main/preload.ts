import { contextBridge, ipcRenderer } from "electron";
import type { ElectronBridgeAPI } from "../shared/protocol";

function subscribe<T>(channel: string, cb: (data: T) => void): () => void {
  const listener = (_ev: Electron.IpcRendererEvent, data: T) => cb(data);
  ipcRenderer.on(channel, listener);
  return () => ipcRenderer.removeListener(channel, listener);
}

const api: ElectronBridgeAPI = {
  getTheme: () => ipcRenderer.invoke("theme:get"),
  onThemeChange: (cb) => subscribe("theme:changed", cb),
  getSettings: () => ipcRenderer.invoke("settings:get"),
  saveSettings: (partial) => ipcRenderer.invoke("settings:save", partial),
  onSettingsChanged: (cb) => subscribe("settings:changed", cb),
  getSidecarStatus: () => ipcRenderer.invoke("sidecar:status"),
  restartSidecar: () => ipcRenderer.invoke("sidecar:restart"),
  onSidecarStatus: (cb) => subscribe("sidecar:status", cb),
  getMacOSPermissions: () => ipcRenderer.invoke("permissions:get-macos"),
  requestMacOSPermission: (kind) => ipcRenderer.invoke("permissions:request-macos", kind),
  getWindowsElevationStatus: () => ipcRenderer.invoke("permissions:get-windows-elevation"),
  relaunchAsAdmin: () => ipcRenderer.invoke("app:relaunch-as-admin"),
  relaunchApp: () => ipcRenderer.invoke("app:relaunch"),
  openSettingsWindow: () => ipcRenderer.invoke("window:open-settings"),
  blurFloatingBar: () => ipcRenderer.send("window:blur-bar"),
  resizeFloatingBar: (height) => ipcRenderer.send("window:resize-bar", height),
  openExternalUrl: (url) => ipcRenderer.invoke("shell:open-external", url),
  pickDirectory: (defaultPath) => ipcRenderer.invoke("dialog:pick-directory", defaultPath),
  pickGgufFiles: (defaultPath) => ipcRenderer.invoke("dialog:pick-gguf", defaultPath),
  openLocalPath: (dirPath) => ipcRenderer.invoke("shell:open-path", dirPath),
  broadcastCursorTarget: (target) => ipcRenderer.send("overlay:cursor", target),
  onCursorTarget: (cb) => subscribe("overlay:cursor", cb),
  openConfirmDialog: (req) => ipcRenderer.invoke("confirm:open", req),
  onConfirmPayload: (cb) => subscribe("confirm:payload", cb),
  submitConfirmDecision: (confirmId, approved, decision) =>
    ipcRenderer.invoke("confirm:decide", { confirmId, approved, decision }),
  onConfirmDecision: (cb) => subscribe("confirm:decided", cb),
  onHotkeyWake: (cb) => subscribe("hotkey:wake", cb),
  onHotkeyAbort: (cb) => subscribe("hotkey:abort", cb),
};

contextBridge.exposeInMainWorld("skydiveBridge", api);
