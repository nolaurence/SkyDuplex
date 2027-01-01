import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SidecarClient } from "../src/renderer/sidecar/client";

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: MockWebSocket[] = [];
  static throwOnConstruct = false;

  readonly url: string;
  readyState = MockWebSocket.CONNECTING;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    if (MockWebSocket.throwOnConstruct) {
      throw new Error("ws_init_error");
    }
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  send(payload: string) {
    this.sent.push(payload);
  }

  close() {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.();
  }

  triggerOpen() {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.();
  }

  triggerMessage(raw: string) {
    this.onmessage?.({ data: raw });
  }

  triggerClose() {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.();
  }
}

describe("SidecarClient", () => {
  const originalWebSocket = globalThis.WebSocket;
  const originalWindow = globalThis.window;
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    MockWebSocket.instances = [];
    MockWebSocket.throwOnConstruct = false;
    vi.stubGlobal("WebSocket", MockWebSocket);
    vi.stubGlobal("window", {
      setTimeout: (...args: Parameters<typeof setTimeout>) => globalThis.setTimeout(...args),
      clearTimeout: (...args: Parameters<typeof clearTimeout>) => globalThis.clearTimeout(...args),
    });
  });

  afterEach(() => {
    vi.stubGlobal("WebSocket", originalWebSocket);
    vi.stubGlobal("window", originalWindow);
    vi.stubGlobal("fetch", originalFetch);
    vi.useRealTimers();
  });

  it("normalizes HTTP/WS URLs and reconnects only when baseUrl changes", () => {
    const client = new SidecarClient("http://127.0.0.1:8790///");
    expect(client.httpUrl).toBe("http://127.0.0.1:8790");
    expect(client.wsUrl).toBe("ws://127.0.0.1:8790/v1/sidecar");

    client.connect();
    expect(MockWebSocket.instances).toHaveLength(1);

    client.setBaseUrl("http://127.0.0.1:8790/");
    expect(MockWebSocket.instances).toHaveLength(1);

    client.setBaseUrl("https://sidecar.local:9000/");
    expect(client.wsUrl).toBe("wss://sidecar.local:9000/v1/sidecar");
    expect(MockWebSocket.instances).toHaveLength(2);
  });

  it("dispatches valid WS JSON messages, ignores malformed frames, and honors unsubscribe", () => {
    const client = new SidecarClient();
    const received: unknown[] = [];
    const connStates: boolean[] = [];

    const unsubMsg = client.onMessage((m) => received.push(m));
    const unsubConn = client.onConnectionChange((ok) => connStates.push(ok));

    client.connect();
    const ws = MockWebSocket.instances[0];
    ws.triggerOpen();
    expect(client.isConnected).toBe(true);
    expect(connStates).toEqual([true]);

    ws.triggerMessage(JSON.stringify({ type: "pong", timestamp: 123 }));
    ws.triggerMessage("{malformed json");
    expect(received).toEqual([{ type: "pong", timestamp: 123 }]);

    unsubMsg();
    unsubConn();
    ws.triggerMessage(JSON.stringify({ type: "pong", timestamp: 456 }));
    expect(received).toHaveLength(1);
  });

  it("sends structured client messages only when WebSocket is OPEN", () => {
    const client = new SidecarClient();
    expect(client.send({ type: "ping" })).toBe(false);

    client.connect();
    const ws = MockWebSocket.instances[0];
    expect(client.sendAbort("not_open")).toBe(false);

    ws.triggerOpen();
    const taskId = client.sendUserIntent("打开浏览器", "auto", "task_fixed");
    expect(taskId).toBe("task_fixed");
    expect(client.sendSteer("task_fixed", "点击第二个标签")).toBe(true);
    expect(client.sendAbort("user_stop", "task_fixed")).toBe(true);
    expect(client.sendConfirmResponse("cfm_1", false)).toBe(true);

    const parsed = ws.sent.map((s) => JSON.parse(s) as Record<string, unknown>);
    expect(parsed.map((p) => p.type)).toEqual([
      "user_intent",
      "steer",
      "abort",
      "confirm_response",
    ]);
    expect(parsed[0]).toMatchObject({ id: "task_fixed", text: "打开浏览器", mode: "auto" });
    expect(parsed[3]).toEqual({ type: "confirm_response", confirmId: "cfm_1", approved: false });
  });

  it("auto-reconnects after unexpected close or constructor failure, and stops on disconnect", () => {
    vi.useFakeTimers();
    const client = new SidecarClient();
    client.connect();
    expect(MockWebSocket.instances).toHaveLength(1);

    MockWebSocket.instances[0].triggerOpen();
    MockWebSocket.instances[0].triggerClose();
    expect(client.isConnected).toBe(false);

    vi.advanceTimersByTime(1799);
    expect(MockWebSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(MockWebSocket.instances).toHaveLength(2);

    // Explicit disconnect cancels reconnect loop
    client.disconnect();
    vi.advanceTimersByTime(5000);
    expect(MockWebSocket.instances).toHaveLength(2);

    // Constructor exception retries after 2000ms
    MockWebSocket.throwOnConstruct = true;
    client.connect();
    expect(MockWebSocket.instances).toHaveLength(2);
    MockWebSocket.throwOnConstruct = false;
    vi.advanceTimersByTime(2000);
    expect(MockWebSocket.instances).toHaveLength(3);
  });

  it("performs REST API calls with expected URLs, payloads, and HTTP error checks", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const client = new SidecarClient("http://127.0.0.1:8790");

    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ loggedIn: true, cliInstalled: true }),
    });
    const st = await client.getAntigravityStatus(true);
    expect(st.loggedIn).toBe(true);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "http://127.0.0.1:8790/v1/auth/antigravity/status?refresh=1"
    );

    fetchMock.mockResolvedValueOnce({ ok: false, status: 503, json: async () => ({}) });
    await expect(client.getLocalModels()).rejects.toThrow("HTTP 503");

    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ ok: true }),
    });
    await client.downloadLocalModel("minicpm/4.5", "modelscope", " org/repo ");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "http://127.0.0.1:8790/v1/models/local/minicpm%2F4.5/download",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ source: "modelscope", custom_repo: "org/repo" }),
      })
    );

    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ ok: true }),
    });
    await client.downloadLocalRuntime("vulkan", "llama_cpp", " https://cdn.gh-proxy.com/ ");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "http://127.0.0.1:8790/v1/models/runtime/download",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          backend: "vulkan",
          target: "llama_cpp",
          github_mirror: "https://cdn.gh-proxy.com/",
        }),
      })
    );

    fetchMock.mockResolvedValueOnce({ ok: false, status: 500 });
    await expect(client.getDevicePermissions()).rejects.toThrow("HTTP 500");

    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ ok: true, mcpServers: [] }),
    });
    await client.upsertMcpServer({
      name: "docs",
      transport: "http",
      url: "http://127.0.0.1:3000/mcp",
      enabled: true,
    });
    expect(fetchMock).toHaveBeenLastCalledWith(
      "http://127.0.0.1:8790/v1/tools/mcp",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          name: "docs",
          transport: "http",
          url: "http://127.0.0.1:3000/mcp",
          enabled: true,
        }),
      })
    );

    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ ok: true, server: "docs", tools: [{ name: "search_docs" }] }),
    });
    const toolsRes = await client.listMcpTools("docs");
    expect(toolsRes.ok).toBe(true);
    expect(toolsRes.tools?.[0]?.name).toBe("search_docs");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "http://127.0.0.1:8790/v1/tools/mcp/docs/tools",
      expect.objectContaining({ method: "POST" })
    );
  });
});
