/**
 * 推测性提前委派状态机（Speculative Early Delegation）
 *
 * 在用户长指令说话持续 >= 3.0s，或说话 >= 1.8s 后出现短停顿且尚未委派/回复时，
 * 触发轻量预提醒与后台 Planner 预热（每次发言最多 2 次，冷却 >= 3.5s）。
 */

export const SPECULATIVE_PAUSE_MIN_MS = 1800;
export const SPECULATIVE_CONTINUOUS_MS = 3000;
export const SPECULATIVE_RETRY_COOLDOWN_MS = 3500;
export const SPECULATIVE_MAX_REMINDERS = 2;

export interface SpeculativeTickResult {
  startedSpeech: boolean;
  shouldRemind: boolean;
  endedSpeech: boolean;
}

export class SpeculativeDelegationTracker {
  speechStartedAt = 0;
  lastSpeechActiveAt = 0;
  lastReminderAt = 0;
  remindersInUtterance = 0;
  delegatedInUtterance = false;
  assistantSpokeInUtterance = false;
  firstAudioRecorded = false;
  lastAudioOutAt = 0;
  currentTurnTraceId = "";
  lastTtfaMs: number | undefined = undefined;
  lastFirstToolCallMs: number | undefined = undefined;

  onMicLevel(
    micLevel: number,
    opts: { enabled: boolean; active: boolean; supportsStandaloneEvents: boolean; hasPendingConfirm: boolean },
    now: number = Date.now()
  ): SpeculativeTickResult {
    const out: SpeculativeTickResult = {
      startedSpeech: false,
      shouldRemind: false,
      endedSpeech: false,
    };
    if (!opts.enabled || !opts.active || !opts.supportsStandaloneEvents) {
      return out;
    }

    const isTalking = micLevel > 0.08;
    if (isTalking) {
      if (this.speechStartedAt === 0) {
        this.speechStartedAt = now;
        this.remindersInUtterance = 0;
        this.delegatedInUtterance = false;
        this.assistantSpokeInUtterance = false;
        this.firstAudioRecorded = false;
        this.currentTurnTraceId = `tr_${now.toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
        out.startedSpeech = true;
      }
      this.lastSpeechActiveAt = now;
    }

    if (this.speechStartedAt === 0 || opts.hasPendingConfirm) {
      return out;
    }

    const spokenMs = now - this.speechStartedAt;
    const silenceMs = now - this.lastSpeechActiveAt;
    const sinceReminder = now - this.lastReminderAt;

    if (
      !this.delegatedInUtterance &&
      !this.assistantSpokeInUtterance &&
      this.remindersInUtterance < SPECULATIVE_MAX_REMINDERS &&
      sinceReminder >= SPECULATIVE_RETRY_COOLDOWN_MS &&
      ((spokenMs >= SPECULATIVE_PAUSE_MIN_MS && silenceMs >= 320 && silenceMs <= 1200) ||
        (isTalking && spokenMs >= SPECULATIVE_CONTINUOUS_MS))
    ) {
      this.remindersInUtterance += 1;
      this.lastReminderAt = now;
      out.shouldRemind = true;
    }

    if (!isTalking && silenceMs > 1800) {
      this.speechStartedAt = 0;
      out.endedSpeech = true;
    }

    return out;
  }

  recordAssistantAudio(now: number = Date.now()): boolean {
    this.lastAudioOutAt = now;
    this.assistantSpokeInUtterance = true;
    if (!this.firstAudioRecorded && this.speechStartedAt > 0) {
      this.firstAudioRecorded = true;
      this.lastTtfaMs = Math.max(1, now - this.speechStartedAt);
      return true;
    }
    return false;
  }

  recordToolCall(now: number = Date.now()): void {
    this.delegatedInUtterance = true;
    if (this.speechStartedAt > 0) {
      this.lastFirstToolCallMs = Math.max(1, now - this.speechStartedAt);
    }
  }

  isQuietForCutover(now: number = Date.now()): boolean {
    return this.speechStartedAt === 0 && now - this.lastAudioOutAt >= 1000;
  }
}
