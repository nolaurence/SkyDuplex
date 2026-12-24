import { globalShortcut } from "electron";

export interface HotkeyBindings {
  wakeHotkey: string;
  abortHotkey: string;
  onWakeToggle: () => void;
  onEmergencyAbort: () => void;
  onConfirmApprove: () => void;
  onConfirmReject: () => void;
}

export function registerGlobalHotkeys(bindings: HotkeyBindings): void {
  globalShortcut.unregisterAll();

  const tryRegister = (accelerator: string, handler: () => void) => {
    if (!accelerator) return;
    try {
      globalShortcut.register(accelerator, handler);
    } catch (err) {
      console.warn(`[Hotkey] 注册快捷键失败 ${accelerator}:`, err);
    }
  };

  tryRegister(bindings.wakeHotkey, bindings.onWakeToggle);
  tryRegister(bindings.abortHotkey, bindings.onEmergencyAbort);
  tryRegister("Alt+Y", bindings.onConfirmApprove);
  tryRegister("Alt+N", bindings.onConfirmReject);
}

export function unregisterGlobalHotkeys(): void {
  globalShortcut.unregisterAll();
}
