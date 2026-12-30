import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  DEFAULT_APP_SETTINGS,
  type AppSettings,
  type EngineState,
  type SidecarToClientMessage,
} from "../../shared/protocol";
import { MSIcons, MSStatusOrb, MSWaveform } from "../components/MSComponents";
import { RealtimeVoiceManager } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";
import {
  buildSidecarSessionConfig,
  computeFloatingBarHeight,
  deriveStatusBarPresentation,
  FLOATING_BAR_BASE_HEIGHT,
  formatTranscriptCaption,
  planHotkeyAbort,
  planSidecarMessageEffects,
  planTextSubmission,
  planVoiceToggle,
  reduceVoiceConnectionState,
} from "./floatingBarLogic";

export function FloatingBar({ isDark: _isDark }: { isDark: boolean }) {
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_APP_SETTINGS);
  const [sidecarConnected, setSidecarConnected] = useState(false);
  const [engineState, setEngineState] = useState<EngineState>("idle");
  const [summary, setSummary] = useState("正在连接桌面引擎...");
  const [activeApp, setActiveApp] = useState<string | null>(null);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [inputText, setInputText] = useState("");
  const [inputFocused, setInputFocused] = useState(false);
  const [voiceActive, setVoiceActive] = useState(false);
  const [voiceNote, setVoiceNote] = useState("");
  const [transientCaption, setTransientCaption] = useState<{ text: string; done: boolean } | null>(null);
  const [replyCard, setReplyCard] = useState<string | null>(null);
  const [uipiNotice, setUipiNotice] = useState<string | null>(null);
  const [elevating, setElevating] = useState(false);
  const [micLevel, setMicLevel] = useState(0);

  const sidecarRef = useRef<SidecarClient | null>(null);
  const realtimeRef = useRef<RealtimeVoiceManager | null>(null);
  const settingsRef = useRef<AppSettings>(DEFAULT_APP_SETTINGS);
  const activeTaskIdRef = useRef<string | null>(null);
  const captionTimerRef = useRef<number | null>(null);
  const replyTimerRef = useRef<number | null>(null);
  const replyCardRef = useRef<HTMLDivElement | null>(null);
  const uipiCardRef = useRef<HTMLDivElement | null>(null);

  const dismissReplyCard = () => {
    if (replyTimerRef.current !== null) {
      window.clearTimeout(replyTimerRef.current);
      replyTimerRef.current = null;
    }
    setReplyCard(null);
  };

  const showReplyCard = (text: string, durationMs = 12000) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    setReplyCard(trimmed);
    if (replyTimerRef.current !== null) {
      window.clearTimeout(replyTimerRef.current);
    }
    replyTimerRef.current = window.setTimeout(() => {
      setReplyCard(null);
      replyTimerRef.current = null;
    }, durationMs);
  };

  const pauseReplyCardTimer = () => {
    if (replyTimerRef.current !== null) {
      window.clearTimeout(replyTimerRef.current);
      replyTimerRef.current = null;
    }
  };

  const resumeReplyCardTimer = (durationMs = 6000) => {
    if (!replyCard) return;
    if (replyTimerRef.current !== null) {
      window.clearTimeout(replyTimerRef.current);
    }
    replyTimerRef.current = window.setTimeout(() => {
      setReplyCard(null);
      replyTimerRef.current = null;
    }, durationMs);
  };

  const showTransientCaption = (text: string, done = false, durationMs = 5000) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    setTransientCaption({ text: trimmed, done });
    if (captionTimerRef.current !== null) {
      window.clearTimeout(captionTimerRef.current);
    }
    captionTimerRef.current = window.setTimeout(() => {
      setTransientCaption(null);
      captionTimerRef.current = null;
    }, durationMs);
  };

  const clearTransientCaption = () => {
    if (captionTimerRef.current !== null) {
      window.clearTimeout(captionTimerRef.current);
      captionTimerRef.current = null;
    }
    setTransientCaption(null);
  };

  useEffect(() => {
    activeTaskIdRef.current = activeTaskId;
  }, [activeTaskId]);

  const syncConfigToSidecar = (cfg: AppSettings) => {
    sidecarRef.current?.send(
      buildSidecarSessionConfig(cfg, realtimeRef.current?.isActive ?? false)
    );
  };

  useEffect(() => {
    const client = new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl);
    sidecarRef.current = client;

    const rtManager = new RealtimeVoiceManager(DEFAULT_APP_SETTINGS, {
      onDispatchIntent: (intent, mode, extra) => {
        window.skydiveBridge?.blurFloatingBar();
        dismissReplyCard();
        setUipiNotice(null);
        const tid = client.sendUserIntent(intent, mode, undefined, extra);
        setActiveTaskId(tid);
        showTransientCaption(`你：${intent}`);
        return tid;
      },
      onSteerTask: (taskId, feedback) => {
        client.sendSteer(taskId || activeTaskIdRef.current || "", feedback);
        showTransientCaption(`纠偏：${feedback}`);
      },
      onAbortTask: (reason) => {
        client.sendAbort(reason, activeTaskIdRef.current || undefined);
      },
      onConfirmDecision: (confirmId, approved, decision) => {
        client.sendConfirmResponse(confirmId, approved, decision);
        void window.skydiveBridge?.submitConfirmDecision(confirmId, approved, decision);
      },
      onTelemetry: (report) => {
        client.sendTelemetryReport(report);
      },
      onPrewarmPlanner: () => {
        client.sendPrewarm();
      },
      onSpeechPreferenceChange: (prefMode) => {
        const note =
          prefMode === "quiet"
            ? "语音播报已静音（说「恢复默认」取消）"
            : prefMode === "announce_on_finish"
              ? "已切换为仅任务完成时播报"
              : "已恢复默认语音播报";
        showTransientCaption(note, true, 3200);
      },
      onTranscript: (role, text) => {
        const caption = formatTranscriptCaption(role, text);
        if (caption) {
          showTransientCaption(caption);
        }
      },
      onMicLevel: (lvl) => setMicLevel(lvl),
      onConnectionState: (st, detail) => {
        const transition = reduceVoiceConnectionState(st, detail, settingsRef.current);
        setVoiceActive(transition.voiceActive);
        setVoiceNote(transition.voiceNote);
        if (transition.clearCaption) {
          clearTransientCaption();
        }
        if (transition.transientCaption) {
          showTransientCaption(
            transition.transientCaption.text,
            transition.transientCaption.done,
            transition.transientCaption.durationMs
          );
        }
        if (transition.summaryUpdate) {
          setSummary(transition.summaryUpdate);
        }
        setEngineState(transition.nextEngineState);
        if (transition.sidecarFrameConfig) {
          client.send(transition.sidecarFrameConfig);
        }
      },
    });
    realtimeRef.current = rtManager;

    const unsubConn = client.onConnectionChange((ok) => {
      setSidecarConnected(ok);
      if (ok) {
        setSummary("");
        syncConfigToSidecar(settingsRef.current);
      } else {
        setSummary("正在重连 Python 桌面引擎...");
      }
    });

    const unsubMsg = client.onMessage((msg: SidecarToClientMessage) => {
      const effects = planSidecarMessageEffects(msg, settingsRef.current.virtualCursor);
      if (effects.engineState !== undefined) setEngineState(effects.engineState);
      if (effects.summary !== undefined) setSummary(effects.summary);
      if (effects.activeApp !== undefined) setActiveApp(effects.activeApp);
      if (effects.hasTaskIdUpdate) setActiveTaskId(effects.activeTaskId ?? null);
      if (effects.uipiAction) {
        setUipiNotice(effects.uipiAction.kind === "set" ? effects.uipiAction.text : null);
      }
      if (effects.shouldBlurFloatingBar) {
        window.skydiveBridge?.blurFloatingBar();
      }
      if (effects.broadcastCursorTarget) {
        window.skydiveBridge?.broadcastCursorTarget(effects.broadcastCursorTarget);
      }
      if (effects.pendingConfirmId !== undefined) {
        rtManager.setPendingConfirm(effects.pendingConfirmId);
      }
      if (effects.openConfirmDialog) {
        void window.skydiveBridge?.openConfirmDialog(effects.openConfirmDialog);
      }
      if (effects.clearCaption) {
        clearTransientCaption();
      }
      if (effects.replyCard) {
        showReplyCard(effects.replyCard.text, effects.replyCard.durationMs);
      } else if (effects.transientCaption) {
        showTransientCaption(effects.transientCaption.text, effects.transientCaption.done);
      }
      if (effects.forwardStatusToRealtime) {
        rtManager.notifySidecarStatus(effects.forwardStatusToRealtime);
      }
      if (effects.forwardTaskEventToRealtime) {
        rtManager.notifyTaskEvent(effects.forwardTaskEventToRealtime);
      }
      if (effects.forwardScreenFrameToRealtime) {
        rtManager.forwardScreenFrame(effects.forwardScreenFrameToRealtime);
      }
    });

    client.connect();

    const unsubs: Array<() => void> = [unsubConn, unsubMsg];
    if (window.skydiveBridge) {
      void window.skydiveBridge.getSettings().then((loaded) => {
        settingsRef.current = loaded;
        setSettings(loaded);
        client.setBaseUrl(loaded.sidecarUrl);
        rtManager.updateSettings(loaded);
        if (client.isConnected) syncConfigToSidecar(loaded);
      });

      unsubs.push(
        window.skydiveBridge.onSettingsChanged((updated) => {
          settingsRef.current = updated;
          setSettings(updated);
          client.setBaseUrl(updated.sidecarUrl);
          rtManager.updateSettings(updated);
          syncConfigToSidecar(updated);
        })
      );

      unsubs.push(
        window.skydiveBridge.onConfirmDecision(({ confirmId, approved, decision }) => {
          rtManager.setPendingConfirm(null);
          client.sendConfirmResponse(confirmId, approved, decision);
        })
      );

      unsubs.push(
        window.skydiveBridge.onHotkeyWake(() => {
          if (planVoiceToggle(rtManager.isActive) === "stop") {
            rtManager.stop();
          } else {
            void rtManager.start();
          }
        })
      );

      unsubs.push(
        window.skydiveBridge.onHotkeyAbort(() => {
          const plan = planHotkeyAbort(activeTaskIdRef.current);
          if (plan.clearPendingConfirm) rtManager.setPendingConfirm(null);
          client.sendAbort(plan.reason, plan.taskId);
          if (plan.clearActiveTask) setActiveTaskId(null);
        })
      );
    }

    return () => {
      if (captionTimerRef.current !== null) {
        window.clearTimeout(captionTimerRef.current);
        captionTimerRef.current = null;
      }
      if (replyTimerRef.current !== null) {
        window.clearTimeout(replyTimerRef.current);
        replyTimerRef.current = null;
      }
      for (const fn of unsubs) fn();
      rtManager.stop();
      client.disconnect();
    };
  }, []);

  useLayoutEffect(() => {
    if (!replyCard && !uipiNotice) {
      window.skydiveBridge?.resizeFloatingBar(FLOATING_BAR_BASE_HEIGHT);
      return;
    }
    const syncHeight = () => {
      const replyH = replyCardRef.current ? replyCardRef.current.getBoundingClientRect().height : 0;
      const uipiH = uipiCardRef.current ? uipiCardRef.current.getBoundingClientRect().height : 0;
      window.skydiveBridge?.resizeFloatingBar(
        computeFloatingBarHeight(Boolean(replyCard), Boolean(uipiNotice), replyH, uipiH)
      );
    };
    syncHeight();
    if (typeof ResizeObserver !== "undefined") {
      const ro = new ResizeObserver(syncHeight);
      if (replyCardRef.current) ro.observe(replyCardRef.current);
      if (uipiCardRef.current) ro.observe(uipiCardRef.current);
      return () => ro.disconnect();
    }
  }, [replyCard, uipiNotice]);

  const handleRelaunchAsAdmin = async () => {
    if (elevating || !window.skydiveBridge?.relaunchAsAdmin) return;
    setElevating(true);
    try {
      const res = await window.skydiveBridge.relaunchAsAdmin();
      if (!res.ok) {
        showTransientCaption(res.error || "管理员提权未完成", false, 5000);
      }
    } catch (err) {
      showTransientCaption(`提权重启失败：${err instanceof Error ? err.message : String(err)}`, false, 5000);
    } finally {
      setElevating(false);
    }
  };

  const handleToggleVoice = () => {
    const rt = realtimeRef.current;
    if (!rt) return;
    if (planVoiceToggle(rt.isActive) === "stop") {
      rt.stop();
    } else {
      void rt.start();
    }
    window.skydiveBridge?.blurFloatingBar();
  };

  const handleSubmitText = (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!sidecarRef.current) return;
    const plan = planTextSubmission(inputText, activeTaskId, engineState);
    if (plan.kind === "noop") return;
    setInputText("");
    dismissReplyCard();
    setUipiNotice(null);
    if (document.activeElement instanceof HTMLElement) {
      document.activeElement.blur();
    }
    window.skydiveBridge?.blurFloatingBar();
    if (plan.kind === "steer") {
      sidecarRef.current.sendSteer(plan.taskId, plan.text);
      showTransientCaption(plan.caption);
    } else {
      const tid = sidecarRef.current.sendUserIntent(plan.text, plan.mode);
      setActiveTaskId(tid);
      showTransientCaption(plan.caption);
    }
  };

  const handleAbort = () => {
    sidecarRef.current?.sendAbort("toolbar_abort", activeTaskId || undefined);
    setActiveTaskId(null);
  };

  const {
    phase,
    statusLine,
    statusDone,
    showActiveApp,
    showStatusStrip,
    placeholder,
    primaryAction,
  } = deriveStatusBarPresentation({
    sidecarConnected,
    engineState,
    voiceActive,
    micLevel,
    summary,
    voiceNote,
    activeApp,
    inputText,
    transientCaption,
    replyCard,
    uipiNotice,
  });

  return (
    <div
      className="ms-bar-shell"
      onMouseEnter={() => {
        if (!voiceActive && settingsRef.current.voicePreconnectEnabled) {
          realtimeRef.current?.preconnect();
        }
      }}
    >
      {/* Windows UIPI 拦截一键管理员重启提示条 */}
      {uipiNotice && (
        <div ref={uipiCardRef} className="ms-uipi-card no-drag">
          <div className="ms-uipi-info">
            <span className="ms-uipi-title">
              <MSIcons.Shield size={13} color="var(--ms-amber)" />
              <span>目标窗口为管理员权限，输入被 Windows UIPI 拦截</span>
            </span>
            <span className="ms-uipi-detail" title={uipiNotice}>
              {uipiNotice}
            </span>
          </div>
          <div className="ms-uipi-actions">
            <button
              type="button"
              className="ms-uipi-btn"
              disabled={elevating}
              onClick={() => void handleRelaunchAsAdmin()}
              title="通过 Windows UAC 以管理员身份重启 SkyDuplex"
            >
              {elevating ? "正在提权重启..." : "以管理员身份重启"}
            </button>
            <button
              type="button"
              className="ms-reply-close"
              onClick={() => setUipiNotice(null)}
              title="忽略提示"
            >
              ×
            </button>
          </div>
        </div>
      )}

      {/* SkyDuplex 风格悬浮回答卡片（完整多行展示后台 VLM 的 say 结果，可复制/手动关闭） */}
      {replyCard && (
        <div
          ref={replyCardRef}
          className="ms-reply-card no-drag"
          onMouseEnter={pauseReplyCardTimer}
          onMouseLeave={() => resumeReplyCardTimer(6000)}
        >
          <div className="ms-reply-header">
            <span className="ms-reply-dot" />
            <span className="ms-reply-tag">SKYDUPLEX</span>
            <button
              type="button"
              className="ms-reply-close"
              onClick={dismissReplyCard}
              title="关闭"
            >
              ×
            </button>
          </div>
          <div className="ms-reply-body">{replyCard}</div>
        </div>
      )}

      {/* 顶部细长毛玻璃状态胶囊（唯一实时转写 / 执行进度 / 错误气泡，随悬浮条移动） */}
      {showStatusStrip && (
        <div className="ms-status-strip drag-region" title={statusLine}>
          <MSStatusOrb size={13} done={statusDone} />
          {showActiveApp && (
            <span style={{ color: "var(--ms-muted)", flexShrink: 0 }}>
              {activeApp} ·
            </span>
          )}
          <span
            style={{
              overflow: "hidden",
              textOverflow: "ellipsis",
              color: engineState === "error" ? "var(--ms-rose)" : "var(--ms-secondary)",
            }}
          >
            {statusLine}
          </span>
        </div>
      )}

      {/* 主 52px SkyDuplex 毛玻璃胶囊（靛蓝→青色渐变边框） */}
      <div className={`ms-capsule-wrap drag-region ${voiceActive || inputFocused || phase.busy ? "is-active" : ""}`}>
        <form onSubmit={handleSubmitText} className="ms-capsule-inner">
          {/* 左侧：全双工语音开关状态胶囊（声波动画 + 阶段标签） */}
          <button
            type="button"
            className="ms-phase-pill no-drag"
            onClick={handleToggleVoice}
            title={
              voiceActive
                ? `点击暂停全双工语音 (${settings.wakeHotkey})`
                : `点击开启全双工语音 (${settings.wakeHotkey})`
            }
            style={{
              background: phase.tint,
              borderColor: phase.border,
            }}
          >
            <span
              className="ms-phase-circle"
              style={{
                background: voiceActive ? phase.tint : "var(--ms-control-bg)",
              }}
            >
              {voiceActive ? (
                <MSWaveform level={micLevel} color={phase.color} active={voiceActive} />
              ) : (
                <MSIcons.MicOff size={13} color="var(--ms-muted)" />
              )}
            </span>
            <span className="ms-phase-label" style={{ color: phase.color }}>
              {phase.label}
            </span>
          </button>

          {/* 中间：极简无框输入框 */}
          <input
            className="ms-bar-input no-drag"
            value={inputText}
            onFocus={() => setInputFocused(true)}
            onBlur={() => setInputFocused(false)}
            onChange={(e) => setInputText(e.target.value)}
            placeholder={placeholder}
          />

          {/* 主动作按钮：执行中显示红色 Stop 胶囊，有文本显示靛青渐变发送圆钮 */}
          {primaryAction === "stop" ? (
            <button
              type="button"
              className="ms-bar-stop no-drag"
              onClick={handleAbort}
              title={`停止当前任务 (${settings.abortHotkey})`}
            >
              <MSIcons.StopSquare size={9} color="#ffffff" />
              <span>停止</span>
            </button>
          ) : primaryAction === "send" ? (
            <button
              type="submit"
              className="ms-bar-send no-drag"
              disabled={!sidecarConnected}
              title={phase.busy ? "发送中途纠偏" : "发送任务指令"}
            >
              <MSIcons.SendArrow size={14} color="#ffffff" />
            </button>
          ) : null}

          <span className="ms-bar-divider" />

          {/* 右侧：紧凑圆形图标按钮 */}
          <div className="no-drag" style={{ display: "flex", alignItems: "center", gap: 3 }}>
            {!phase.busy && (
              <button
                type="button"
                className="ms-icon-btn"
                onClick={handleAbort}
                title={`全局急停 (${settings.abortHotkey})`}
              >
                <MSIcons.StopSquare size={10} />
              </button>
            )}
            <button
              type="button"
              className="ms-icon-btn"
              onClick={() => void window.skydiveBridge?.openSettingsWindow()}
              title="设置（MiniCPM-o 5.5 / 执行大脑 / 本地模型）"
            >
              <MSIcons.Gear size={14} />
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
