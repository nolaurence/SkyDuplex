import type {
  AntigravityAuthStatus,
  ApprovalDecision,
  ClientToSidecarMessage,
  DiagnosticsBusSnapshot,
  DiagnosticsMetricsSnapshot,
  DiagnosticsReplayResponse,
  DiagnosticsRunEntry,
  LocalModelsResponse,
  SidecarDevicePermissions,
  SidecarToClientMessage,
  TelemetryReportMessage,
  ToolBridgeSnapshot,
} from "../../shared/protocol";

export type SidecarEventHandler = (msg: SidecarToClientMessage) => void;

export class SidecarClient {
  private baseUrl: string;
  private ws: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private closed = false;
  private connected = false;
  private listeners = new Set<SidecarEventHandler>();
  private connListeners = new Set<(connected: boolean) => void>();

  constructor(baseUrl = "http://127.0.0.1:8790") {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
  }

  setBaseUrl(url: string): void {
    const clean = url.replace(/\/+$/, "");
    if (clean !== this.baseUrl) {
      this.baseUrl = clean;
      this.reconnect();
    }
  }

  get httpUrl(): string {
    return this.baseUrl;
  }

  get wsUrl(): string {
    return this.baseUrl.replace(/^http/i, "ws") + "/v1/sidecar";
  }

  get isConnected(): boolean {
    return this.connected;
  }

  onMessage(cb: SidecarEventHandler): () => void {
    this.listeners.add(cb);
    return () => this.listeners.delete(cb);
  }

  onConnectionChange(cb: (connected: boolean) => void): () => void {
    this.connListeners.add(cb);
    return () => this.connListeners.delete(cb);
  }

  connect(): void {
    this.closed = false;
    this.openSocket();
  }

  reconnect(): void {
    this.disconnect();
    this.closed = false;
    this.openSocket();
  }

