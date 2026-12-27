import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AecMicrophoneCapture, PcmAudioPlayer } from "../src/renderer/audio/aecMic";

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: MockWebSocket[] = [];

  readonly url: string;
  binaryType = "";
  readyState = MockWebSocket.CONNECTING;
  closedCodes: Array<{ code?: number; reason?: string }> = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev?: unknown) => void) | null = null;
  onclose: ((ev?: unknown) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  close(code?: number, reason?: string) {
    this.readyState = MockWebSocket.CLOSED;
    this.closedCodes.push({ code, reason });
  }

  triggerMessage(data: unknown) {
    this.onmessage?.({ data });
  }

  triggerError() {
    this.onerror?.({});
  }

  triggerClose() {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.({});
  }
}

class MockBufferSourceNode {
  buffer: { duration: number; sampleRate: number; data: Float32Array } | null = null;
  connectedTo: unknown = null;
  startedAt: number | null = null;
  stopped = false;
  throwOnStop = false;
  onended: (() => void) | null = null;

  connect(dest: unknown) {
    this.connectedTo = dest;
  }

  start(when = 0) {
    this.startedAt = when;
  }

  stop() {
    this.stopped = true;
    if (this.throwOnStop) {
      throw new Error("already stopped");
    }
  }
}

class MockAudioContext {
  static instances: MockAudioContext[] = [];
  static nextInitialState: "running" | "suspended" = "running";

  sampleRate: number;
  state: "running" | "suspended" | "closed";
  currentTime = 1.0;
  destination = { kind: "destination" };
  resumeCalls = 0;
  closeCalls = 0;
  lastProcessor: {
    onaudioprocess: ((ev: { inputBuffer: { getChannelData: (ch: number) => Float32Array } }) => void) | null;
    connect: ReturnType<typeof vi.fn>;
    disconnect: ReturnType<typeof vi.fn>;
  } | null = null;
  lastSource: {
    connect: ReturnType<typeof vi.fn>;
    disconnect: ReturnType<typeof vi.fn>;
  } | null = null;
  lastGainNode: {
    gain: { value: number };
    connect: ReturnType<typeof vi.fn>;
  } | null = null;
  createdSources: MockBufferSourceNode[] = [];

  constructor(options?: { sampleRate?: number }) {
    this.sampleRate = options?.sampleRate ?? 24000;
    this.state = MockAudioContext.nextInitialState;
    MockAudioContext.instances.push(this);
  }

  async resume() {
    this.resumeCalls += 1;
    this.state = "running";
  }

  async close() {
    this.closeCalls += 1;
    this.state = "closed";
  }

  createMediaStreamSource(_stream: unknown) {
    this.lastSource = {
      connect: vi.fn(),
      disconnect: vi.fn(),
    };
    return this.lastSource;
  }

  createScriptProcessor(_bufferSize: number, _inCh: number, _outCh: number) {
    this.lastProcessor = {
      onaudioprocess: null,
      connect: vi.fn(),
      disconnect: vi.fn(),
    };
    return this.lastProcessor;
  }

  createGain() {
    this.lastGainNode = {
      gain: { value: 1 },
      connect: vi.fn(),
    };
    return this.lastGainNode;
  }

  createBuffer(_channels: number, length: number, sampleRate: number) {
    const data = new Float32Array(length);
    return {
      duration: length / sampleRate,
      sampleRate,
      data,
      getChannelData: () => data,
    };
  }

  createBufferSource() {
    const node = new MockBufferSourceNode();
    this.createdSources.push(node);
    return node;
  }
}

function makeFakeStream() {
  const track = { stop: vi.fn() };
  return {
    track,
    stream: { getTracks: () => [track] } as unknown as MediaStream,
  };
}

