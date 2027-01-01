/**
 * SkyDuplex Electron <-> Python Sidecar 共享类型与协议定义
 */

export type EngineState =
  | "idle"
  | "listening"
  | "planning"
  | "acting"
  | "waiting_confirm"
  | "error";

export type RiskLevel = "low" | "medium" | "high" | "critical";

export type CursorAction = "move" | "click" | "type" | "scroll";

export type TaskEventKind =
  | "started"
  | "step_done"
  | "completed"
  | "aborted"
  | "failed";

// -------------------- Electron -> Python --------------------

export type ApprovalDecision = "allow_once" | "allow_session" | "deny";

export interface UserIntentMessage {
  type: "user_intent" | "delegate_task";
  id: string;
  text: string;
  mode?: "fast" | "auto";
  kind?: "cua" | "coding" | "mcp";
  agent?: string;
  server?: string;
  tool?: string;
  arguments?: Record<string, unknown>;
  workspace?: string;
  useWorktree?: boolean;
  traceId?: string;
  callId?: string;
  timestamp: number;
}

export interface SteerMessage {
  type: "steer";
  taskId: string;
  feedback: string;
  timestamp: number;
}

export interface AbortMessage {
  type: "abort";
  taskId?: string;
  reason: string;
}

export interface ConfirmResponseMessage {
  type: "confirm_response";
  confirmId: string;
  approved: boolean;
  decision?: ApprovalDecision;
}

export interface TelemetryReportMessage {
  type: "telemetry_report";
  traceId?: string;
  provider?: string;
  uplinkRms?: number;
  outboxMs?: number;
  ttfaMs?: number;
  firstToolCallMs?: number;
  contextUsageRatio?: number;
  quietSkipped?: number;
  rotations?: number;
  preconnectReady?: boolean;
}

export interface SessionConfigMessage {
  type: "session_config";
  provider?: "openai_compat" | "agy_acp";
  vlmEndpoint?: string;
  model?: string;
  antigravityModel?: string;
  apiKey?: string;
  dpiMode?: "per_monitor_v2" | "system" | "auto";
  safetyConfirmEnabled?: boolean;
  safetyConfirmTimeoutS?: number;
  dryRun?: boolean;
  frameStreamEnabled?: boolean;
  frameFps?: number;
  screenshotMode?: "always" | "auto" | "off";
  opsGroupEnabled?: boolean;
  plannerPrewarmEnabled?: boolean;
}

export type ClientToSidecarMessage =
  | UserIntentMessage
  | SteerMessage
  | AbortMessage
  | ConfirmResponseMessage
  | TelemetryReportMessage
  | SessionConfigMessage
  | { type: "prewarm" }
  | { type: "ping"; timestamp?: number };

// -------------------- Python -> Electron --------------------

export interface StatusMessage {
  type: "status";
  state: EngineState;
  summary: string;
  activeApp?: string | null;
  taskId?: string | null;
  timestamp: number;
}

export interface CursorTargetMessage {
  type: "cursor_target";
  x: number;
  y: number;
  nx: number;
  ny: number;
  action: CursorAction;
  label?: string;
  timestamp: number;
}

export interface ConfirmRequestMessage {
  type: "confirm_request";
  confirmId: string;
  taskId?: string | null;
  action: string;
  description: string;
  riskLevel: RiskLevel;
  category?: string;
  target?: string | null;
  timestamp: number;
}

export interface TaskEventMessage {
  type: "task_event";
  taskId: string;
  event: TaskEventKind;
  eventType?: TaskEventKind;
  message: string;
  reply?: string | null;
  timestamp: number;
}

export interface ScreenFrameMessage {
  type: "screen_frame";
  seq: number;
  width: number;
  height: number;
  mimeType: string;
  data: string; // base64 JPEG
  changeRatio: number;
  activeApp?: string | null;
  timestamp: number;
}

export interface ModelDownloadProgressMessage {
  type: "model_download_progress";
  modelId: string;
  status: "not_installed" | "downloading" | "installed" | "cancelled" | "error";
  target?: "llama_omni" | "llama_cpp";
  downloading?: boolean;
  installed?: boolean;
  hasFullDuplexOmni?: boolean;
  hasLlamaServer?: boolean;
  githubMirror?: string;
  activeMirror?: string;
  downloadedBytes: number;
  totalBytes: number;
  progress: number;
  speedBps: number;
  message: string;
}

