import React, { useEffect, useRef, useState } from "react";
import {
  Badge,
  Button,
  Caption1,
  Input,
  Tooltip,
  tokens,
} from "@fluentui/react-components";
import {
  MicOffRegular,
  MicRegular,
  SendRegular,
  SettingsRegular,
  SparkleRegular,
  StopRegular,
} from "@fluentui/react-icons";
import {
  DEFAULT_APP_SETTINGS,
  type AppSettings,
  type EngineState,
  type SidecarToClientMessage,
} from "../../shared/protocol";
import { RealtimeVoiceManager } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";

const STATE_LABELS: Record<EngineState, { text: string; color: "informative" | "success" | "warning" | "danger" | "subtle" }> = {
  idle: { text: "空闲", color: "subtle" },
  listening: { text: "聆听中", color: "success" },
  planning: { text: "规划中", color: "informative" },
  acting: { text: "执行中", color: "informative" },
  waiting_confirm: { text: "待确认", color: "warning" },
  error: { text: "异常", color: "danger" },
};

export function FloatingBar({ isDark }: { isDark: boolean }) {
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_APP_SETTINGS);
  const [sidecarConnected, setSidecarConnected] = useState(false);
  const [engineState, setEngineState] = useState<EngineState>("idle");
  const [summary, setSummary] = useState("正在连接 Python 桌面引擎...");
  const [activeApp, setActiveApp] = useState<string | null>(null);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [inputText, setInputText] = useState("");
  const [voiceActive, setVoiceActive] = useState(false);
  const [voiceNote, setVoiceNote] = useState("AEC 语音待命");
  const [micLevel, setMicLevel] = useState(0);

  const sidecarRef = useRef<SidecarClient | null>(null);
  const realtimeRef = useRef<RealtimeVoiceManager | null>(null);
  const settingsRef = useRef<AppSettings>(DEFAULT_APP_SETTINGS);
  const activeTaskIdRef = useRef<string | null>(null);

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
      frameStreamEnabled: cfg.sendScreenFramesToRealtime && voiceActive,
      frameFps: cfg.frameFps,
    });
  };

  useEffect(() => {
    const client = new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl);
    sidecarRef.current = client;

    const rtManager = new RealtimeVoiceManager(DEFAULT_APP_SETTINGS, {
      onDispatchIntent: (intent, mode) => {
        const tid = client.sendUserIntent(intent, mode);
        setActiveTaskId(tid);
        window.skydiveBridge?.broadcastCaption({ role: "user", text: intent });
        return tid;
      },
      onSteerTask: (taskId, feedback) => {
        client.sendSteer(taskId || activeTaskIdRef.current || "", feedback);
        window.skydiveBridge?.broadcastCaption({ role: "user", text: `纠偏：${feedback}` });
      },
      onAbortTask: (reason) => {
        client.sendAbort(reason, activeTaskIdRef.current || undefined);
      },
      onConfirmDecision: (confirmId, approved) => {
        client.sendConfirmResponse(confirmId, approved);
        void window.skydiveBridge?.submitConfirmDecision(confirmId, approved);
      },
      onTranscript: (role, text) => {
        window.skydiveBridge?.broadcastCaption({ role, text });
        if (text.trim()) {
          setVoiceNote(role === "assistant" ? `AI：${text.trim()}` : `你：${text.trim()}`);
        }
      },
      onMicLevel: (lvl) => setMicLevel(lvl),
      onConnectionState: (st, detail) => {
        setVoiceActive(st === "connected" || st === "connecting");
        setVoiceNote(detail || st);
        if (st === "error" && detail) {
          setSummary(detail);
        }
        if (st === "connected") {
          setEngineState((prev) => (prev === "idle" ? "listening" : prev));
          client.send({
            type: "session_config",
            frameStreamEnabled: settingsRef.current.sendScreenFramesToRealtime,
            frameFps: settingsRef.current.frameFps,
          });
        } else if (st === "disconnected") {
          client.send({ type: "session_config", frameStreamEnabled: false });
        }
      },
    });
    realtimeRef.current = rtManager;

    const unsubConn = client.onConnectionChange((ok) => {
      setSidecarConnected(ok);
      if (ok) {
        setSummary("Python Sidecar 已连接，可语音或输入指令");
        syncConfigToSidecar(settingsRef.current);
      } else {
        setSummary("正在重连 Python Sidecar...");
      }
    });

    const unsubMsg = client.onMessage((msg: SidecarToClientMessage) => {
      if (msg.type === "status") {
        setEngineState(msg.state);
        setSummary(msg.summary);
        setActiveApp(msg.activeApp || null);
        if (msg.taskId !== undefined) setActiveTaskId(msg.taskId || null);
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
        window.skydiveBridge?.broadcastCaption({ role: "status", text: msg.message });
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
      for (const fn of unsubs) fn();
      rtManager.stop();
      client.disconnect();
    };
  }, []);

  const handleToggleVoice = () => {
    const rt = realtimeRef.current;
    if (!rt) return;
    if (rt.isActive) {
      rt.stop();
    } else {
      void rt.start();
    }
  };

  const handleSubmitText = (e?: React.FormEvent) => {
    e?.preventDefault();
    const text = inputText.trim();
    if (!text || !sidecarRef.current) return;
    setInputText("");
    if (activeTaskId && (engineState === "planning" || engineState === "acting")) {
      sidecarRef.current.sendSteer(activeTaskId, text);
      window.skydiveBridge?.broadcastCaption({ role: "user", text: `纠偏：${text}` });
    } else {
      const tid = sidecarRef.current.sendUserIntent(text, "auto");
      setActiveTaskId(tid);
      window.skydiveBridge?.broadcastCaption({ role: "user", text });
    }
  };

  const handleAbort = () => {
    sidecarRef.current?.sendAbort("toolbar_abort", activeTaskId || undefined);
    setActiveTaskId(null);
  };

  const badgeInfo = STATE_LABELS[engineState] || STATE_LABELS.idle;
  const isBusy = engineState === "planning" || engineState === "acting" || engineState === "waiting_confirm";

  // 悬浮窗使用 Windows 11 原生 DWM Mica 材质：外层背景完全透明，仅保留极轻的层级着色
  const subtleTint = isDark ? "rgba(255, 255, 255, 0.025)" : "rgba(255, 255, 255, 0.28)";

  return (
    <div
      style={{
        height: "100%",
        width: "100%",
        background: subtleTint,
        padding: "10px 14px 12px 14px",
        display: "flex",
        flexDirection: "column",
        justifyContent: "space-between",
        gap: 8,
        boxSizing: "border-box",
      }}
    >
      {/* 顶部拖拽状态栏 */}
      <div
        className="drag-region"
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 8,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
          <SparkleRegular style={{ color: tokens.colorBrandForeground1, fontSize: 16 }} />
          <Caption1 style={{ fontWeight: 600 }}>MiniSkydive</Caption1>
          <Badge appearance="tint" color={badgeInfo.color} size="small">
            {badgeInfo.text}
          </Badge>
          <Badge
            appearance="outline"
            color={sidecarConnected ? "success" : "danger"}
            size="small"
          >
            {sidecarConnected ? "引擎已连" : "未连接"}
          </Badge>
          {activeApp && (
            <Caption1 style={{ color: tokens.colorNeutralForeground3, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              · {activeApp}
            </Caption1>
          )}
        </div>
        <Caption1
          style={{
            color: tokens.colorNeutralForeground3,
            maxWidth: 260,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {voiceActive ? voiceNote : summary}
        </Caption1>
      </div>

      {/* 主交互控制行 */}
      <form
        onSubmit={handleSubmitText}
        className="no-drag"
        style={{ display: "flex", alignItems: "center", gap: 8 }}
      >
        <Tooltip content={voiceActive ? "关闭实时全双工语音" : `开启 AEC 全双工语音 (${settings.wakeHotkey})`} relationship="label">
          <Button
            appearance={voiceActive ? "primary" : "secondary"}
            icon={voiceActive ? <MicRegular /> : <MicOffRegular />}
            onClick={handleToggleVoice}
          >
            {voiceActive ? "聆听" : "语音"}
          </Button>
        </Tooltip>

        {/* 实时 AEC 音量动态条 */}
        {voiceActive && (
          <div
            style={{
              width: 28,
              height: 28,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              gap: 2,
            }}
          >
            {[0.5, 1.0, 0.7].map((mult, idx) => (
              <div
                key={idx}
                style={{
                  width: 4,
                  height: Math.max(5, Math.min(24, Math.round(6 + micLevel * 20 * mult))),
                  borderRadius: 2,
                  background: tokens.colorBrandBackground,
                  transition: "height 80ms linear",
                }}
              />
            ))}
          </div>
        )}

        <Input
          style={{ flex: 1 }}
          value={inputText}
          onChange={(_ev, data) => setInputText(data.value)}
          placeholder={
            isBusy
              ? "任务执行中：输入纠偏指令（如“不对，点左边那个”）..."
              : "说出或输入桌面指令（如“往下滚动”或“打开设置”）..."
          }
        />

        <Tooltip content={isBusy ? "发送中途纠偏 (steer)" : "发送任务指令"} relationship="label">
          <Button type="submit" appearance="primary" icon={<SendRegular />} disabled={!inputText.trim() || !sidecarConnected} />
        </Tooltip>

        <Tooltip content={`立即急停 (${settings.abortHotkey})`} relationship="label">
          <Button
            appearance={isBusy ? "primary" : "subtle"}
            style={isBusy ? { background: tokens.colorPaletteRedBackground3 } : undefined}
            icon={<StopRegular />}
            onClick={handleAbort}
          />
        </Tooltip>

        <Tooltip content="设置（Antigravity 登录 / Realtime API / 本地模型下载）" relationship="label">
          <Button
            appearance="subtle"
            icon={<SettingsRegular />}
            onClick={() => void window.skydiveBridge?.openSettingsWindow()}
          />
        </Tooltip>
      </form>
    </div>
  );
}
