import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_APP_SETTINGS, type AppSettings } from "../src/shared/protocol";
import {
  PreconnectManager,
  SessionHandoffController,
} from "../src/renderer/realtime/sessionHandoff";
import { SpeculativeDelegationTracker } from "../src/renderer/realtime/speculativeDelegation";
import {
  parseLocalSpeechPreference,
  SpeechPreferenceController,
} from "../src/renderer/realtime/speechPreference";

class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeSocket[] = [];
  readyState = FakeSocket.CONNECTING;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;

  constructor(public url: string, public protocols?: string | string[]) {
    FakeSocket.instances.push(this);
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.readyState = FakeSocket.CLOSED;
    this.onclose?.();
  }
  open() {
    this.readyState = FakeSocket.OPEN;
    this.onopen?.();
  }
  emit(obj: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(obj) });
  }
}

function makeSettings(overrides: Partial<AppSettings> = {}): AppSettings {
  return {
    ...DEFAULT_APP_SETTINGS,
    realtimeApiKey: "mb_test_key_999",
    ...overrides,
  };
}

describe("SpeechPreferenceController", () => {
  it("parses Chinese/English voice silence preferences and respects TTL expiry", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-30T10:00:00Z"));
    expect(parseLocalSpeechPreference("先别说话")).toEqual({ mode: "quiet", ttlMs: 300_000 });
    expect(parseLocalSpeechPreference("完成时告诉我")).toEqual({ mode: "announce_on_finish", ttlMs: null });
    expect(parseLocalSpeechPreference("恢复默认")).toEqual({ mode: "default", ttlMs: null });

    const ctrl = new SpeechPreferenceController();
    ctrl.setMode("quiet", 5000);
    expect(ctrl.shouldSpeakFor("completed")).toBe(false);
    vi.advanceTimersByTime(5001);
    expect(ctrl.currentMode).toBe("default");
    expect(ctrl.shouldSpeakFor("step")).toBe(true);

    ctrl.setMode("announce_on_finish");
    expect(ctrl.shouldSpeakFor("step")).toBe(false);
    expect(ctrl.shouldSpeakFor("completed")).toBe(true);
    vi.useRealTimers();
  });
});

describe("SpeculativeDelegationTracker", () => {
  it("triggers prewarm on speech start, reminds on pause >= 1.8s, and caps at 2 reminders", () => {
    const tracker = new SpeculativeDelegationTracker();
    const opts = { enabled: true, active: true, supportsStandaloneEvents: true, hasPendingConfirm: false };

    const t0 = 10_000;
    const r0 = tracker.onMicLevel(0.2, opts, t0);
    expect(r0.startedSpeech).toBe(true);
    expect(r0.shouldRemind).toBe(false);

    // Still talking at +1.9s
    tracker.onMicLevel(0.2, opts, t0 + 1900);
    // Short pause of 400ms -> should trigger reminder #1
    const rPause = tracker.onMicLevel(0.01, opts, t0 + 2300);
    expect(rPause.shouldRemind).toBe(true);
    expect(tracker.remindersInUtterance).toBe(1);

    // Cooldown prevents immediate 2nd reminder
    const rCool = tracker.onMicLevel(0.2, opts, t0 + 3500);
    expect(rCool.shouldRemind).toBe(false);

    // Continuous speech past cooldown -> reminder #2
    const rCont = tracker.onMicLevel(0.2, opts, t0 + 6000);
    expect(rCont.shouldRemind).toBe(true);
    expect(tracker.remindersInUtterance).toBe(2);

    // Long silence ends speech & allows cutover
    const rEnd = tracker.onMicLevel(0.0, opts, t0 + 8000);
    expect(rEnd.endedSpeech).toBe(true);
    expect(tracker.isQuietForCutover(t0 + 8000)).toBe(true);
  });
});

describe("PreconnectManager & SessionHandoffController", () => {
  const origWs = globalThis.WebSocket;
  const origFetch = globalThis.fetch;

  beforeEach(() => {
    FakeSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeSocket);
  });

  afterEach(() => {
    vi.stubGlobal("WebSocket", origWs);
    vi.stubGlobal("fetch", origFetch);
    vi.useRealTimers();
  });

  it("PreconnectManager opens warm socket and adopts matching settings", () => {
    const pm = new PreconnectManager();
    const s = makeSettings({ sendScreenFramesToRealtime: false });
    const onReady = vi.fn();
    pm.preconnect(s, false, onReady);
    expect(FakeSocket.instances).toHaveLength(1);
    const ws = FakeSocket.instances[0];
    ws.open();
    ws.emit({ type: "session.created" });
    expect(pm.isReady).toBe(true);
    expect(onReady).toHaveBeenCalledTimes(1);

    const adopted = pm.adoptIfMatching(s);
    expect(adopted).not.toBeNull();
    expect(adopted?.alreadySessionCreated).toBe(true);
    expect(pm.adoptIfMatching(s)).toBeNull();
  });

  it("SessionHandoffController fetches SQLite handoff prompt and prepares standby cutover", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ handoffPrompt: "[SESSION HANDOFF] User prefers Chrome" }),
      })
    );

    const hc = new SessionHandoffController();
    const s = makeSettings({ sessionRotationEnabled: true, sessionRotationThreshold: 0.75 });
    const check = hc.shouldTriggerRotation(s, {
      active: true,
      contextUsageRatio: 0.82,
      sessionStartedAt: Date.now(),
    });
    expect(check.trigger).toBe(true);

    const onCutover = vi.fn();
    await hc.prepareStandby(s, () => true, onCutover);
    expect(FakeSocket.instances).toHaveLength(1);
    const standby = FakeSocket.instances[0];
    standby.open();
    expect(standby.sent.some((m) => m.includes("User prefers Chrome"))).toBe(true);
    standby.emit({ type: "session.created" });
    expect(hc.isStandbyReady).toBe(true);
    expect(onCutover).toHaveBeenCalledTimes(1);

    const taken = hc.takeReadyStandby();
    expect(taken?.ws).toBe(standby);
    expect(hc.rotationCount).toBe(1);
  });
});