export type SidecarToClientMessage =
  | StatusMessage
  | CursorTargetMessage
  | ConfirmRequestMessage
  | TaskEventMessage
  | ScreenFrameMessage
  | ModelDownloadProgressMessage
  | { type: "pong"; timestamp: number };

// -------------------- Antigravity & Local Models --------------------

export interface AntigravityAuthStatus {
  protocol: "agy-acp";
  cliInstalled: boolean;
  cliPath: string;
  agentName: string;
  agentVersion: string;
  appDataDir: string;
  isolatedLogin: boolean;
  loggedIn: boolean;
  statusMessage: string;
  authMethods: Array<{ id: string; name?: string; description?: string }>;
  models: Array<{ id: string; label: string }>;
  currentModelId: string;
  activeAuthMode: "agy_acp_oauth" | "unauthenticated";
  loginInProgress: boolean;
  loginUrl: string | null;
  lastError: string | null;
}

export interface LlamaRuntimeStatus {
  runtimeDir: string;
  installed: boolean;
  downloading?: boolean;
  target?: "llama_omni" | "llama_cpp";
  githubMirror?: string;
  activeMirror?: string;
  speedBps?: number;
  omniServerPath: string;
  llamaServerPath: string;
  hasFullDuplexOmni: boolean;
  hasLlamaServer: boolean;
  has7z?: boolean;
  repoUrl: string;
  omniReleasesUrl: string;
  status: "idle" | "downloading" | "installed" | "error" | "cancelled";
  backend: "cuda" | "vulkan";
  progress: number;
  downloadedBytes: number;
  totalBytes: number;
  message: string;
  tag: string;
}

export interface LocalModelEntry {
  id: string;
  name: string;
  vendor: string;
  params: string;
  quant?: string;
  description: string;
  modalities: string[];
  full_duplex: boolean;
  role?: "full_duplex_voice" | "local_vlm";
  custom_repo_required?: boolean;
  modelscope_repo: string;
  huggingface_repo: string;
  estimated_disk_gb: number;
  min_vram_gb: number;
  recommended_vram_gb: number;
  default_serve_port: number;
  protocol: "llama_omni_duplex" | "openai_realtime" | "minicpm_duplex" | "openai_compat";
  localDir: string;
  installed: boolean;
  downloadedBytes: number;
  totalBytes: number;
  progress: number;
  speedBps: number;
  status: "not_installed" | "downloading" | "installed" | "cancelled" | "error";
  message: string;
  vramFit: "recommended" | "compatible" | "insufficient" | "unknown";
  serving: boolean;
  serveUrl: string | null;
  openaiBaseUrl?: string | null;
  bridgeWsPath?: string | null;
  serveState?: {
    ok?: boolean;
    status?: "starting" | "loading" | "ready" | "error";
    device?: string;
    progress?: number;
    stage?: string;
    elapsedSec?: number;
    layersLoaded?: number | null;
    layersTotal?: number | null;
    logLine?: string;
    vramUsedGb?: number;
    ttsEnabled?: boolean;
    error?: string | null;
  } | null;
  serveLog?: string;
}

export interface LocalModelsResponse {
  modelsRoot: string;
  freeDiskGb: number;
  hardware: {
    gpus: Array<{ name: string; vramGb: number }>;
    gpuCount: number;
    totalVramGb: number;
  };
  runtime?: LlamaRuntimeStatus;
  servingModelId: string | null;
  models: LocalModelEntry[];
}

// -------------------- Realtime Foreground Config --------------------

export type RealtimeProviderId =
  | "minicpm_o_5_5"
  | "qwen_omni_realtime"
  | "glm_realtime"
  | "openai_realtime"
  | "gemini_live_1"
  | "local_omni"
  | "local_asr_fallback";