  disconnect(): void {
    this.closed = true;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.ws) {
      try {
        this.ws.close();
      } catch {
        // ignore
      }
      this.ws = null;
    }
    this.setConnected(false);
  }

  private setConnected(val: boolean): void {
    if (this.connected === val) return;
    this.connected = val;
    for (const cb of this.connListeners) cb(val);
  }

  private openSocket(): void {
    if (this.closed) return;
    try {
      const ws = new WebSocket(this.wsUrl);
      this.ws = ws;
      ws.onopen = () => {
        this.setConnected(true);
      };
      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data)) as SidecarToClientMessage;
          for (const cb of this.listeners) cb(parsed);
        } catch {
          // ignore malformed event
        }
      };
      ws.onclose = () => {
        this.setConnected(false);
        this.ws = null;
        if (!this.closed) {
          this.reconnectTimer = window.setTimeout(() => this.openSocket(), 1800);
        }
      };
      ws.onerror = () => {
        // handled by onclose
      };
    } catch {
      if (!this.closed) {
        this.reconnectTimer = window.setTimeout(() => this.openSocket(), 2000);
      }
    }
  }

  send(msg: ClientToSidecarMessage): boolean {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    this.ws.send(JSON.stringify(msg));
    return true;
  }

  sendUserIntent(
    text: string,
    mode: "fast" | "auto" = "auto",
    id?: string,
    extra?: {
      kind?: "cua" | "coding" | "mcp";
      agent?: string;
      server?: string;
      tool?: string;
      arguments?: Record<string, unknown>;
      callId?: string;
      traceId?: string;
    }
  ): string {
    const taskId = id || `task_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
    this.send({
      type: extra?.kind && extra.kind !== "cua" ? "delegate_task" : "user_intent",
      id: taskId,
      text,
      mode,
      kind: extra?.kind,
      agent: extra?.agent,
      server: extra?.server,
      tool: extra?.tool,
      arguments: extra?.arguments,
      callId: extra?.callId,
      traceId: extra?.traceId,
      timestamp: Date.now(),
    });
    return taskId;
  }

  sendSteer(taskId: string, feedback: string): boolean {
    return this.send({
      type: "steer",
      taskId,
      feedback,
      timestamp: Date.now(),
    });
  }

  sendAbort(reason = "user_abort", taskId?: string): boolean {
    return this.send({
      type: "abort",
      taskId,
      reason,
    });
  }

  sendConfirmResponse(confirmId: string, approved: boolean, decision?: ApprovalDecision): boolean {
    return this.send({
      type: "confirm_response",
      confirmId,
      approved,
      decision,
    });
  }

  sendTelemetryReport(report: TelemetryReportMessage): boolean {
    return this.send(report);
  }

  sendPrewarm(): boolean {
    return this.send({ type: "prewarm" });
  }

  // -------------------- REST APIs --------------------

  async getAntigravityStatus(refresh = false): Promise<AntigravityAuthStatus> {
    const resp = await fetch(`${this.baseUrl}/v1/auth/antigravity/status?refresh=${refresh ? "1" : "0"}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as AntigravityAuthStatus;
  }

  async startAntigravityLogin(methodId = "oauth-personal"): Promise<{
    ok: boolean;
    loginInProgress?: boolean;
    loginUrl?: string | null;
    error?: string;
    status: AntigravityAuthStatus;
  }> {
    const resp = await fetch(`${this.baseUrl}/v1/auth/antigravity/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ method_id: methodId }),
    });
    return await resp.json();
  }

  async logoutAntigravity(): Promise<{ ok: boolean; status: AntigravityAuthStatus }> {
    const resp = await fetch(`${this.baseUrl}/v1/auth/antigravity/logout`, { method: "POST" });
    return await resp.json();
  }

  async getLocalModels(): Promise<LocalModelsResponse> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as LocalModelsResponse;
  }

  async setLocalModelsRoot(modelsRoot: string): Promise<{ ok: boolean; error?: string } & Partial<LocalModelsResponse>> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ models_root: modelsRoot }),
    });
    return await resp.json();
  }

  async setRuntimeMirror(githubMirror: string): Promise<{ ok: boolean; error?: string } & Partial<LocalModelsResponse>> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ github_mirror: githubMirror }),
    });
    return await resp.json();
  }

  async downloadLocalModel(
    modelId: string,
    source: "modelscope" | "huggingface",
    customRepo?: string
  ): Promise<{ ok?: boolean; error?: string }> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/${encodeURIComponent(modelId)}/download`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source,
        ...(customRepo && customRepo.trim() ? { custom_repo: customRepo.trim() } : {}),
      }),
    });
    return await resp.json();
  }

  async importLocalGguf(
    modelId: string,
    filePaths: string[]
  ): Promise<{ ok: boolean; imported?: string[]; localDir?: string; error?: string }> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/${encodeURIComponent(modelId)}/import`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_paths: filePaths }),
    });
    return await resp.json();
  }

  async cancelLocalModelDownload(modelId: string): Promise<unknown> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/${encodeURIComponent(modelId)}/cancel`, {
      method: "POST",
    });
    return await resp.json();
  }

  async deleteLocalModel(modelId: string): Promise<unknown> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/${encodeURIComponent(modelId)}`, {
      method: "DELETE",
    });
    return await resp.json();
  }

  async serveLocalModel(modelId: string): Promise<{
    ok: boolean;
    role?: "full_duplex_voice" | "local_vlm";
    engine?: string;
    serveUrl?: string;
    openaiBaseUrl?: string;
    bridgeWsPath?: string | null;
    error?: string;
  }> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/${encodeURIComponent(modelId)}/serve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    return await resp.json();
  }

  async stopLocalModelServer(): Promise<unknown> {
    const resp = await fetch(`${this.baseUrl}/v1/models/local/stop`, { method: "POST" });
    return await resp.json();
  }

  async downloadLocalRuntime(
    backend: "cuda" | "vulkan",
    target: "llama_omni" | "llama_cpp" = "llama_omni",
    githubMirror?: string
  ): Promise<{ ok: boolean; runtime?: unknown }> {
    const resp = await fetch(`${this.baseUrl}/v1/models/runtime/download`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        backend,
        target,
        ...(githubMirror && githubMirror.trim() ? { github_mirror: githubMirror.trim() } : {}),
      }),
    });
    return await resp.json();
  }

  async cancelLocalRuntimeDownload(): Promise<unknown> {
    const resp = await fetch(`${this.baseUrl}/v1/models/runtime/cancel`, { method: "POST" });
    return await resp.json();
  }

  async getDevicePermissions(): Promise<SidecarDevicePermissions> {
    const resp = await fetch(`${this.baseUrl}/v1/device`);
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return (await resp.json()) as SidecarDevicePermissions;
  }

  async getDiagnosticsMetrics(limit = 30): Promise<DiagnosticsMetricsSnapshot> {
    const resp = await fetch(`${this.baseUrl}/v1/diagnostics/metrics?limit=${limit}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as DiagnosticsMetricsSnapshot;
  }

  async getDiagnosticsBus(limit = 40): Promise<DiagnosticsBusSnapshot> {
    const resp = await fetch(`${this.baseUrl}/v1/diagnostics/bus?limit=${limit}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as DiagnosticsBusSnapshot;
  }

  async getDiagnosticsRuns(limit = 12): Promise<{ runsRoot: string; runs: DiagnosticsRunEntry[] }> {
    const resp = await fetch(`${this.baseUrl}/v1/diagnostics/runs?limit=${limit}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as { runsRoot: string; runs: DiagnosticsRunEntry[] };
  }

  async generateDiagnosticsReplay(runId?: string): Promise<DiagnosticsReplayResponse> {
    const resp = await fetch(`${this.baseUrl}/v1/diagnostics/replay`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(runId ? { runId } : {}),
    });
    return (await resp.json()) as DiagnosticsReplayResponse;
  }

  resolveSidecarHttpUrl(path: string): string {
    return `${this.baseUrl.replace(/\/+$/, "")}${path.startsWith("/") ? path : `/${path}`}`;
  }

  async searchForegroundMemory(query: string, limit = 8): Promise<{
    query: string;
    results: Array<{ source: string; title: string; text: string; score: number; createdAt: number }>;
    stats: { dbPath: string; turns: number; summaries: number; receipts: number; profileKeys: number };
  }> {
    const resp = await fetch(
      `${this.baseUrl}/v1/memory/search?q=${encodeURIComponent(query)}&limit=${limit}`
    );
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return await resp.json();
  }

  async getToolBridgeStatus(): Promise<ToolBridgeSnapshot> {
    const resp = await fetch(`${this.baseUrl}/v1/tools/bridge`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as ToolBridgeSnapshot;
  }

  async upsertMcpServer(payload: {
    name: string;
    transport?: "stdio" | "http";
    command?: string;
    args?: string[];
    url?: string;
    headers?: Record<string, string>;
    description?: string;
    enabled?: boolean;
  }): Promise<{ ok: boolean; error?: string } & Partial<ToolBridgeSnapshot>> {
    const resp = await fetch(`${this.baseUrl}/v1/tools/mcp`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    return await resp.json();
  }

  async listMcpTools(
    name: string
  ): Promise<{ ok: boolean; server?: string; tools?: Array<{ name: string; description?: string }>; error?: string }> {
    const resp = await fetch(`${this.baseUrl}/v1/tools/mcp/${encodeURIComponent(name)}/tools`, {
      method: "POST",
    });
    return await resp.json();
  }

  async deleteMcpServer(name: string): Promise<{ ok: boolean } & Partial<ToolBridgeSnapshot>> {
    const resp = await fetch(`${this.baseUrl}/v1/tools/mcp/${encodeURIComponent(name)}`, {
      method: "DELETE",
    });
    return await resp.json();
  }

  async getSafetyGrants(): Promise<{ grants: string[] }> {
    const resp = await fetch(`${this.baseUrl}/v1/safety/grants`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return await resp.json();
  }

  async resetSafetyGrants(): Promise<{ ok: boolean; grants: string[] }> {
    const resp = await fetch(`${this.baseUrl}/v1/safety/grants/reset`, { method: "POST" });
    return await resp.json();
  }
}
