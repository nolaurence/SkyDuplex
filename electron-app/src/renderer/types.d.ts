import type { ElectronBridgeAPI } from "../shared/protocol";

declare global {
  interface Window {
    skydiveBridge: ElectronBridgeAPI;
  }
}

export {};
