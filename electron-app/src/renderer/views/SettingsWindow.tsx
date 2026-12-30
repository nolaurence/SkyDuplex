import React, { useEffect, useRef, useState } from "react";
import {
  App as AntdApp,
  Badge,
  Button,
  ConfigProvider,
  Flex,
  Layout,
  Menu,
  theme,
  Typography,
} from "antd";
import zhCN from "antd/locale/zh_CN";
import {
  ApiOutlined,
  AudioOutlined,
  CheckOutlined,
  CloudDownloadOutlined,
  KeyOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
} from "@ant-design/icons";
import {
  DEFAULT_APP_SETTINGS,
  type AntigravityAuthStatus,
  type AppSettings,
  type LocalModelEntry,
  type LocalModelsResponse,
  type MacOSPermissionsSnapshot,
  type RealtimeProviderId,
  type SidecarDevicePermissions,
  type WindowsElevationStatus,
} from "../../shared/protocol";
import brandLogoUrl from "../assets/logo.png";
import { buildMiniCpmO55WsUrl, REALTIME_PRESETS } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";
import { DiagnosticsPanel } from "./DiagnosticsPanel";
import {
  ExecutionBrainTab,
  GeneralTab,
  KNOWN_MIRROR_IDS,
  LocalModelsTab,
  NAV_META,
  PermissionsTab,
  RealtimeTab,
  type O55TestState,
  type SettingsTab,
} from "./settings";

const { Sider, Content } = Layout;
const { Title, Text } = Typography;

