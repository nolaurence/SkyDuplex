export type SettingsTab = "realtime" | "antigravity" | "local_models" | "diagnostics" | "permissions" | "general";

export interface O55TestState {
  tone: "info" | "success" | "error";
  text: string;
}

export const NAV_META: Record<SettingsTab, { label: string; subtitle: string }> = {
  realtime: {
    label: "实时语音前台",
    subtitle: "配置 MiniCPM-o 5.5 或其他全双工实时语音服务",
  },
  antigravity: {
    label: "执行大脑 (VLM)",
    subtitle: "配置后台视觉推理模型、按需截屏与 Antigravity ACP 账号",
  },
  local_models: {
    label: "本地模型 (GGUF)",
    subtitle: "管理零 PyTorch 本地推理引擎与量化模型下载（含 MiniCPM-o 5.5）",
  },
  diagnostics: {
    label: "诊断与扩展",
    subtitle: "分段延迟遥测、AgentBus 事件总线、SQLite 记忆与 MCP / Coding Agent",
  },
  permissions: {
    label: "系统权限",
    subtitle: "实时校验系统屏幕、辅助功能、麦克风与管理员提权状态",
  },
  general: {
    label: "常规与快捷键",
    subtitle: "Sidecar 状态、坐标适配、安全确认与全局热键",
  },
};

export const RUNTIME_MIRROR_PRESETS: Array<{ value: string; label: string }> = [
  { value: "auto", label: "自动国内加速镜像（推荐 · 失败自动回退）" },
  { value: "https://cdn.gh-proxy.com/", label: "cdn.gh-proxy.com（国内高速）" },
  { value: "https://cdn.gh-proxy.org/", label: "cdn.gh-proxy.org" },
  { value: "https://hk.gh-proxy.org/", label: "hk.gh-proxy.org（香港节点）" },
  { value: "https://edgeone.gh-proxy.org/", label: "edgeone.gh-proxy.org" },
  { value: "direct", label: "GitHub 官方直连" },
  { value: "custom", label: "自定义镜像前缀..." },
];

export const KNOWN_MIRROR_IDS = new Set(
  RUNTIME_MIRROR_PRESETS.filter((p) => p.value !== "custom").map((p) => p.value)
);

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(idx >= 2 ? 2 : 0)} ${units[idx]}`;
}