export interface AppSettings {
  sidecarUrl: string;
  // Backend CUA Brain
  backendProvider: "agy_acp" | "openai_compat";
  antigravityModel: string;
  vlmEndpoint: string;
  vlmModel: string;
  vlmApiKey: string;
  dpiMode: "per_monitor_v2" | "system" | "auto";
  virtualCursor: boolean;
  safetyConfirmEnabled: boolean;
  dryRun: boolean;
  screenshotMode: "always" | "auto" | "off";
  opsGroupEnabled: boolean;
  plannerPrewarmEnabled: boolean;
  // Foreground Realtime Voice
  realtimeProvider: RealtimeProviderId;
  realtimeEndpoint: string;
  realtimeModel: string;
  realtimeApiKey: string;
  realtimeVoice: string;
  sendScreenFramesToRealtime: boolean;
  frameFps: number;
  voicePreconnectEnabled: boolean;
  speculativeDelegationEnabled: boolean;
  sessionRotationEnabled: boolean;
  sessionRotationThreshold: number;
  // Local Model Downloads
  localModelSource: "modelscope" | "huggingface";
  localModelsDir: string;
  runtimeMirror: string;
  activeLocalModelId: string;
  localOmniEndpoint: string;
  // Hotkeys
  wakeHotkey: string;
  abortHotkey: string;
}

export interface SidecarHealth {
  running: boolean;
  managed: boolean;
  url: string;
  pid: number | null;
  state: string;
  lastError: string | null;
  restartCount: number;
}

export interface MacOSPermissionsSnapshot {
  platform: string;
  isMacOS: boolean;
  microphone: "granted" | "denied" | "not-determined" | "restricted" | "unknown";
  screen: "granted" | "denied" | "not-determined" | "restricted" | "unknown";
  accessibility: boolean;
}

export interface WindowsElevationStatus {
  platform: string;
  isWindows: boolean;
  isElevated: boolean;
}

export interface RelaunchAsAdminResult {
  ok: boolean;
  cancelled?: boolean;
  error?: string;
}

const UIPI_PATTERNS: RegExp[] = [
  /windows\s+uipi\s+blocked/i,
  /\buipi\b/i,
  /restart\s+as\s+admin/i,
  /sendinput\s+returned\s+0/i,
  /elevated\s+as\s+administrator/i,
  /以管理员身份重启/,
];

/** 判断来自 Python Sidecar 的状态或任务错误是否为 Windows UIPI 提权拦截 */
export function isUipiBlockedMessage(text?: string | null): boolean {
  if (!text || typeof text !== "string") return false;
  const trimmed = text.trim();
  if (!trimmed) return false;
  return UIPI_PATTERNS.some((re) => re.test(trimmed));
}

export interface SidecarDevicePermissions {
  configured_target?: string;
  resolved_target?: string;
  permissions?: {
    platform?: string;
    quartz_available?: boolean;
    screen_recording?: boolean;
    accessibility?: boolean;
    logical_width?: number | null;
    logical_height?: number | null;
  };
}

export interface DiagnosticsMetricsSnapshot {
  foreground: {
    provider: string;
    uplinkRms: number;
    outboxMs: number | null;
    ttfaMs: number | null;
    firstToolCallMs: number | null;
    contextUsageRatio: number;
    quietSkipped: number;
    rotations: number;
    preconnectReady: boolean;
    updatedAt: number;
  };
  summary: Record<string, { count: number; avg: number; p50: number | null; p95: number | null }>;
  recentTraces: Array<{
    traceId: string;
    taskId?: string | null;
    intent: string;
    route: string;
    status: string;
    startedAt: number;
    finishedAt?: number | null;
    metrics: Record<string, number>;
  }>;
  totalTracked: number;
}

export interface DiagnosticsBusSnapshot {
  topology: {
    topics: Array<{
      topic: string;
      totalCount: number;
      ratePerMin: number;
      publishers: Array<{ name: string; count: number; lastAt: number; lastSummary: string }>;
      subscribers: Array<{ name: string; minPriority: number; subscribedAt: number }>;
    }>;
    droppedMaxHop: number;
    auditSize: number;
  };
  messages: Array<{
    id: string;
    topic: string;
    source: string;
    taskId?: string | null;
    verdict: string;
    timestamp: number;
    payload: Record<string, unknown>;
  }>;
  activeTasks: Array<{ taskId: string; goal: string; kind: string; status: string; summary: string }>;
  recentTasks: Array<{ taskId: string; goal: string; kind: string; status: string; summary: string }>;
}

export interface ToolBridgeSnapshot {
  mcpServers: Array<{
    name: string;
    command: string;
    args: string[];
    url?: string;
    transport?: "stdio" | "http" | string;
    enabled: boolean;
    description: string;
    commandFound: boolean;
    pooled?: boolean;
  }>;
  codingAgents: Array<{
    id: string;
    name: string;
    binary: string;
    installed: boolean;
    path: string;
    description: string;
  }>;
  activeCodingRuns: string[];
}