function SettingsWindowInner({ isDark }: { isDark: boolean }) {
  const { message } = AntdApp.useApp();
  const [tab, setTab] = useState<SettingsTab>("realtime");
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_APP_SETTINGS);
  const [saving, setSaving] = useState(false);
  const [o55TestState, setO55TestState] = useState<O55TestState | null>(null);
  const [o55Testing, setO55Testing] = useState(false);

  const [agyStatus, setAgyStatus] = useState<AntigravityAuthStatus | null>(null);
  const [agyLoading, setAgyLoading] = useState(false);
  const [localModels, setLocalModels] = useState<LocalModelsResponse | null>(null);
  const [modelsDirInput, setModelsDirInput] = useState("");
  const [customRepos, setCustomRepos] = useState<Record<string, string>>({});
  const [runtimeBackend, setRuntimeBackend] = useState<"cuda" | "vulkan">("cuda");
  const [runtimeMirrorChoice, setRuntimeMirrorChoice] = useState<string>("auto");
  const [customMirrorInput, setCustomMirrorInput] = useState<string>("");
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState<string | null>(null);
  const [modelNotice, setModelNotice] = useState<string | null>(null);
  const [sidecarStateText, setSidecarStateText] = useState("检测中...");
  const [sidecarRunning, setSidecarRunning] = useState(false);
  const [macPerms, setMacPerms] = useState<MacOSPermissionsSnapshot | null>(null);
  const [sidecarPerms, setSidecarPerms] = useState<SidecarDevicePermissions | null>(null);
  const [windowsElevation, setWindowsElevation] = useState<WindowsElevationStatus | null>(null);
  const [permsLoading, setPermsLoading] = useState(false);
  const [elevating, setElevating] = useState(false);

  const clientRef = useRef<SidecarClient>(new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl));
  const isWindows = windowsElevation
    ? windowsElevation.isWindows
    : typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent);
  const isMacOS = macPerms ? macPerms.isMacOS : typeof navigator !== "undefined" && /Mac/i.test(navigator.userAgent);

  const refreshPermissions = async () => {
    setPermsLoading(true);
    try {
      const [electronP, winElev, backendP] = await Promise.all([
        window.skydiveBridge?.getMacOSPermissions
          ? window.skydiveBridge.getMacOSPermissions().catch(() => null)
          : Promise.resolve(null),
        window.skydiveBridge?.getWindowsElevationStatus
          ? window.skydiveBridge.getWindowsElevationStatus().catch(() => null)
          : Promise.resolve(null),
        clientRef.current.getDevicePermissions().catch(() => null),
      ]);
      if (electronP) setMacPerms(electronP);
      if (winElev) setWindowsElevation(winElev);
      if (backendP) setSidecarPerms(backendP);
    } finally {
      setPermsLoading(false);
    }
  };

  const handleRequestMacPermission = async (kind: "microphone" | "screen" | "accessibility") => {
    if (!window.skydiveBridge?.requestMacOSPermission) return;
    const updated = await window.skydiveBridge.requestMacOSPermission(kind);
    setMacPerms(updated);
    void refreshPermissions();
  };

  const handleRelaunchAsAdmin = async () => {
    if (elevating || !window.skydiveBridge?.relaunchAsAdmin) return;
    setElevating(true);
    try {
      const res = await window.skydiveBridge.relaunchAsAdmin();
      if (!res.ok) {
        if (res.cancelled) {
          void message.warning(res.error || "已取消管理员权限确认");
        } else {
          void message.error(res.error || "以管理员身份重启失败");
        }
      }
    } catch (err) {
      void message.error(`提权重启失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setElevating(false);
    }
  };

  const refreshAntigravity = async (force = false) => {
    setAgyLoading(true);
    try {
      const st = await clientRef.current.getAntigravityStatus(force);
      setAgyStatus(st);
    } catch {
      setAgyStatus(null);
    } finally {
      setAgyLoading(false);
    }
  };

  const syncMirrorUiState = (mirrorRaw?: string) => {
    const val = (mirrorRaw || "auto").trim() || "auto";
    if (KNOWN_MIRROR_IDS.has(val)) {
      setRuntimeMirrorChoice(val);
    } else {
      setRuntimeMirrorChoice("custom");
      setCustomMirrorInput(val);
    }
  };

  const getEffectiveRuntimeMirror = (): string => {
    if (runtimeMirrorChoice === "custom") {
      return customMirrorInput.trim() || "auto";
    }
    return runtimeMirrorChoice || "auto";
  };

  const applyRuntimeMirror = async (mirrorValue: string) => {
    const clean = mirrorValue.trim() || "auto";
    setSettings((p) => ({ ...p, runtimeMirror: clean }));
    if (window.skydiveBridge) {
      await window.skydiveBridge.saveSettings({ runtimeMirror: clean });
    }
    try {
      const res = await clientRef.current.setRuntimeMirror(clean);
      if (res.ok && res.runtime) {
        setLocalModels((prev) => (prev ? { ...prev, runtime: res.runtime } : prev));
      }
    } catch {
      // sidecar may be reconnecting
    }
  };

  const refreshLocalModels = async () => {
    setModelsLoading(true);
    setModelsError(null);
    try {
      const data = await clientRef.current.getLocalModels();
      setLocalModels(data);
      setModelsDirInput(data.modelsRoot);
      if (data.runtime?.githubMirror) {
        syncMirrorUiState(data.runtime.githubMirror);
      }
    } catch (err) {
      setLocalModels(null);
      setModelsError(
        `无法从 Python Sidecar 加载本地模型目录（${err instanceof Error ? err.message : String(err)}）。请确认引擎已启动后点击「刷新」。`
      );
    } finally {
      setModelsLoading(false);
    }
  };

  const applyModelsRoot = async (targetDir: string) => {
    const clean = targetDir.trim();
    if (!clean) return;
    setModelNotice(null);
    setModelsError(null);
    try {
      const res = await clientRef.current.setLocalModelsRoot(clean);
      if (res.ok && res.modelsRoot && res.models && res.hardware) {
        setLocalModels((prev) => ({
          modelsRoot: res.modelsRoot!,
          freeDiskGb: res.freeDiskGb ?? 0,
          hardware: res.hardware!,
          runtime: res.runtime ?? prev?.runtime,
          servingModelId: res.servingModelId ?? null,
          models: res.models!,
        }));
        setModelsDirInput(res.modelsRoot);
        setSettings((p) => ({ ...p, localModelsDir: res.modelsRoot! }));
        if (window.skydiveBridge) {
          await window.skydiveBridge.saveSettings({ localModelsDir: res.modelsRoot });
        }
        setModelNotice(`模型存储目录已切换至：${res.modelsRoot}（当前盘可用空间 ${res.freeDiskGb ?? 0} GB）`);
      } else {
        setModelsError(res.error || "修改模型存储目录失败");
      }
    } catch (err) {
      setModelsError(`修改模型存储目录失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleBrowseModelsDir = async () => {
    const picked = await window.skydiveBridge?.pickDirectory(modelsDirInput || localModels?.modelsRoot);
    if (picked) {
      setModelsDirInput(picked);
      await applyModelsRoot(picked);
    }
  };

  useEffect(() => {
    const client = clientRef.current;
    client.connect();
    const unsubConn = client.onConnectionChange((ok) => {
      setSidecarRunning(ok);
      if (ok) {
        void refreshAntigravity(false);
        void refreshLocalModels();
        void refreshPermissions();
      }
    });
    const unsubWs = client.onMessage((msg) => {
      if (msg.type === "model_download_progress") {
        if (msg.modelId === "__runtime__") {
          setLocalModels((prev) => {
            if (!prev || !prev.runtime) return prev;
            const isDownloading = msg.status === "downloading" || Boolean(msg.downloading);
            const done = msg.status === "installed" && !isDownloading;
            if (done || msg.status === "error" || msg.status === "cancelled") {
              void refreshLocalModels();
            }
            return {
              ...prev,
              runtime: {
                ...prev.runtime,
                status: msg.status === "not_installed" ? "idle" : msg.status,
                target: msg.target ?? prev.runtime.target,
                downloading: isDownloading,
                githubMirror: msg.githubMirror ?? prev.runtime.githubMirror,
                activeMirror: msg.activeMirror ?? prev.runtime.activeMirror,
                speedBps: typeof msg.speedBps === "number" ? msg.speedBps : prev.runtime.speedBps,
                progress: msg.progress,
                downloadedBytes: msg.downloadedBytes,
                totalBytes: msg.totalBytes,
                message: msg.message,
                installed: isDownloading ? false : (msg.installed ?? (done ? true : prev.runtime.installed)),
                hasFullDuplexOmni:
                  typeof msg.hasFullDuplexOmni === "boolean"
                    ? msg.hasFullDuplexOmni
                    : prev.runtime.hasFullDuplexOmni,
                hasLlamaServer:
                  typeof msg.hasLlamaServer === "boolean"
                    ? msg.hasLlamaServer
                    : prev.runtime.hasLlamaServer,
              },
            };
          });
          return;
        }
        const evAny = msg as unknown as Record<string, unknown>;
        if (evAny.eventKind === "serve_loading") {
          setLocalModels((prev) => {
            if (!prev) return prev;
            const nextServe = evAny.serveState as LocalModelEntry["serveState"];
            return {
              ...prev,
              models: prev.models.map((m) =>
                m.id === msg.modelId ? { ...m, serving: true, serveState: nextServe ?? m.serveState } : m
              ),
            };
          });
          return;
        }
        setLocalModels((prev) => {
          if (!prev) return prev;
          const isDl = msg.status === "downloading";
          return {
            ...prev,
            models: prev.models.map((m) =>
              m.id === msg.modelId
                ? {
                    ...m,
                    status: msg.status,
                    downloadedBytes: msg.downloadedBytes,
                    totalBytes: msg.totalBytes,
                    progress: msg.progress,
                    speedBps: msg.speedBps,
                    message: msg.message,
                    installed: isDl ? false : msg.status === "installed" ? true : m.installed,
                  }
                : m
            ),
          };
        });
      }
    });

    const unsubs: Array<() => void> = [unsubConn, unsubWs];
    if (window.skydiveBridge) {
      void window.skydiveBridge.getSettings().then((loaded) => {
        setSettings(loaded);
        syncMirrorUiState(loaded.runtimeMirror);
        client.setBaseUrl(loaded.sidecarUrl);
        void refreshAntigravity(false);
        void refreshLocalModels();
      });
      void window.skydiveBridge.getSidecarStatus().then((st) => {
        if (st) {
          setSidecarRunning(st.running);
          setSidecarStateText(`${st.state} (${st.url}${st.pid ? ` · PID ${st.pid}` : ""})`);
        }
      });
      unsubs.push(
        window.skydiveBridge.onSidecarStatus((st) => {
          setSidecarRunning(st.running);
          setSidecarStateText(`${st.state} (${st.url}${st.pid ? ` · PID ${st.pid}` : ""})`);
        })
      );
      void refreshPermissions();
    }

    const onWindowFocus = () => {
      void refreshPermissions();
    };
    window.addEventListener("focus", onWindowFocus);

    return () => {
      window.removeEventListener("focus", onWindowFocus);
      for (const fn of unsubs) fn();
      client.disconnect();
    };
  }, []);

  const handleSave = async (nextSettings: AppSettings = settings) => {
    setSaving(true);
    try {
      if (window.skydiveBridge) {
        const saved = await window.skydiveBridge.saveSettings(nextSettings);
        setSettings(saved);
      }
      try {
        await fetch(`${nextSettings.sidecarUrl.replace(/\/+$/, "")}/v1/config`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            provider: nextSettings.backendProvider,
            antigravity_model: nextSettings.antigravityModel,
            base_url: nextSettings.vlmEndpoint,
            model: nextSettings.vlmModel,
            api_key: nextSettings.vlmApiKey,
            dpi_mode: nextSettings.dpiMode,
            safety_confirm_enabled: nextSettings.safetyConfirmEnabled,
            virtual_cursor: nextSettings.virtualCursor,
            screenshot_mode: nextSettings.screenshotMode,
            ops_group_enabled: nextSettings.opsGroupEnabled,
            planner_prewarm_enabled: nextSettings.plannerPrewarmEnabled,
          }),
        });
      } catch {
        // sidecar may be starting
      }
      void message.success("配置已保存并立即生效");
    } finally {
      setSaving(false);
    }
  };

  const handleTestMiniCpmO55 = async () => {
    const key = settings.realtimeApiKey.trim().replace(/^Bearer\s+/i, "");
    if (!key) {
      setO55TestState({ tone: "error", text: "请先输入 API Key。" });
      return;
    }
    if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/.test(key)) {
      setO55TestState({ tone: "error", text: "API Key 包含无效字符（请去除空格或换行）。" });
      return;
    }
    let wsUrl: string;
    try {
      const mode = settings.sendScreenFramesToRealtime ? "omni" : "audio";
      wsUrl = buildMiniCpmO55WsUrl(
        settings.realtimeEndpoint || REALTIME_PRESETS.minicpm_o_5_5.endpoint,
        settings.realtimeModel || REALTIME_PRESETS.minicpm_o_5_5.defaultModel,
        mode
      );
    } catch (err) {
      setO55TestState({ tone: "error", text: `Base URL 格式无效：${String(err)}` });
      return;
    }

    setO55Testing(true);
    setO55TestState({ tone: "info", text: `正在握手测试 ${wsUrl} ...` });
    const startedAt = Date.now();

    await new Promise<void>((resolve) => {
      let settled = false;
      let opened = false;
      const ws = new WebSocket(wsUrl, ["map.realtime", `map-api-key.${key}`]);
      const finish = (tone: "success" | "error", text: string) => {
        if (settled) return;
        settled = true;
        window.clearTimeout(timer);
        try {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: "session.close" }));
          }
          ws.close(1000, "test_done");
        } catch {
          // ignore
        }
        setO55TestState({ tone, text });
        setO55Testing(false);
        resolve();
      };

      const timer = window.setTimeout(() => {
        finish("error", "连接超时（15s），请检查网络、Base URL 或服务状态。");
      }, 15000);

      ws.onopen = () => {
        opened = true;
        ws.send(
          JSON.stringify({
            type: "session.init",
            payload: {
              fc_duplex: true,
              system: { segments: [{ kind: "text", text: "你是一个语音助手。" }] },
              generate_audio: false,
            },
          })
        );
      };

      ws.onmessage = (ev) => {
        try {
          const data = JSON.parse(String(ev.data)) as Record<string, unknown>;
          if (data.type === "session.created") {
            const ms = Date.now() - startedAt;
            finish(
              "success",
              `连通成功（${ms}ms · session_id=${String(data.session_id || "-")}），点击右上角「保存并生效」即可开麦对话。`
            );
          } else if (data.type === "error") {
            const errObj = data.error as { code?: string; message?: string } | undefined;
            const code = String(errObj?.code || data.code || "error");
            const msg = String(errObj?.message || data.message || "");
            finish("error", `服务端返回错误 (${code})${msg ? `：${msg}` : ""}`);
          }
        } catch {
          // ignore
        }
      };

      ws.onerror = () => {
        finish(
          "error",
          opened
            ? "连接意外中断，请重试。"
            : "WebSocket 握手失败：请检查 Base URL、API Key 权限或账户积分余额（401/402/403）。"
        );
      };

      ws.onclose = (ev) => {
        if (!settled) {
          finish(
            "error",
            !opened && ev.code === 1006
              ? "握手被拒绝（1006）：请确认 API Key 有效且账户积分充足。"
              : `连接已关闭（code=${ev.code}）。`
          );
        }
      };
    });
  };

  const handleAgyLogin = async (methodId = "oauth-personal") => {
    setAgyLoading(true);
    try {
      const res = await clientRef.current.startAntigravityLogin(methodId);
      setAgyStatus(res.status);
      if (res.loginUrl) {
        void window.skydiveBridge?.openExternalUrl(res.loginUrl);
      }
      const poll = window.setInterval(async () => {
        try {
          const st = await clientRef.current.getAntigravityStatus(true);
          setAgyStatus(st);
          if (st.loggedIn || !st.loginInProgress) {
            window.clearInterval(poll);
          }
        } catch {
          window.clearInterval(poll);
        }
      }, 2500);
      window.setTimeout(() => window.clearInterval(poll), 120000);
    } finally {
      setAgyLoading(false);
    }
  };

  const handleAgyLogout = async () => {
    setAgyLoading(true);
    try {
      const res = await clientRef.current.logoutAntigravity();
      setAgyStatus(res.status);
    } finally {
      setAgyLoading(false);
    }
  };

  const handleRealtimePresetChange = (id: RealtimeProviderId) => {
    const preset = REALTIME_PRESETS[id];
    setO55TestState(null);
    setSettings((prev) => ({
      ...prev,
      realtimeProvider: id,
      realtimeEndpoint: preset.endpoint,
      realtimeModel: preset.defaultModel,
    }));
  };

  const handleImportLocalGguf = async (modelId: string, modelDir: string) => {
    setModelNotice(null);
    setModelsError(null);
    const files = await window.skydiveBridge?.pickGgufFiles(modelDir || localModels?.modelsRoot);
    if (!files || files.length === 0) return;
    try {
      const res = await clientRef.current.importLocalGguf(modelId, files);
      if (res.ok) {
        setModelNotice(`已导入 ${res.imported?.length || files.length} 个本地 GGUF 文件到 ${res.localDir}`);
        void refreshLocalModels();
      } else {
        setModelsError(res.error || "导入本地 GGUF 文件失败");
      }
    } catch (err) {
      setModelsError(`导入本地 GGUF 文件失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleServeLocalModel = async (model: LocalModelEntry) => {
    setModelNotice(null);
    setModelsError(null);
    const res = await clientRef.current.serveLocalModel(model.id);
    if (res.ok && res.serveUrl) {
      const isFullDuplex = (res.role || model.role) === "full_duplex_voice";
      let next: AppSettings;
      if (isFullDuplex) {
        const wsBase = settings.sidecarUrl.replace(/\/+$/, "").replace(/^http/i, "ws");
        const bridgeUrl = `${wsBase}${res.bridgeWsPath || "/v1/local-omni/ws"}`;
        next = {
          ...settings,
          realtimeProvider: "local_omni",
          activeLocalModelId: model.id,
          localOmniEndpoint: bridgeUrl,
        };
        setModelNotice(
          `全双工引擎 llama-omni-server 已启动（${res.serveUrl}），语音前台已绑定本地桥接 ${bridgeUrl}，正在加载显存...`
        );
      } else {
        const openaiBase = res.openaiBaseUrl || `${res.serveUrl.replace(/\/+$/, "")}/v1`;
        next = {
          ...settings,
          backendProvider: "openai_compat",
          vlmEndpoint: openaiBase,
          vlmModel: model.id,
          activeLocalModelId: model.id,
          realtimeProvider:
            settings.realtimeProvider === "local_omni" ? "local_asr_fallback" : settings.realtimeProvider,
        };
        setModelNotice(
          `本地 VLM 引擎 llama-server 已启动（${openaiBase}），已自动设为 System 2 执行大脑，正在加载显存...`
        );
      }
      setSettings(next);
      await handleSave(next);
      void refreshLocalModels();

      const poll = window.setInterval(async () => {
        try {
          const data = await clientRef.current.getLocalModels();
          setLocalModels(data);
          const cur = data.models.find((item) => item.id === model.id);
          const st = cur?.serveState?.status;
          if (!cur?.serving || st === "ready" || st === "error") {
            window.clearInterval(poll);
            if (st === "ready") {
              setModelNotice(
                isFullDuplex
                  ? `全双工模型 ${cur?.name} 已就绪（${cur?.serveState?.device || "llama.cpp-omni"}，耗时 ${cur?.serveState?.elapsedSec ?? 0}s），可在悬浮条直接开麦对话！`
                  : `本地 VLM ${cur?.name} 已就绪（${res.openaiBaseUrl || `${res.serveUrl}/v1`}，耗时 ${cur?.serveState?.elapsedSec ?? 0}s）！`
              );
            } else if (st === "error") {
              setModelsError(`本地模型加载失败：${cur?.serveState?.error || "请检查显存或驱动"}`);
            }
          } else if (cur?.serveState) {
            const pct = Math.round((cur.serveState.progress ?? 0) * 100);
            const stage = cur.serveState.stage || "正在加载显存...";
            const elapsed = cur.serveState.elapsedSec != null ? ` · 已耗时 ${cur.serveState.elapsedSec}s` : "";
            setModelNotice(`${cur.name} 加载中（${pct}%）：${stage}${elapsed}`);
          }
        } catch {
          window.clearInterval(poll);
        }
      }, 800);
      window.setTimeout(() => window.clearInterval(poll), 180000);
    } else {
      setModelsError(res.error || "启动本地服务失败");
      void refreshLocalModels();
    }
  };

  const handleDownloadRuntime = async (backend: "cuda" | "vulkan", target: "llama_omni" | "llama_cpp") => {
    setModelsError(null);
    await clientRef.current.downloadLocalRuntime(backend, target, getEffectiveRuntimeMirror());
    void refreshLocalModels();
  };

  const handleDownloadLocalModel = async (modelId: string, customRepo?: string) => {
    setModelsError(null);
    const r = await clientRef.current.downloadLocalModel(modelId, settings.localModelSource, customRepo);
    if (r && r.ok === false && r.error) setModelsError(r.error);
  };

  const activeMeta = NAV_META[tab];
  const headerSubtitle =
    tab === "permissions"
      ? isMacOS
        ? "实时校验 macOS 屏幕录制、辅助功能与麦克风授权状态"
        : "查看 Windows 管理员权限状态与 UIPI 提权重启"
      : activeMeta.subtitle;

  const siderBg = isDark ? "#141720" : "#f7f9fc";
  const borderCol = isDark ? "rgba(255, 255, 255, 0.08)" : "#e8edf5";

  const sidecarPermObj = sidecarPerms?.permissions;
  const screenGranted =
    typeof sidecarPermObj?.screen_recording === "boolean"
      ? sidecarPermObj.screen_recording
      : macPerms?.screen === "granted";
  const accessibilityGranted =
    typeof sidecarPermObj?.accessibility === "boolean"
      ? sidecarPermObj.accessibility
      : Boolean(macPerms?.accessibility);
  const micGranted = macPerms ? macPerms.microphone === "granted" : true;
  const missingMacPermsCount = isMacOS
    ? Number(!screenGranted) + Number(!accessibilityGranted) + Number(!micGranted)
    : 0;

  return (
    <Layout style={{ width: "100%", height: "100%", overflow: "hidden" }}>
      <Sider
        width={216}
        style={{
          background: siderBg,
          borderRight: `1px solid ${borderCol}`,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
          {/* macOS 交通灯拖拽区 */}
          <div className="drag-region" style={{ height: 34, flexShrink: 0 }} />

          {/* 品牌区 */}
          <Flex align="center" gap={10} className="drag-region" style={{ padding: "2px 16px 14px 16px" }}>
            <img
              src={brandLogoUrl}
              alt="SkyDuplex"
              style={{ width: 28, height: 28, borderRadius: 6, flexShrink: 0, display: "block" }}
            />
            <div style={{ minWidth: 0 }}>
              <div style={{ fontSize: 14, fontWeight: 600, lineHeight: 1.25 }}>SkyDuplex</div>
              <Text type="secondary" style={{ fontSize: 11.5 }}>
                全双工桌面智能体
              </Text>
            </div>
          </Flex>

          {/* Ant Design 侧边导航菜单 */}
          <div style={{ flex: 1, padding: "0 8px", overflowY: "auto" }}>
            <Menu
              mode="inline"
              selectedKeys={[tab]}
              onClick={({ key }) => setTab(key as SettingsTab)}
              style={{
                background: "transparent",
                borderInlineEnd: "none",
              }}
              items={[
                { key: "realtime", icon: <AudioOutlined />, label: "实时语音前台" },
                { key: "antigravity", icon: <KeyOutlined />, label: "执行大脑 (VLM)" },
                { key: "local_models", icon: <CloudDownloadOutlined />, label: "本地模型 (GGUF)" },
                { key: "diagnostics", icon: <ApiOutlined />, label: "诊断与扩展" },
                ...(isMacOS || isWindows
                  ? [
                      {
                        key: "permissions",
                        icon: <SafetyCertificateOutlined />,
                        label: (
                          <Flex align="center" justify="space-between" style={{ width: "100%" }}>
                            <span>系统权限</span>
                            {missingMacPermsCount > 0 && <Badge count={missingMacPermsCount} size="small" />}
                          </Flex>
                        ),
                      },
                    ]
                  : []),
                { key: "general", icon: <SettingOutlined />, label: "常规与快捷键" },
              ]}
            />
          </div>

          {/* 底部极简状态栏 */}
          <div
            style={{
              padding: "12px 16px",
              borderTop: `1px solid ${borderCol}`,
            }}
          >
            <Badge
              status={sidecarRunning ? "success" : "processing"}
              text={
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {sidecarRunning ? "Sidecar 引擎已连接" : "Sidecar 引擎重连中"}
                </Text>
              }
            />
          </div>
        </div>
      </Sider>

      <Layout style={{ minWidth: 0, overflow: "hidden" }}>
        {/* 顶部统一标题栏 + 唯一主保存按钮 */}
        <header
          className="drag-region"
          style={{
            height: 62,
            padding: isWindows ? "0 148px 0 24px" : "0 24px",
            borderBottom: `1px solid ${borderCol}`,
            background: isDark ? "#171b24" : "#ffffff",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexShrink: 0,
            gap: 12,
          }}
        >
          <div style={{ minWidth: 0 }}>
            <Title level={5} style={{ margin: 0, lineHeight: 1.3 }}>
              {activeMeta.label}
            </Title>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {headerSubtitle}
            </Text>
          </div>
          <div className="no-drag">
            <Button
              type="primary"
              icon={<CheckOutlined />}
              loading={saving}
              onClick={() => void handleSave()}
            >
              保存并生效
            </Button>
          </div>
        </header>

        <Content
          className="antd-settings-scroll"
          style={{
            padding: "20px 24px 32px 24px",
            overflowY: "auto",
          }}
        >
          <div style={{ maxWidth: 740, margin: "0 auto", display: "flex", flexDirection: "column", gap: 16 }}>
            {tab === "realtime" && (
              <RealtimeTab
                settings={settings}
                o55TestState={o55TestState}
                o55Testing={o55Testing}
                onUpdateSettings={setSettings}
                onPresetChange={handleRealtimePresetChange}
                onClearO55TestState={() => setO55TestState(null)}
                onTestMiniCpmO55={() => void handleTestMiniCpmO55()}
              />
            )}

            {tab === "antigravity" && (
              <ExecutionBrainTab
                settings={settings}
                agyStatus={agyStatus}
                agyLoading={agyLoading}
                onUpdateSettings={setSettings}
                onRefreshAntigravity={(force) => void refreshAntigravity(force)}
                onAgyLogin={(methodId) => void handleAgyLogin(methodId)}
                onAgyLogout={() => void handleAgyLogout()}
              />
            )}

            {tab === "local_models" && (
              <LocalModelsTab
                settings={settings}
                localModels={localModels}
                modelsDirInput={modelsDirInput}
                customRepos={customRepos}
                runtimeBackend={runtimeBackend}
                runtimeMirrorChoice={runtimeMirrorChoice}
                customMirrorInput={customMirrorInput}
                modelsLoading={modelsLoading}
                modelsError={modelsError}
                modelNotice={modelNotice}
                onUpdateSettings={setSettings}
                onModelsDirInputChange={setModelsDirInput}
                onBrowseModelsDir={() => void handleBrowseModelsDir()}
                onApplyModelsRoot={(dir) => void applyModelsRoot(dir)}
                onCustomRepoChange={(modelId, val) =>
                  setCustomRepos((prev) => ({ ...prev, [modelId]: val }))
                }
                onRuntimeBackendChange={setRuntimeBackend}
                onRuntimeMirrorChoiceChange={setRuntimeMirrorChoice}
                onCustomMirrorInputChange={setCustomMirrorInput}
                onApplyRuntimeMirror={(mirror) => void applyRuntimeMirror(mirror)}
                onDownloadRuntime={(backend, target) => void handleDownloadRuntime(backend, target)}
                onCancelRuntimeDownload={() => void clientRef.current.cancelLocalRuntimeDownload()}
                onRefreshLocalModels={() => void refreshLocalModels()}
                onDownloadLocalModel={(modelId, customRepo) =>
                  void handleDownloadLocalModel(modelId, customRepo)
                }
                onImportLocalGguf={(modelId, modelDir) => void handleImportLocalGguf(modelId, modelDir)}
                onCancelModelDownload={(modelId) => void clientRef.current.cancelLocalModelDownload(modelId)}
                onServeLocalModel={(model) => void handleServeLocalModel(model)}
                onStopLocalModelServer={async () => {
                  await clientRef.current.stopLocalModelServer();
                  void refreshLocalModels();
                }}
                onDeleteLocalModel={async (modelId) => {
                  await clientRef.current.deleteLocalModel(modelId);
                  void refreshLocalModels();
                }}
              />
            )}

            {tab === "diagnostics" && <DiagnosticsPanel client={clientRef.current} />}

            {tab === "permissions" && (
              <PermissionsTab
                isMacOS={isMacOS}
                isWindows={isWindows}
                macPerms={macPerms}
                sidecarPerms={sidecarPerms}
                windowsElevation={windowsElevation}
                permsLoading={permsLoading}
                elevating={elevating}
                screenGranted={screenGranted}
                accessibilityGranted={accessibilityGranted}
                micGranted={micGranted}
                missingMacPermsCount={missingMacPermsCount}
                onRefreshPermissions={() => void refreshPermissions()}
                onRequestMacPermission={(kind) => void handleRequestMacPermission(kind)}
                onRelaunchAsAdmin={() => void handleRelaunchAsAdmin()}
              />
            )}

            {tab === "general" && (
              <GeneralTab
                settings={settings}
                sidecarStateText={sidecarStateText}
                isWindows={isWindows}
                windowsElevation={windowsElevation}
                elevating={elevating}
                onUpdateSettings={setSettings}
                onRelaunchAsAdmin={() => void handleRelaunchAsAdmin()}
              />
            )}
          </div>
        </Content>
      </Layout>
    </Layout>
  );
}

export function SettingsWindow({ isDark }: { isDark: boolean }) {
  return (
    <ConfigProvider
      locale={zhCN}
      theme={{
        algorithm: isDark ? theme.darkAlgorithm : theme.defaultAlgorithm,
        token: {
          colorPrimary: isDark ? "#6366f1" : "#4f46e5",
          borderRadius: 8,
          borderRadiusLG: 12,
          controlHeight: 34,
          colorBgLayout: isDark ? "#11141c" : "#f5f7fa",
          colorBgContainer: isDark ? "#1a1f2b" : "#ffffff",
          colorBorderSecondary: isDark ? "rgba(255, 255, 255, 0.08)" : "#e8edf5",
          fontFamily:
            '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI Variable", "Microsoft YaHei UI", sans-serif',
        },
        components: {
          Menu: {
            itemHeight: 38,
            itemBorderRadius: 8,
            itemMarginInline: 4,
            itemMarginBlock: 3,
          },
          Card: {
            headerHeight: 46,
            bodyPadding: 18,
          },
        },
      }}
    >
      <AntdApp style={{ width: "100%", height: "100%" }}>
        <SettingsWindowInner isDark={isDark} />
      </AntdApp>
    </ConfigProvider>
  );
}
