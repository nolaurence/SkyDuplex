import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  DEFAULT_APP_SETTINGS,
  isUipiBlockedMessage,
  type AppSettings,
  type EngineState,
  type SidecarToClientMessage,
} from "../../shared/protocol";
import { MSIcons, MSStatusOrb, MSWaveform } from "../components/MSComponents";
import { RealtimeVoiceManager } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";

interface PhaseDisplay {
  label: string;
  color: string;
  tint: string;
  border: string;
  busy: boolean;
}

function resolvePhaseDisplay(
  sidecarConnected: boolean,
  engineState: EngineState,
  voiceActive: boolean,
  micLevel: number
): PhaseDisplay {
  if (!sidecarConnected) {
    return {
      label: "SYNC",
      color: "var(--ms-amber)",
      tint: "rgba(245, 158, 11, 0.14)",
      border: "rgba(245, 158, 11, 0.55)",
      busy: false,
    };
  }
  if (engineState === "error") {
    return {
      label: "ERROR",
      color: "var(--ms-rose)",
      tint: "rgba(251, 113, 133, 0.15)",
      border: "rgba(251, 113, 133, 0.65)",
      busy: false,
    };
  }
  if (engineState === "waiting_confirm") {
    return {
      label: "CONFIRM",
      color: "var(--ms-amber)",
      tint: "rgba(245, 158, 11, 0.16)",
      border: "rgba(245, 158, 11, 0.72)",
      busy: true,
    };
  }
  if (engineState === "planning") {
    return {
      label: "PLANNING",
      color: "var(--ms-indigo-hi)",
      tint: "rgba(99, 102, 241, 0.16)",
      border: "rgba(99, 102, 241, 0.72)",
      busy: true,
    };
  }
  if (engineState === "acting") {
    return {
      label: "ACTION",
      color: "var(--ms-sky)",
      tint: "rgba(34, 211, 238, 0.16)",
      border: "rgba(34, 211, 238, 0.72)",
      busy: true,
    };
  }
  if (voiceActive) {
    if (micLevel > 0.16) {
      return {
        label: "HEARING",
        color: "var(--ms-sky)",
        tint: "rgba(34, 211, 238, 0.16)",
        border: "rgba(34, 211, 238, 0.72)",
        busy: false,
      };
    }
    return {
      label: "LIVE",
      color: "var(--ms-emerald)",
      tint: "rgba(16, 185, 129, 0.15)",
      border: "rgba(16, 185, 129, 0.68)",
      busy: false,
    };
  }
  return {
    label: "PAUSED",
    color: "var(--ms-muted)",
    tint: "var(--ms-control-bg)",
    border: "var(--ms-border)",
    busy: false,
  };
}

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
    sidecarRef.current?.send({
      type: "session_config",
      provider: cfg.backendProvider,
      vlmEndpoint: cfg.vlmEndpoint,
      model: cfg.vlmModel,
      antigravityModel: cfg.antigravityModel,
      apiKey: cfg.vlmApiKey,
      dpiMode: cfg.dpiMode,
      safetyConfirmEnabled: cfg.safetyConfirmEnabled,
      dryRun: cfg.dryRun,
      frameStreamEnabled: cfg.sendScreenFramesToRealtime && (realtimeRef.current?.isActive ?? false),
      frameFps: cfg.frameFps,
    });
  };

  useEffect(() => {
    const client = new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl);
    sidecarRef.current = client;

    const rtManager = new RealtimeVoiceManager(DEFAULT_APP_SETTINGS, {
      onDispatchIntent: (intent, mode) => {
        window.skydiveBridge?.blurFloatingBar();
        dismissReplyCard();
        setUipiNotice(null);
        const tid = client.sendUserIntent(intent, mode);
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
      onConfirmDecision: (confirmId, approved) => {
        client.sendConfirmResponse(confirmId, approved);
        void window.skydiveBridge?.submitConfirmDecision(confirmId, approved);
      },
      onTranscript: (role, text) => {
        if (text.trim()) {
          showTransientCaption(role === "assistant" ? `AI：${text.trim()}` : `你：${text.trim()}`);
        }
      },
      onMicLevel: (lvl) => setMicLevel(lvl),
      onConnectionState: (st, detail) => {
        setVoiceActive(st === "connected" || st === "connecting");
        if (st === "connecting") {
          setVoiceNote(detail || "");
        } else if (st === "connected") {
          setVoiceNote("");
          if (detail) showTransientCaption(detail, true, 4000);
        } else if (st === "disconnected") {
          setVoiceNote("");
          clearTransientCaption();
        } else if (st === "error") {
          setVoiceNote("");
          clearTransientCaption();
          if (detail) {
            setSummary(detail);
            setEngineState("error");
          }
        }
        if (st === "connected") {
          setEngineState((prev) => (prev === "idle" || prev === "error" ? "listening" : prev));
          client.send({
            type: "session_config",
            frameStreamEnabled: settingsRef.current.sendScreenFramesToRealtime,
            frameFps: settingsRef.current.frameFps,
          });
        } else if (st === "disconnected") {
          setEngineState((prev) => (prev === "listening" ? "idle" : prev));
          client.send({ type: "session_config", frameStreamEnabled: false });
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
      if (msg.type === "status") {
        setEngineState(msg.state);
        setSummary(msg.summary);
        setActiveApp(msg.activeApp || null);
        if (msg.taskId !== undefined) setActiveTaskId(msg.taskId || null);
        if (isUipiBlockedMessage(msg.summary)) {
          setUipiNotice(msg.summary);
        }
        if (msg.state === "acting") {
          window.skydiveBridge?.blurFloatingBar();
        }
        rtManager.notifySidecarStatus(msg);
      } else if (msg.type === "cursor_target") {
        if (settingsRef.current.virtualCursor) {
          window.skydiveBridge?.broadcastCursorTarget(msg);
        }
      } else if (msg.type === "confirm_request") {
        rtManager.setPendingConfirm(msg.confirmId);
        void window.skydiveBridge?.openConfirmDialog(msg);
      } else if (msg.type === "task_event") {
        const kind = msg.event || msg.eventType;
        if (kind === "completed" || kind === "aborted" || kind === "failed") {
          setActiveTaskId(null);
        }
        if (kind === "completed") {
          setUipiNotice(null);
        }
        if (isUipiBlockedMessage(msg.message) || isUipiBlockedMessage(msg.reply)) {
          setUipiNotice((msg.message || msg.reply || "").trim());
        }
        const replyText = msg.reply?.trim();
        if (replyText) {
          clearTransientCaption();
          showReplyCard(replyText, 12000);
        } else if (msg.message?.trim()) {
          showTransientCaption(msg.message, kind === "completed");
        }
        rtManager.notifyTaskEvent(msg);
      } else if (msg.type === "screen_frame") {
        rtManager.forwardScreenFrame(msg);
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
        window.skydiveBridge.onConfirmDecision(({ confirmId, approved }) => {
          rtManager.setPendingConfirm(null);
          client.sendConfirmResponse(confirmId, approved);
        })
      );

      unsubs.push(
        window.skydiveBridge.onHotkeyWake(() => {
          if (rtManager.isActive) {
            rtManager.stop();
          } else {
            void rtManager.start();
          }
        })
      );

      unsubs.push(
        window.skydiveBridge.onHotkeyAbort(() => {
          rtManager.setPendingConfirm(null);
          client.sendAbort("hotkey_emergency_stop", activeTaskIdRef.current || undefined);
          setActiveTaskId(null);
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
      window.skydiveBridge?.resizeFloatingBar(92);
      return;
    }
    const syncHeight = () => {
      const replyH = replyCardRef.current ? Math.ceil(replyCardRef.current.getBoundingClientRect().height) : 0;
      const uipiH = uipiCardRef.current ? Math.ceil(uipiCardRef.current.getBoundingClientRect().height) : 0;
      const extraGap = replyH > 0 && uipiH > 0 ? 6 : 0;
      const cardsH = replyH + uipiH + extraGap;
      // 52px capsule + 10px padding + 8px gap + cardsH + 6px breathing room
      window.skydiveBridge?.resizeFloatingBar(Math.max(92, cardsH + 76));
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
    if (rt.isActive) {
      rt.stop();
    } else {
      void rt.start();
    }
    window.skydiveBridge?.blurFloatingBar();
  };

  const handleSubmitText = (e?: React.FormEvent) => {
    e?.preventDefault();
    const text = inputText.trim();
    if (!text || !sidecarRef.current) return;
    setInputText("");
    dismissReplyCard();
    setUipiNotice(null);
    if (document.activeElement instanceof HTMLElement) {
      document.activeElement.blur();
    }
    window.skydiveBridge?.blurFloatingBar();
    if (activeTaskId && (engineState === "planning" || engineState === "acting")) {
      sidecarRef.current.sendSteer(activeTaskId, text);
      showTransientCaption(`纠偏：${text}`);
    } else {
      const tid = sidecarRef.current.sendUserIntent(text, "auto");
      setActiveTaskId(tid);
      showTransientCaption(`你：${text}`);
    }
  };

  const handleAbort = () => {
    sidecarRef.current?.sendAbort("toolbar_abort", activeTaskId || undefined);
    setActiveTaskId(null);
  };

  const phase = resolvePhaseDisplay(sidecarConnected, engineState, voiceActive, micLevel);
  const hasText = inputText.trim().length > 0;
  const isErrorOrOffline = !sidecarConnected || engineState === "error";
  const statusLine = isErrorOrOffline
    ? summary
    : transientCaption?.text || (phase.busy ? summary : voiceActive ? voiceNote : "");
  const statusDone = !isErrorOrOffline && Boolean(transientCaption?.done);
  const showActiveApp = Boolean(
    activeApp &&
      phase.busy &&
      !transientCaption &&
      !/^(skyduplex|electron)(\.exe)?$/i.test(activeApp.trim())
  );
  const showStatusStrip = Boolean(statusLine) && !replyCard && !uipiNotice;

  return (
    <div className="ms-bar-shell">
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
            placeholder={
              phase.busy
                ? "执行中：输入纠偏指令，或直接开口..."
                : "向 SkyDuplex 提问，或直接开口说话..."
            }
          />

          {/* 主动作按钮：执行中显示红色 Stop 胶囊，有文本显示靛青渐变发送圆钮 */}
          {phase.busy && !hasText ? (
            <button
              type="button"
              className="ms-bar-stop no-drag"
              onClick={handleAbort}
              title={`停止当前任务 (${settings.abortHotkey})`}
            >
              <MSIcons.StopSquare size={9} color="#ffffff" />
              <span>停止</span>
            </button>
          ) : hasText ? (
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