describe("AecMicrophoneCapture", () => {
  const originalWebSocket = globalThis.WebSocket;
  const originalAudioContext = globalThis.AudioContext;
  const originalNavigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, "navigator");

  let getUserMediaMock: ReturnType<typeof vi.fn>;

  function setNavigator(userAgent: string) {
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      writable: true,
      value: {
        userAgent,
        mediaDevices: {
          getUserMedia: getUserMediaMock,
        },
      },
    });
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-06-01T10:00:00Z"));
    MockWebSocket.instances = [];
    MockAudioContext.instances = [];
    MockAudioContext.nextInitialState = "running";
    getUserMediaMock = vi.fn(async () => makeFakeStream().stream);
    vi.stubGlobal("WebSocket", MockWebSocket);
    vi.stubGlobal("AudioContext", MockAudioContext);
    setNavigator("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36");
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.stubGlobal("WebSocket", originalWebSocket);
    vi.stubGlobal("AudioContext", originalAudioContext);
    if (originalNavigatorDescriptor) {
      Object.defineProperty(globalThis, "navigator", originalNavigatorDescriptor);
    }
  });

  it("captures binary PCM16 over Windows WASAPI AEC WebSocket, computes RMS/VAD and supports resampling", async () => {
    const mic = new AecMicrophoneCapture();
    const onPcmChunk = vi.fn();
    const onFloat32Chunk = vi.fn();
    const onLevel = vi.fn();
    const onSpeechStart = vi.fn();
    const onBackendReady = vi.fn();

    const startPromise = mic.start(
      16000,
      { onPcmChunk, onFloat32Chunk, onLevel, onSpeechStart },
      { sidecarUrl: "http://127.0.0.1:8790/", onBackendReady }
    );

    expect(MockWebSocket.instances).toHaveLength(1);
    const ws = MockWebSocket.instances[0];
    expect(ws.url).toBe("ws://127.0.0.1:8790/v1/audio/mic?sample_rate=16000&chunk_ms=40");
    expect(ws.binaryType).toBe("arraybuffer");

    // 模拟服务端就绪（同采样率 16000Hz）
    ws.triggerMessage(JSON.stringify({ type: "mic.ready", sampleRate: 16000 }));
    await startPromise;

    expect(mic.isRunning).toBe(true);
    expect(mic.activeBackend).toBe("windows_system_aec");
    expect(onBackendReady).toHaveBeenCalledWith("windows_system_aec");
    expect(getUserMediaMock).not.toHaveBeenCalled();

    // 发送包含奇数字节的静音帧（7 字节 -> 3 个 Int16 采样），测试字节对齐与低电平不触发 VAD
    const oddBuf = new ArrayBuffer(7);
    new Int16Array(oddBuf, 0, 3).set([0, 10, -10]);
    vi.advanceTimersByTime(150);
    ws.triggerMessage(oddBuf);
    expect(onPcmChunk).toHaveBeenCalledTimes(1);
    expect((onPcmChunk.mock.calls[0][0] as Int16Array).length).toBe(3);
    expect(onFloat32Chunk).toHaveBeenCalledTimes(1);
    expect(onLevel).toHaveBeenCalledTimes(1);
    expect(onSpeechStart).not.toHaveBeenCalled();

    // 发送高能量语音帧触发 onSpeechStart；连续语音不重复触发
    const loud = new Int16Array(160).fill(16000);
    vi.advanceTimersByTime(150);
    ws.triggerMessage(loud.buffer.slice(0));
    expect(onSpeechStart).toHaveBeenCalledTimes(1);
    expect(onLevel.mock.calls.at(-1)?.[0]).toBe(1); // rms*4.5 截断至 1

    vi.advanceTimersByTime(100);
    ws.triggerMessage(loud.buffer.slice(0));
    expect(onSpeechStart).toHaveBeenCalledTimes(1);

    // 静音超过 500ms 后复位 speaking，再次开口重新触发 onSpeechStart
    const silent = new Int16Array(160).fill(0);
    vi.advanceTimersByTime(600);
    ws.triggerMessage(silent.buffer.slice(0));
    vi.advanceTimersByTime(150);
    ws.triggerMessage(loud.buffer.slice(0));
    expect(onSpeechStart).toHaveBeenCalledTimes(2);

    // 自定义阈值与重采样路径（服务端以 32000Hz 推送到 16000Hz 目标）
    mic.stop();
    expect(mic.isRunning).toBe(false);
    expect(mic.activeBackend).toBeNull();

    mic.setSpeechThreshold(0.8);
    const p2 = mic.start(
      16000,
      { onPcmChunk, onFloat32Chunk, onSpeechStart },
      { sidecarUrl: "http://127.0.0.1:8790" }
    );
    const ws2 = MockWebSocket.instances[1];
    ws2.triggerMessage(JSON.stringify({ type: "mic.ready", sampleRate: 32000 }));
    await p2;

    const hiRate = new Int16Array(100).fill(10000); // ~0.305 < 0.8
    ws2.triggerMessage(hiRate.buffer.slice(0));
    expect((onPcmChunk.mock.calls.at(-1)?.[0] as Int16Array).length).toBe(50);
    expect(onSpeechStart).toHaveBeenCalledTimes(2); // 阈值提高后不触发
    mic.stop();
  });

  it("falls back to browser AEC on mic.unavailable, handshake timeout, mid-session drop & watchdog stall", async () => {
    const onPcmChunk = vi.fn();
    const onBackendReady = vi.fn();

    // 1) mic.unavailable 回退
    const mic1 = new AecMicrophoneCapture();
    const p1 = mic1.start(16000, { onPcmChunk }, { sidecarUrl: "http://127.0.0.1:8790", onBackendReady });
    MockWebSocket.instances[0].triggerMessage(JSON.stringify({ type: "mic.unavailable" }));
    await p1;
    expect(mic1.activeBackend).toBe("browser_aec");
    expect(onBackendReady).toHaveBeenLastCalledWith("browser_aec");
    mic1.stop();

    // 2) 建连 3000ms 超时回退
    const mic2 = new AecMicrophoneCapture();
    const p2 = mic2.start(16000, { onPcmChunk }, { sidecarUrl: "http://127.0.0.1:8790" });
    await vi.advanceTimersByTimeAsync(3100);
    await p2;
    expect(mic2.activeBackend).toBe("browser_aec");
    mic2.stop();

    // 3) 会话中途断线自动回退
    const mic3 = new AecMicrophoneCapture();
    const p3 = mic3.start(16000, { onPcmChunk }, { sidecarUrl: "http://127.0.0.1:8790" });
    const ws3 = MockWebSocket.instances[2];
    ws3.triggerMessage(JSON.stringify({ type: "mic.ready", sampleRate: 16000 }));
    await p3;
    expect(mic3.activeBackend).toBe("windows_system_aec");
    ws3.triggerClose();
    await Promise.resolve();
    await Promise.resolve();
    expect(mic3.activeBackend).toBe("browser_aec");
    mic3.stop();

    // 4) 会话中途音频帧停滞 >2500ms（Watchdog 触发回退）
    const mic4 = new AecMicrophoneCapture();
    const p4 = mic4.start(16000, { onPcmChunk }, { sidecarUrl: "http://127.0.0.1:8790" });
    const ws4 = MockWebSocket.instances[3];
    ws4.triggerMessage(JSON.stringify({ type: "mic.ready", sampleRate: 16000 }));
    await p4;
    expect(mic4.activeBackend).toBe("windows_system_aec");
    await vi.advanceTimersByTimeAsync(3300);
    expect(mic4.activeBackend).toBe("browser_aec");
    mic4.stop();
  });

  it("runs browser getUserMedia + AudioContext path, handles suspended resume, errors, reentrancy & idempotent stop", async () => {
    setNavigator("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)");
    MockAudioContext.nextInitialState = "suspended";
    const fakeMedia = makeFakeStream();
    getUserMediaMock.mockResolvedValueOnce(fakeMedia.stream);

    const mic = new AecMicrophoneCapture();
    const onPcmChunk = vi.fn();
    const onFloat32Chunk = vi.fn();
    const onSpeechStart = vi.fn();
    const onLevel = vi.fn();

    await mic.start(
      16000,
      { onPcmChunk, onFloat32Chunk, onSpeechStart, onLevel },
      { sidecarUrl: "http://127.0.0.1:8790" }
    );
    // 非 Windows 不尝试系统 AEC WebSocket
    expect(MockWebSocket.instances).toHaveLength(0);
    expect(mic.activeBackend).toBe("browser_aec");

    const ctx = MockAudioContext.instances[0];
    expect(ctx.resumeCalls).toBe(1);
    expect(ctx.lastGainNode?.gain.value).toBe(0); // 零增益防啸叫

    // 运行中再次调用 start() 应直接防重入忽略
    await mic.start(16000, { onPcmChunk });
    expect(getUserMediaMock).toHaveBeenCalledTimes(1);

    // 触发 onaudioprocess（模拟 48kHz -> 16kHz 下采样）
    ctx.sampleRate = 48000;
    const samples = new Float32Array(480).fill(0.5);
    vi.advanceTimersByTime(150);
    ctx.lastProcessor?.onaudioprocess?.({
      inputBuffer: { getChannelData: () => samples },
    });
    expect(onSpeechStart).toHaveBeenCalledTimes(1);
    expect(onLevel).toHaveBeenCalledTimes(1);
    expect((onFloat32Chunk.mock.calls[0][0] as Float32Array).length).toBe(160);
    expect((onPcmChunk.mock.calls[0][0] as Int16Array).length).toBe(160);

    // 幂等 stop() 释放轨道、节点与 AudioContext
    mic.stop();
    mic.stop();
    expect(fakeMedia.track.stop).toHaveBeenCalledTimes(1);
    expect(ctx.closeCalls).toBe(1);
    expect(mic.isRunning).toBe(false);

    // getUserMedia 权限被拒触发 onError
    const onError = vi.fn();
    getUserMediaMock.mockRejectedValueOnce(new Error("Permission denied"));
    await mic.start(16000, { onPcmChunk, onError });
    expect(onError).toHaveBeenCalledWith("Permission denied");
    expect(mic.isRunning).toBe(false);

    // 竞态场景：等待 getUserMedia 返回前调用 stop()，应立即释放迟到的 stream tracks
    let resolveLate!: (s: MediaStream) => void;
    const lateMedia = makeFakeStream();
    getUserMediaMock.mockImplementationOnce(
      () =>
        new Promise<MediaStream>((resolve) => {
          resolveLate = resolve;
        })
    );
    const racePromise = mic.start(16000, { onPcmChunk });
    mic.stop();
    resolveLate(lateMedia.stream);
    await racePromise;
    expect(lateMedia.track.stop).toHaveBeenCalledTimes(1);
    expect(mic.isRunning).toBe(false);
  });
});