export interface DiagnosticsRunEntry {
  runId: string;
  runDir: string;
  startedAt: string;
  endedAt: string;
  durationS: number;
  steps: number;
  actions: number;
  actionSuccessRate: number | null;
  refHitRate: number | null;
  staleRefs: number;
  opsGroupCount: number;
  screenshotOmittedSteps: number;
  failures: number;
  hasReport: boolean;
}

export interface DiagnosticsReplayResponse {
  ok: boolean;
  runId?: string;
  reportPath?: string;
  reportUrl?: string;
  error?: string;
}

export interface ElectronBridgeAPI {
  getTheme: () => Promise<"dark" | "light">;
  onThemeChange: (cb: (theme: "dark" | "light") => void) => () => void;
  getSettings: () => Promise<AppSettings>;
  saveSettings: (partial: Partial<AppSettings>) => Promise<AppSettings>;
  onSettingsChanged: (cb: (settings: AppSettings) => void) => () => void;
  getSidecarStatus: () => Promise<SidecarHealth>;
  restartSidecar: () => Promise<SidecarHealth>;
  onSidecarStatus: (cb: (status: SidecarHealth) => void) => () => void;
  getMacOSPermissions: () => Promise<MacOSPermissionsSnapshot>;
  requestMacOSPermission: (kind: "microphone" | "screen" | "accessibility") => Promise<MacOSPermissionsSnapshot>;
  getWindowsElevationStatus: () => Promise<WindowsElevationStatus>;
  relaunchAsAdmin: () => Promise<RelaunchAsAdminResult>;
  relaunchApp: () => Promise<void>;
  openSettingsWindow: () => Promise<void>;
  blurFloatingBar: () => void;
  resizeFloatingBar: (height: number) => void;
  openExternalUrl: (url: string) => Promise<void>;
  pickDirectory: (defaultPath?: string) => Promise<string | null>;
  pickGgufFiles: (defaultPath?: string) => Promise<string[]>;
  openLocalPath: (dirPath: string) => Promise<void>;
  broadcastCursorTarget: (target: CursorTargetMessage) => void;
  onCursorTarget: (cb: (target: CursorTargetMessage) => void) => () => void;
  openConfirmDialog: (req: ConfirmRequestMessage) => Promise<void>;
  onConfirmPayload: (cb: (req: ConfirmRequestMessage) => void) => () => void;
  submitConfirmDecision: (confirmId: string, approved: boolean, decision?: ApprovalDecision) => Promise<void>;
  onConfirmDecision: (
    cb: (decision: { confirmId: string; approved: boolean; decision?: ApprovalDecision }) => void
  ) => () => void;
  onHotkeyWake: (cb: () => void) => () => void;
  onHotkeyAbort: (cb: () => void) => () => void;
}

export const DEFAULT_APP_SETTINGS: AppSettings = {
  sidecarUrl: "http://127.0.0.1:8790",
  backendProvider: "agy_acp",
  antigravityModel: "gemini-4-neon",
  vlmEndpoint: "http://127.0.0.1:8000/v1",
  vlmModel: "Qwen/Qwen2.5-VL-72B-Instruct",
  vlmApiKey: "",
  dpiMode: "per_monitor_v2",
  virtualCursor: true,
  safetyConfirmEnabled: true,
  dryRun: false,
  screenshotMode: "always",
  opsGroupEnabled: true,
  plannerPrewarmEnabled: true,
  realtimeProvider: "minicpm_o_5_5",
  realtimeEndpoint: "https://api.modelbest.cn/v1",
  realtimeModel: "MiniCPM-o-5.5",
  realtimeApiKey: "",
  realtimeVoice: "Cherry",
  sendScreenFramesToRealtime: true,
  frameFps: 1.0,
  voicePreconnectEnabled: true,
  speculativeDelegationEnabled: true,
  sessionRotationEnabled: true,
  sessionRotationThreshold: 0.8,
  localModelSource: "modelscope",
  localModelsDir: "",
  runtimeMirror: "auto",
  activeLocalModelId: "minicpm-o-5.5",
  localOmniEndpoint: "ws://127.0.0.1:8790/v1/local-omni/ws",
  wakeHotkey: "CommandOrControl+Shift+Space",
  abortHotkey: "CommandOrControl+Shift+Escape",
};
