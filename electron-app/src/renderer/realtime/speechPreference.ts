/**
 * 前台语音静默/播报偏好状态机与自然语言指令解析器
 */

export type SpeechPreferenceMode = "default" | "announce_on_finish" | "quiet";

export function parseLocalSpeechPreference(
  text: string
): { mode: SpeechPreferenceMode; ttlMs: number | null } | null {
  const s = (text || "").trim();
  if (!s || s.length > 48) return null;
  if (/(?:恢复默认|恢复语音|恢复播报|可以说话了|restore\s+defaults)/i.test(s)) {
    return { mode: "default", ttlMs: null };
  }
  if (/(?:先别说话|暂时别说话|先安静一下|暂时静音|先不要播报|stay\s+quiet\s+for\s+now)/i.test(s)) {
    return { mode: "quiet", ttlMs: 300_000 };
  }
  if (/(?:保持安静|全程静音|不要语音播报|关掉播报|不要出声|stay\s+silent)/i.test(s)) {
    return { mode: "quiet", ttlMs: null };
  }
  if (/(?:完成时告诉我|做完告诉我|每个任务完成告诉我|汇报结果|tell\s+me\s+when\s+you\s+finish)/i.test(s)) {
    return { mode: "announce_on_finish", ttlMs: null };
  }
  return null;
}

export class SpeechPreferenceController {
  private mode: SpeechPreferenceMode = "default";
  private expiresAt: number | null = null;

  get currentMode(): SpeechPreferenceMode {
    if (this.expiresAt !== null && Date.now() >= this.expiresAt) {
      this.mode = "default";
      this.expiresAt = null;
    }
    return this.mode;
  }

  setMode(mode: SpeechPreferenceMode, ttlMs: number | null = null): void {
    this.mode = mode;
    this.expiresAt = ttlMs && ttlMs > 0 ? Date.now() + ttlMs : null;
  }

  shouldSpeakFor(eventKind: "step" | "completed" | "failed" | "confirm"): boolean {
    const mode = this.currentMode;
    if (mode === "quiet") return false;
    if (mode === "announce_on_finish") {
      return eventKind === "completed" || eventKind === "failed" || eventKind === "confirm";
    }
    return true;
  }
}