describe("PcmAudioPlayer", () => {
  const originalAudioContext = globalThis.AudioContext;

  beforeEach(() => {
    MockAudioContext.instances = [];
    MockAudioContext.nextInitialState = "running";
    vi.stubGlobal("AudioContext", MockAudioContext);
  });

  afterEach(() => {
    vi.stubGlobal("AudioContext", originalAudioContext);
  });

  it("schedules Float32 and PCM16 buffers with low-latency chaining and ignores empty input", () => {
    MockAudioContext.nextInitialState = "suspended";
    const player = new PcmAudioPlayer();

    // 空数组边界：不创建 AudioContext
    player.enqueueFloat32(new Float32Array(0), 24000);
    player.enqueuePcm16(new Int16Array(0), 24000);
    expect(MockAudioContext.instances).toHaveLength(0);
    expect(player.isPlaying).toBe(false);

    // 入队 0.5 秒 Float32（12,000 点 @ 24kHz）
    player.enqueueFloat32(new Float32Array(12000).fill(0.25), 24000);
    expect(MockAudioContext.instances).toHaveLength(1);
    const ctx = MockAudioContext.instances[0];
    expect(ctx.resumeCalls).toBe(1);
    expect(player.isPlaying).toBe(true);
    expect(ctx.createdSources[0].startedAt).toBeCloseTo(1.04, 5); // currentTime(1.0) + 0.04

    // 紧接着入队 0.25 秒 PCM16（6,000 点 @ 24kHz），应无缝拼接在 1.54s
    player.enqueuePcm16(new Int16Array(6000).fill(16384), 24000);
    expect(ctx.createdSources).toHaveLength(2);
    expect(ctx.createdSources[1].startedAt).toBeCloseTo(1.54, 5);
    expect(ctx.createdSources[1].buffer?.data[0]).toBeCloseTo(0.5, 4);

    // 异常低采样率回退到 24000Hz
    player.enqueueFloat32(new Float32Array(240), 1000);
    expect(ctx.createdSources[2].buffer?.sampleRate).toBe(24000);

    // 全部节点播完后 isPlaying 变为 false
    for (const node of [...ctx.createdSources]) {
      node.onended?.();
    }
    expect(player.isPlaying).toBe(false);
  });

  it("flushes active nodes immediately on barge-in, resets clock, tolerates stop errors & recreates after close", () => {
    const player = new PcmAudioPlayer();
    player.enqueueFloat32(new Float32Array(24000), 24000);
    player.enqueueFloat32(new Float32Array(24000), 24000);
    const ctx = MockAudioContext.instances[0];
    ctx.createdSources[0].throwOnStop = true;

    // flush 立即停止全部节点并重置时钟
    player.flush();
    expect(ctx.createdSources[0].stopped).toBe(true);
    expect(ctx.createdSources[1].stopped).toBe(true);
    expect(player.isPlaying).toBe(false);

    // flush 后再次入队，应重新按 currentTime + 0.04 排程而非沿用旧时间线
    ctx.currentTime = 5.0;
    player.enqueueFloat32(new Float32Array(2400), 24000);
    expect(ctx.createdSources[2].startedAt).toBeCloseTo(5.04, 5);

    // close 后再次入队自动创建新 AudioContext
    player.close();
    expect(ctx.closeCalls).toBe(1);
    expect(player.isPlaying).toBe(false);

    player.enqueuePcm16(new Int16Array([100, -100]), 24000);
    expect(MockAudioContext.instances).toHaveLength(2);
    expect(player.isPlaying).toBe(true);
  });
});
