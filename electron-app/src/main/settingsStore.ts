import fs from "node:fs";
import path from "node:path";
import { DEFAULT_APP_SETTINGS, type AppSettings } from "../shared/protocol";

export function settingsFilePathFor(userDataDir: string): string {
  return path.join(userDataDir, "settings.json");
}

export function loadSettingsFromDir(userDataDir: string): AppSettings {
  try {
    const fp = settingsFilePathFor(userDataDir);
    if (!fs.existsSync(fp)) {
      // 从旧版 MiniSkydive 配置目录自动迁移已保存的 API Key 与配置（保留兼容性）
      const legacyFp = path.join(path.dirname(userDataDir), "MiniSkydive", "settings.json");
      if (fs.existsSync(legacyFp)) {
        fs.mkdirSync(path.dirname(fp), { recursive: true });
        fs.copyFileSync(legacyFp, fp);
      }
    }
    if (fs.existsSync(fp)) {
      const parsed = JSON.parse(fs.readFileSync(fp, "utf-8")) as Partial<AppSettings>;
      const merged: AppSettings = { ...DEFAULT_APP_SETTINGS, ...parsed };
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

export function persistSettingsToDir(userDataDir: string, settings: AppSettings): void {
  const fp = settingsFilePathFor(userDataDir);
  fs.mkdirSync(path.dirname(fp), { recursive: true });
  fs.writeFileSync(fp, JSON.stringify(settings, null, 2), "utf-8");
}
