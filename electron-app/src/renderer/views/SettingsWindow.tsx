import React, { useEffect, useRef, useState } from "react";
import {
  Alert,
  App as AntdApp,
  Badge,
  Button,
  Card,
  Col,
  ConfigProvider,
  Divider,
  Flex,
  Form,
  Input,
  Layout,
  Menu,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Tag,
  theme,
  Typography,
} from "antd";
import zhCN from "antd/locale/zh_CN";
import {
  ApiOutlined,
  AudioOutlined,
  CheckCircleOutlined,
  CheckOutlined,
  CloudDownloadOutlined,
  DeleteOutlined,
  DesktopOutlined,
  ExclamationCircleOutlined,
  ExportOutlined,
  FolderOpenOutlined,
  FolderOutlined,
  KeyOutlined,
  LoginOutlined,
  LogoutOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
  StopOutlined,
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
} from "../../shared/protocol";
import brandLogoUrl from "../assets/logo.png";
import { buildMiniCpmO55WsUrl, REALTIME_PRESETS } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";
import { DiagnosticsPanel } from "./DiagnosticsPanel";

const { Sider, Content } = Layout;
const { Title, Text } = Typography;

type SettingsTab = "realtime" | "antigravity" | "local_models" | "diagnostics" | "permissions" | "general";

const NAV_META: Record<SettingsTab, { label: string; subtitle: string }> = {
  realtime: {
    label: "实时语音前台",
    subtitle: "配置 MiniCPM-o 5.5 或其他全双工实时语音服务",
  },
  antigravity: {
    label: "执行大脑 (VLM)",
    subtitle: "配置后台视觉推理模型、按需截屏与 Antigravity ACP 账号",
  },
  local_models: {
    label: "本地模型 (GGUF)",
    subtitle: "管理零 PyTorch 本地推理引擎与量化模型下载（含 MiniCPM-o 5.5）",
  },
  diagnostics: {
    label: "诊断与扩展",
    subtitle: "分段延迟遥测、AgentBus 事件总线、SQLite 记忆与 MCP / Coding Agent",
  },
  permissions: {
    label: "系统权限",
    subtitle: "实时校验 macOS 屏幕录制、辅助功能与麦克风授权状态",
  },
  general: {
    label: "常规与快捷键",
    subtitle: "Sidecar 状态、坐标适配、安全确认与全局热键",
  },
};

const RUNTIME_MIRROR_PRESETS: Array<{ value: string; label: string }> = [
  { value: "auto", label: "自动国内加速镜像（推荐 · 失败自动回退）" },
  { value: "https://cdn.gh-proxy.com/", label: "cdn.gh-proxy.com（国内高速）" },
  { value: "https://cdn.gh-proxy.org/", label: "cdn.gh-proxy.org" },
  { value: "https://hk.gh-proxy.org/", label: "hk.gh-proxy.org（香港节点）" },
  { value: "https://edgeone.gh-proxy.org/", label: "edgeone.gh-proxy.org" },
  { value: "direct", label: "GitHub 官方直连" },
  { value: "custom", label: "自定义镜像前缀..." },
];

const KNOWN_MIRROR_IDS = new Set(
  RUNTIME_MIRROR_PRESETS.filter((p) => p.value !== "custom").map((p) => p.value)
);

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(idx >= 2 ? 2 : 0)} ${units[idx]}`;
}

function SettingsWindowInner({ isDark }: { isDark: boolean }) {
  const { message } = AntdApp.useApp();
  const [tab, setTab] = useState<SettingsTab>("realtime");
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_APP_SETTINGS);
  const [saving, setSaving] = useState(false);
  const [o55TestState, setO55TestState] = useState<{
    tone: "info" | "success" | "error";
    text: string;
  } | null>(null);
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
  const [permsLoading, setPermsLoading] = useState(false);

  const clientRef = useRef<SidecarClient>(new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl));
  const isWindows = typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent);
  const isMacOS = macPerms ? macPerms.isMacOS : typeof navigator !== "undefined" && /Mac/i.test(navigator.userAgent);

  const refreshPermissions = async () => {
    setPermsLoading(true);
    try {
      const [electronP, backendP] = await Promise.all([
        window.skydiveBridge?.getMacOSPermissions ? window.skydiveBridge.getMacOSPermissions().catch(() => null) : Promise.resolve(null),
        clientRef.current.getDevicePermissions().catch(() => null),
      ]);
      if (electronP) setMacPerms(electronP);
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
                m.id === msg.modelId
                  ? { ...m, serving: true, serveState: nextServe ?? m.serveState }
                  : m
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

  const activeMeta = NAV_META[tab];
  const activePreset = REALTIME_PRESETS[settings.realtimeProvider] || REALTIME_PRESETS.minicpm_o_5_5;

  let o55PreviewUrl = "";
  if (settings.realtimeProvider === "minicpm_o_5_5") {
    try {
      o55PreviewUrl = buildMiniCpmO55WsUrl(
        settings.realtimeEndpoint || activePreset.endpoint,
        settings.realtimeModel || activePreset.defaultModel,
        settings.sendScreenFramesToRealtime ? "omni" : "audio"
      );
    } catch {
      o55PreviewUrl = "Base URL 格式无效";
    }
  }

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
                ...(isMacOS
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

          {/* 底部极简状态栏（不再放置重复保存按钮） */}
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
              {activeMeta.subtitle}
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
            {/* ==================== TAB 1: 实时语音前台 ==================== */}
            {tab === "realtime" && (
              <Card
                variant="outlined"
                title="全双工语音服务"
                extra={
                  settings.realtimeProvider === "minicpm_o_5_5" ? (
                    <Tag color="blue" style={{ marginInlineEnd: 0 }}>
                      FC 双工 · 原生工具调用
                    </Tag>
                  ) : null
                }
              >
                <Form layout="vertical" requiredMark={false}>
                  <Form.Item
                    label="语音前台服务商"
                    extra={activePreset.note}
                    style={{ marginBottom: 16 }}
                  >
                    <Select
                      value={settings.realtimeProvider}
                      onChange={(val) => handleRealtimePresetChange(val as RealtimeProviderId)}
                      options={(Object.keys(REALTIME_PRESETS) as RealtimeProviderId[]).map((pid) => ({
                        value: pid,
                        label: REALTIME_PRESETS[pid].label,
                      }))}
                    />
                  </Form.Item>

                  {settings.realtimeProvider === "minicpm_o_5_5" ? (
                    <>
                      <Form.Item
                        label="Base URL"
                        extra={
                          <Text type="secondary" style={{ fontSize: 12 }} className="ms-mono">
                            实时地址：{o55PreviewUrl}
                          </Text>
                        }
                        style={{ marginBottom: 16 }}
                      >
                        <Space.Compact style={{ width: "100%" }}>
                          <Input
                            className="ms-mono"
                            value={settings.realtimeEndpoint}
                            onChange={(e) => {
                              setO55TestState(null);
                              setSettings((p) => ({ ...p, realtimeEndpoint: e.target.value }));
                            }}
                            placeholder="https://api.modelbest.cn/v1"
                          />
                          <Button
                            onClick={() =>
                              setSettings((p) => ({ ...p, realtimeEndpoint: "https://api.modelbest.cn/v1" }))
                            }
                          >
                            国内站
                          </Button>
                          <Button
                            onClick={() =>
                              setSettings((p) => ({ ...p, realtimeEndpoint: "https://api.modelbest.ai/v1" }))
                            }
                          >
                            国际站
                          </Button>
                        </Space.Compact>
                      </Form.Item>

                      <Row gutter={12}>
                        <Col span={16}>
                          <Form.Item label="API Key" style={{ marginBottom: 14 }}>
                            <Input.Password
                              className="ms-mono"
                              value={settings.realtimeApiKey}
                              onChange={(e) => {
                                setO55TestState(null);
                                setSettings((p) => ({ ...p, realtimeApiKey: e.target.value }));
                              }}
                              placeholder="粘贴 ModelBest API Key"
                            />
                          </Form.Item>
                        </Col>
                        <Col span={8}>
                          <Form.Item label="模型 ID" style={{ marginBottom: 14 }}>
                            <Input
                              className="ms-mono"
                              value={settings.realtimeModel}
                              onChange={(e) => setSettings((p) => ({ ...p, realtimeModel: e.target.value }))}
                              placeholder="MiniCPM-o-5.5"
                            />
                          </Form.Item>
                        </Col>
                      </Row>

                      <Flex justify="space-between" align="center" wrap="wrap" gap={8} style={{ marginBottom: o55TestState ? 12 : 0 }}>
                        <Button
                          icon={<ApiOutlined />}
                          loading={o55Testing}
                          onClick={() => void handleTestMiniCpmO55()}
                        >
                          {o55Testing ? "正在握手测试..." : "测试连通性"}
                        </Button>
                        <Button
                          type="link"
                          icon={<ExportOutlined />}
                          style={{ paddingInline: 4 }}
                          onClick={() =>
                            void window.skydiveBridge?.openExternalUrl("https://platform.modelbest.cn/console/keys")
                          }
                        >
                          前往 ModelBest 控制台获取 Key
                        </Button>
                      </Flex>

                      {o55TestState && (
                        <Alert
                          showIcon
                          type={o55TestState.tone}
                          title={o55TestState.text}
                          style={{ marginBottom: 4 }}
                        />
                      )}
                    </>
                  ) : (
                    <Row gutter={12}>
                      <Col span={12}>
                        <Form.Item
                          label={settings.realtimeProvider === "local_omni" ? "本地桥接 WS 地址" : "Realtime WebSocket 地址"}
                          style={{ marginBottom: 14 }}
                        >
                          <Input
                            className="ms-mono"
                            value={
                              settings.realtimeProvider === "local_omni"
                                ? settings.localOmniEndpoint
                                : settings.realtimeEndpoint
                            }
                            onChange={(e) =>
                              setSettings((p) =>
                                p.realtimeProvider === "local_omni"
                                  ? { ...p, localOmniEndpoint: e.target.value }
                                  : { ...p, realtimeEndpoint: e.target.value }
                              )
                            }
                          />
                        </Form.Item>
                      </Col>
                      <Col span={12}>
                        <Form.Item label="模型名称" style={{ marginBottom: 14 }}>
                          <Input
                            className="ms-mono"
                            value={settings.realtimeModel}
                            onChange={(e) => setSettings((p) => ({ ...p, realtimeModel: e.target.value }))}
                          />
                        </Form.Item>
                      </Col>
                      <Col span={12}>
                        <Form.Item label="Realtime API Key（本地模型可留空）" style={{ marginBottom: 8 }}>
                          <Input.Password
                            className="ms-mono"
                            value={settings.realtimeApiKey}
                            onChange={(e) => setSettings((p) => ({ ...p, realtimeApiKey: e.target.value }))}
                            placeholder="输入对应平台 API Key"
                          />
                        </Form.Item>
                      </Col>
                      <Col span={12}>
                        <Form.Item label="语音音色" style={{ marginBottom: 8 }}>
                          <Input
                            value={settings.realtimeVoice}
                            onChange={(e) => setSettings((p) => ({ ...p, realtimeVoice: e.target.value }))}
                          />
                        </Form.Item>
                      </Col>
                    </Row>
                  )}

                  <Divider style={{ margin: "16px 0" }} />

                  <Flex justify="space-between" align="center" gap={16}>
                    <div>
                      <div style={{ fontWeight: 500 }}>向全双工前台同步屏幕画面（omni 视觉模式）</div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {settings.realtimeProvider === "minicpm_o_5_5"
                          ? "开启：mode=omni（固定 640×360 画面，0.45 积分/分钟）；关闭：mode=audio（纯音频，0.3 积分/分钟）"
                          : "从 Python Sidecar 转发低频屏幕帧（~1 FPS）给多模态语音前台"}
                      </Text>
                    </div>
                    <Switch
                      checked={settings.sendScreenFramesToRealtime}
                      onChange={(checked) => setSettings((p) => ({ ...p, sendScreenFramesToRealtime: checked }))}
                    />
                  </Flex>

                  <Divider style={{ margin: "14px 0" }} />

                  <Space direction="vertical" size={12} style={{ width: "100%" }}>
                    <Flex justify="space-between" align="center" gap={16}>
                      <div>
                        <div style={{ fontWeight: 500 }}>语音预连接（Preconnect）</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          悬停悬浮条时提前完成 WebSocket 握手（不开麦克风，空闲 60s 自动释放），唤醒零延迟
                        </Text>
                      </div>
                      <Switch
                        checked={settings.voicePreconnectEnabled}
                        onChange={(checked) => setSettings((p) => ({ ...p, voicePreconnectEnabled: checked }))}
                      />
                    </Flex>
                    <Flex justify="space-between" align="center" gap={16}>
                      <div>
                        <div style={{ fontWeight: 500 }}>推测性提前委派（Speculative Delegation）</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          长指令中途短停顿（1.8s）或连续发言（3s）时提前预热 Planner 并识别安全第一步
                        </Text>
                      </div>
                      <Switch
                        checked={settings.speculativeDelegationEnabled}
                        onChange={(checked) => setSettings((p) => ({ ...p, speculativeDelegationEnabled: checked }))}
                      />
                    </Flex>
                    <Flex justify="space-between" align="center" gap={16}>
                      <div>
                        <div style={{ fontWeight: 500 }}>无感会话轮转（Session Handoff）</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          上下文逼近上限时自动从 SQLite 拉取摘要并预热新连接，在自然停顿无缝切换，突破单次会话时长限制
                        </Text>
                      </div>
                      <Switch
                        checked={settings.sessionRotationEnabled}
                        onChange={(checked) => setSettings((p) => ({ ...p, sessionRotationEnabled: checked }))}
                      />
                    </Flex>
                  </Space>
                </Form>
              </Card>
            )}

            {/* ==================== TAB 2: 执行大脑 (VLM / ACP) ==================== */}
            {tab === "antigravity" && (
              <>
                <Card variant="outlined" title="System 2 后台执行大脑（视觉操盘）">
                  <Form layout="vertical" requiredMark={false}>
                    <Flex justify="space-between" align="center" wrap="wrap" gap={12} style={{ marginBottom: 16 }}>
                      <div>
                        <div style={{ fontWeight: 500 }}>后端驱动协议</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          可选 OpenAI 兼容 VLM（如 DS V4.1 Flash / Qwen-VL）或 Antigravity ACP
                        </Text>
                      </div>
                      <Segmented
                        value={settings.backendProvider}
                        onChange={(v) =>
                          setSettings((p) => ({
                            ...p,
                            backendProvider: v as AppSettings["backendProvider"],
                          }))
                        }
                        options={[
                          { value: "openai_compat", label: "OpenAI 兼容 VLM" },
                          { value: "agy_acp", label: "Antigravity ACP" },
                        ]}
                      />
                    </Flex>

                    <Row gutter={12}>
                      <Col span={12}>
                        <Form.Item label="OpenAI 兼容 VLM Base URL" style={{ marginBottom: 14 }}>
                          <Input
                            className="ms-mono"
                            value={settings.vlmEndpoint}
                            onChange={(e) => setSettings((p) => ({ ...p, vlmEndpoint: e.target.value }))}
                            placeholder="https://api.deepseek.com/v1"
                          />
                        </Form.Item>
                      </Col>
                      <Col span={12}>
                        <Form.Item label="视觉模型 ID" style={{ marginBottom: 14 }}>
                          <Input
                            className="ms-mono"
                            value={settings.vlmModel}
                            onChange={(e) => setSettings((p) => ({ ...p, vlmModel: e.target.value }))}
                            placeholder="Qwen/Qwen2.5-VL-72B-Instruct"
                          />
                        </Form.Item>
                      </Col>
                      <Col span={24}>
                        <Form.Item label="VLM API Key（使用 ACP 登录时无需填写）" style={{ marginBottom: 0 }}>
                          <Input.Password
                            className="ms-mono"
                            value={settings.vlmApiKey}
                            onChange={(e) => setSettings((p) => ({ ...p, vlmApiKey: e.target.value }))}
                            placeholder="sk-..."
                          />
                        </Form.Item>
                      </Col>
                    </Row>
                  </Form>
                </Card>

                <Card
                  variant="outlined"
                  title="Antigravity ACP 独立登录"
                  extra={
                    <Button
                      type="text"
                      size="small"
                      icon={<ReloadOutlined spin={agyLoading} />}
                      disabled={agyLoading}
                      onClick={() => void refreshAntigravity(true)}
                    >
                      刷新状态
                    </Button>
                  }
                >
                  <Space orientation="vertical" size={12} style={{ width: "100%" }}>
                    <Space wrap size={[6, 6]}>
                      <Tag color={agyStatus?.loggedIn ? "success" : "warning"}>
                        {agyStatus?.loggedIn ? "ACP 已登录" : "ACP 未登录"}
                      </Tag>
                      <Tag color={agyStatus?.cliInstalled ? "processing" : "default"}>
                        agy-acp：{agyStatus?.cliInstalled ? agyStatus.agentVersion || "已就绪" : "未检测到 agy"}
                      </Tag>
                      <Tag>隔离目录：{agyStatus?.appDataDir || "miniskydive-acp"}</Tag>
                    </Space>

                    {agyStatus?.statusMessage && (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {agyStatus.statusMessage}
                      </Text>
                    )}

                    {agyStatus?.lastError && (
                      <Alert showIcon type="warning" title={agyStatus.lastError} />
                    )}

                    <Row gutter={12} align="bottom">
                      <Col flex="auto">
                        <Form layout="vertical" requiredMark={false}>
                          <Form.Item label="Antigravity ACP 模型" style={{ marginBottom: 0 }}>
                            <Select
                              value={settings.antigravityModel}
                              onChange={(val) => setSettings((p) => ({ ...p, antigravityModel: val }))}
                              options={(agyStatus?.models?.length
                                ? agyStatus.models
                                : [
                                    { id: "gemini-4-neon", label: "Gemini 4 Neon" },
                                    { id: "gemini-4-carbon", label: "Gemini 4 Carbon" },
                                    { id: "gemini-4-hydrogen", label: "Gemini 4 Hydrogen" },
                                    { id: "orchestrator-neon", label: "Orchestrator" },
                                  ]
                              ).map((m) => ({ value: m.id, label: m.label }))}
                            />
                          </Form.Item>
                        </Form>
                      </Col>
                      <Col>
                        {!agyStatus?.loggedIn ? (
                          <Button
                            type="primary"
                            icon={<LoginOutlined />}
                            loading={agyLoading || Boolean(agyStatus?.loginInProgress)}
                            disabled={!agyStatus?.cliInstalled}
                            onClick={() => void handleAgyLogin("oauth-personal")}
                          >
                            {agyStatus?.loginInProgress ? "正在浏览器登录..." : "通过 ACP 登录 Google"}
                          </Button>
                        ) : (
                          <Button
                            icon={<LogoutOutlined />}
                            loading={agyLoading}
                            onClick={() => void handleAgyLogout()}
                          >
                            退出 ACP 登录
                          </Button>
                        )}
                      </Col>
                    </Row>

                    {agyStatus?.loginUrl && (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        若浏览器未弹出，可手动打开：{" "}
                        <Typography.Link
                          onClick={() => void window.skydiveBridge?.openExternalUrl(agyStatus.loginUrl!)}
                        >
                          {agyStatus.loginUrl}
                        </Typography.Link>
                      </Text>
                    )}
                  </Space>
                </Card>

                <Card variant="outlined" title="CUA 感知与提速策略" style={{ marginTop: 16 }}>
                  <Space direction="vertical" size={14} style={{ width: "100%" }}>
                    <Flex justify="space-between" align="center" gap={16}>
                      <div>
                        <div style={{ fontWeight: 500 }}>按需截屏策略（Screenshot Mode）</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          auto：AX/UIA 控件树足够丰富时跳过冗余截屏以节省视觉 Token；always：每步均附带截屏；off：纯控件树模式
                        </Text>
                      </div>
                      <Segmented
                        value={settings.screenshotMode}
                        onChange={(val) =>
                          setSettings((p) => ({ ...p, screenshotMode: val as "always" | "auto" | "off" }))
                        }
                        options={[
                          { label: "always", value: "always" },
                          { label: "auto", value: "auto" },
                          { label: "off", value: "off" },
                        ]}
                      />
                    </Flex>
                    <Flex justify="space-between" align="center" gap={16}>
                      <div>
                        <div style={{ fontWeight: 500 }}>启用动作组批处理（ops_group）</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          允许单次规划输出一组连贯原子操作（最多 16 步）并逐条校验回执，减少 VLM 往返次数
                        </Text>
                      </div>
                      <Switch
                        checked={settings.opsGroupEnabled}
                        onChange={(checked) => setSettings((p) => ({ ...p, opsGroupEnabled: checked }))}
                      />
                    </Flex>
                    <Flex justify="space-between" align="center" gap={16}>
                      <div>
                        <div style={{ fontWeight: 500 }}>后台 Planner 1-Token 预热</div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          开口瞬间预热 VLM TLS 连接与系统提示词 Prefix Cache（正式规划开始时自动取消未完成预热）
                        </Text>
                      </div>
                      <Switch
                        checked={settings.plannerPrewarmEnabled}
                        onChange={(checked) => setSettings((p) => ({ ...p, plannerPrewarmEnabled: checked }))}
                      />
                    </Flex>
                  </Space>
                </Card>
              </>
            )}

            {/* ==================== TAB 3: 本地模型 (GGUF) ==================== */}
            {tab === "local_models" && (
              <>
                <Card variant="outlined" title="模型存储目录">
                  <Space.Compact style={{ width: "100%" }}>
                    <Input
                      className="ms-mono"
                      value={modelsDirInput}
                      onChange={(e) => setModelsDirInput(e.target.value)}
                      placeholder="例如 ~/models/SkyDuplex"
                    />
                    <Button icon={<FolderOutlined />} onClick={() => void handleBrowseModelsDir()}>
                      浏览
                    </Button>
                    <Button
                      type="primary"
                      disabled={!modelsDirInput.trim() || modelsDirInput.trim() === localModels?.modelsRoot}
                      onClick={() => void applyModelsRoot(modelsDirInput)}
                    >
                      应用
                    </Button>
                    <Button
                      icon={<FolderOpenOutlined />}
                      disabled={!modelsDirInput.trim()}
                      onClick={() => void window.skydiveBridge?.openLocalPath(modelsDirInput)}
                    >
                      打开
                    </Button>
                  </Space.Compact>
                </Card>

                <Card variant="outlined" title="轻量 C++ 推理引擎（零 PyTorch）">
                  {(() => {
                    const rt = localModels?.runtime;
                    const isRtDownloading = Boolean(rt && (rt.downloading || rt.status === "downloading"));
                    const omniDownloading = isRtDownloading && rt?.target === "llama_omni";
                    const llamaDownloading = isRtDownloading && rt?.target === "llama_cpp";
                    const omniReady = !omniDownloading && Boolean(rt?.hasFullDuplexOmni);
                    const llamaReady = !llamaDownloading && Boolean(rt?.hasLlamaServer);
                    return (
                      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
                        <Space wrap size={[6, 6]}>
                          <Tag color={omniDownloading ? "processing" : omniReady ? "success" : "warning"}>
                            {omniDownloading
                              ? "llama-omni-server 下载中..."
                              : omniReady
                                ? "llama-omni-server 已就绪"
                                : "llama-omni-server 未安装"}
                          </Tag>
                          <Tag color={llamaDownloading ? "processing" : llamaReady ? "success" : "default"}>
                            {llamaDownloading
                              ? "llama-server 下载中..."
                              : llamaReady
                                ? "llama-server 已就绪"
                                : "llama-server 未安装"}
                          </Tag>
                          {isRtDownloading && rt?.activeMirror && (
                            <Tag color="blue">节点：{rt.activeMirror}</Tag>
                          )}
                        </Space>

                        <Flex gap={8} wrap="wrap" align="center">
                          <Select
                            style={{ minWidth: 270 }}
                            disabled={isRtDownloading}
                            value={runtimeMirrorChoice}
                            options={RUNTIME_MIRROR_PRESETS}
                            onChange={(nextVal) => {
                              setRuntimeMirrorChoice(nextVal);
                              if (nextVal !== "custom") {
                                void applyRuntimeMirror(nextVal);
                              }
                            }}
                          />
                          {runtimeMirrorChoice === "custom" && (
                            <Space.Compact style={{ flex: 1, minWidth: 240 }}>
                              <Input
                                className="ms-mono"
                                disabled={isRtDownloading}
                                value={customMirrorInput}
                                onChange={(e) => setCustomMirrorInput(e.target.value)}
                                placeholder="如 https://cdn.gh-proxy.com/"
                              />
                              <Button
                                disabled={isRtDownloading || !customMirrorInput.trim()}
                                onClick={() => void applyRuntimeMirror(customMirrorInput.trim())}
                              >
                                应用镜像
                              </Button>
                            </Space.Compact>
                          )}
                        </Flex>

                        <Flex gap={8} wrap="wrap" align="center">
                          {isRtDownloading ? (
                            <Button
                              danger
                              icon={<PauseCircleOutlined />}
                              onClick={() => void clientRef.current.cancelLocalRuntimeDownload()}
                            >
                              取消引擎下载
                            </Button>
                          ) : (
                            <>
                              <Button
                                type="primary"
                                icon={<CloudDownloadOutlined />}
                                onClick={async () => {
                                  setModelsError(null);
                                  await clientRef.current.downloadLocalRuntime(
                                    "cuda",
                                    "llama_omni",
                                    getEffectiveRuntimeMirror()
                                  );
                                  void refreshLocalModels();
                                }}
                              >
                                {omniReady ? "重装 llama-omni-server" : "安装 llama-omni-server"}
                              </Button>

                              <Select
                                style={{ width: 185 }}
                                value={runtimeBackend}
                                onChange={(v) => setRuntimeBackend(v === "vulkan" ? "vulkan" : "cuda")}
                                options={[
                                  { value: "cuda", label: "CUDA 12.4（RTX 推荐）" },
                                  { value: "vulkan", label: "Vulkan（通用 GPU）" },
                                ]}
                              />

                              <Button
                                icon={<CloudDownloadOutlined />}
                                onClick={async () => {
                                  setModelsError(null);
                                  await clientRef.current.downloadLocalRuntime(
                                    runtimeBackend,
                                    "llama_cpp",
                                    getEffectiveRuntimeMirror()
                                  );
                                  void refreshLocalModels();
                                }}
                              >
                                {llamaReady ? "更新 llama-server" : "下载 llama-server"}
                              </Button>
                            </>
                          )}
                          <Button
                            type="link"
                            icon={<ExportOutlined />}
                            onClick={() =>
                              void window.skydiveBridge?.openExternalUrl(
                                rt?.omniReleasesUrl || "https://github.com/tc-mb/llama.cpp-omni/releases"
                              )
                            }
                          >
                            发布页
                          </Button>
                        </Flex>

                        {isRtDownloading && (
                          <div>
                            <Progress percent={Math.round((rt?.progress ?? 0) * 100)} status="active" size="small" />
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {rt?.message || "正在下载并校验运行库..."}
                            </Text>
                          </div>
                        )}
                        {!isRtDownloading && rt?.message && (
                          <Text type={rt.status === "error" ? "danger" : "secondary"} style={{ fontSize: 12 }}>
                            {rt.message}
                          </Text>
                        )}
                      </Space>
                    );
                  })()}
                </Card>

                <Flex justify="space-between" align="center" wrap="wrap" gap={8}>
                  <Space wrap size={[6, 6]}>
                    <Tag color="blue" icon={<DesktopOutlined />}>
                      显存：{localModels?.hardware.totalVramGb || 0} GB ({localModels?.hardware.gpuCount || 0} 卡)
                    </Tag>
                    <Tag>可用磁盘：{localModels?.freeDiskGb || 0} GB</Tag>
                    {localModels?.hardware.gpus.map((g, i) => (
                      <Text key={i} type="secondary" style={{ fontSize: 12 }}>
                        {g.name} ({g.vramGb}GB)
                      </Text>
                    ))}
                  </Space>
                  <Space>
                    <Select
                      style={{ width: 175 }}
                      value={settings.localModelSource}
                      onChange={(v) =>
                        setSettings((p) => ({
                          ...p,
                          localModelSource: v as "modelscope" | "huggingface",
                        }))
                      }
                      options={[
                        { value: "modelscope", label: "ModelScope（国内高速）" },
                        { value: "huggingface", label: "HuggingFace 官方源" },
                      ]}
                    />
                    <Button icon={<ReloadOutlined spin={modelsLoading} />} onClick={() => void refreshLocalModels()}>
                      刷新
                    </Button>
                  </Space>
                </Flex>

                {modelNotice && <Alert showIcon type="info" title={modelNotice} />}
                {modelsError && <Alert showIcon type="error" title={modelsError} />}
                {modelsLoading && !localModels && (
                  <Flex justify="center" style={{ padding: 28 }}>
                    <Spin tip="正在读取本地模型目录..." />
                  </Flex>
                )}

                {localModels?.models.map((m) => {
                  const isDownloading = m.status === "downloading";
                  const isFullDuplex = m.role === "full_duplex_voice";
                  const customRepoVal = (customRepos[m.id] || "").trim();
                  const activeRepoLabel =
                    (settings.localModelSource === "modelscope" ? m.modelscope_repo : m.huggingface_repo) ||
                    customRepoVal ||
                    "未配置默认仓";
                  const fitColor =
                    m.vramFit === "recommended" ? "success" : m.vramFit === "compatible" ? "warning" : "error";
                  const fitText =
                    m.vramFit === "recommended"
                      ? "显存充裕"
                      : m.vramFit === "compatible"
                        ? "显存兼容"
                        : `需 >= ${m.min_vram_gb}GB`;

                  return (
                    <Card
                      key={m.id}
                      variant="outlined"
                      size="small"
                      title={
                        <Space wrap size={[6, 4]}>
                          <span>{m.name}</span>
                          <Tag color={isFullDuplex ? "green" : "blue"}>
                            {isFullDuplex ? "全双工语音" : "本地 VLM"}
                          </Tag>
                          <Tag color="purple">{m.params}</Tag>
                          {m.quant && <Tag>GGUF · {m.quant}</Tag>}
                          <Tag color={fitColor}>{fitText}</Tag>
                          {m.installed && !isDownloading && <Tag color="success">已下载</Tag>}
                          {m.serving && (
                            <Tag
                              color={
                                m.serveState?.status === "ready"
                                  ? "success"
                                  : m.serveState?.status === "error"
                                    ? "error"
                                    : "processing"
                              }
                            >
                              {m.serveState?.status === "ready"
                                ? `已就绪 · ${m.serveState.device || "GPU"}`
                                : m.serveState?.status === "error"
                                  ? "加载失败"
                                  : `加载显存 ${Math.round((m.serveState?.progress ?? 0.1) * 100)}%`}
                            </Tag>
                          )}
                        </Space>
                      }
                    >
                      <Space orientation="vertical" size={8} style={{ width: "100%" }}>
                        <Text style={{ fontSize: 13 }}>{m.description}</Text>
                        <Text type="secondary" style={{ fontSize: 12 }} className="ms-mono">
                          {m.vendor} · ~{m.estimated_disk_gb} GB · {m.modalities.join(" / ")} · {activeRepoLabel}
                        </Text>

                        {m.serving && m.serveState && m.serveState.status !== "ready" && m.serveState.status !== "error" && (
                          <div>
                            <Progress
                              percent={Math.round(Math.max(0.05, Math.min(0.99, m.serveState.progress ?? 0.1)) * 100)}
                              status="active"
                              size="small"
                            />
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {m.serveState.stage || "正在加载权重..."}
                              {typeof m.serveState.elapsedSec === "number"
                                ? ` · ${m.serveState.elapsedSec.toFixed(1)}s`
                                : ""}
                            </Text>
                          </div>
                        )}

                        {m.custom_repo_required && !m.installed && !isDownloading && (
                          <Flex gap={8} wrap="wrap">
                            <Input
                              className="ms-mono"
                              style={{ flex: 1, minWidth: 220 }}
                              value={customRepos[m.id] || ""}
                              onChange={(e) => setCustomRepos((prev) => ({ ...prev, [m.id]: e.target.value }))}
                              placeholder="自定义 GGUF 仓库 ID（如 org/model-gguf）"
                            />
                            <Button
                              icon={<CloudDownloadOutlined />}
                              disabled={!customRepoVal}
                              onClick={async () => {
                                setModelsError(null);
                                const r = await clientRef.current.downloadLocalModel(
                                  m.id,
                                  settings.localModelSource,
                                  customRepoVal
                                );
                                if (r && r.ok === false && r.error) setModelsError(r.error);
                              }}
                            >
                              下载
                            </Button>
                            <Button
                              type="primary"
                              icon={<FolderOpenOutlined />}
                              onClick={() => void handleImportLocalGguf(m.id, m.localDir)}
                            >
                              导入 .gguf
                            </Button>
                          </Flex>
                        )}

                        {(isDownloading || m.progress > 0) && !m.installed && (
                          <div>
                            <Progress
                              percent={Math.round(m.progress * 100)}
                              status={isDownloading ? "active" : "normal"}
                              size="small"
                            />
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {m.message || `${formatBytes(m.downloadedBytes)} / ${formatBytes(m.totalBytes)}`}
                              {m.speedBps > 0 ? ` · ${formatBytes(m.speedBps)}/s` : ""}
                            </Text>
                          </div>
                        )}

                        <Flex justify="space-between" align="center" wrap="wrap" gap={8}>
                          <Text type="secondary" style={{ fontSize: 11.5 }} className="ms-mono" ellipsis>
                            {m.localDir}
                          </Text>
                          <Space wrap size={6}>
                            {!m.custom_repo_required && !m.installed && !isDownloading && (
                              <>
                                <Button
                                  type="primary"
                                  size="small"
                                  icon={<CloudDownloadOutlined />}
                                  onClick={async () => {
                                    setModelsError(null);
                                    const r = await clientRef.current.downloadLocalModel(
                                      m.id,
                                      settings.localModelSource
                                    );
                                    if (r && r.ok === false && r.error) setModelsError(r.error);
                                  }}
                                >
                                  {m.downloadedBytes > 0 ? "断点续传" : "下载模型"}
                                </Button>
                                <Button
                                  size="small"
                                  icon={<FolderOpenOutlined />}
                                  onClick={() => void handleImportLocalGguf(m.id, m.localDir)}
                                >
                                  导入 .gguf
                                </Button>
                              </>
                            )}
                            {isDownloading && (
                              <Button
                                size="small"
                                icon={<PauseCircleOutlined />}
                                onClick={() => void clientRef.current.cancelLocalModelDownload(m.id)}
                              >
                                暂停
                              </Button>
                            )}
                            {m.installed && !m.serving && (
                              <Button
                                type="primary"
                                size="small"
                                icon={<PlayCircleOutlined />}
                                onClick={() => void handleServeLocalModel(m)}
                              >
                                {isFullDuplex ? "启动全双工并接入" : "启动并设为执行大脑"}
                              </Button>
                            )}
                            {m.serving && (
                              <Button
                                size="small"
                                danger
                                icon={<StopOutlined />}
                                onClick={async () => {
                                  await clientRef.current.stopLocalModelServer();
                                  void refreshLocalModels();
                                }}
                              >
                                停止服务
                              </Button>
                            )}
                            {(m.installed || m.downloadedBytes > 0) && !isDownloading && (
                              <Button
                                size="small"
                                type="text"
                                danger
                                icon={<DeleteOutlined />}
                                onClick={async () => {
                                  await clientRef.current.deleteLocalModel(m.id);
                                  void refreshLocalModels();
                                }}
                              >
                                删除
                              </Button>
                            )}
                          </Space>
                        </Flex>
                      </Space>
                    </Card>
                  );
                })}
              </>
            )}

            {/* ==================== TAB 3.5: 诊断与扩展 ==================== */}
            {tab === "diagnostics" && <DiagnosticsPanel client={clientRef.current} />}

            {/* ==================== TAB 4: macOS 系统权限校验 ==================== */}
            {tab === "permissions" && (
              <>
                {missingMacPermsCount === 0 ? (
                  <Alert
                    showIcon
                    type="success"
                    title="macOS 必需权限均已授权，SkyDuplex 可以正常看屏、收音与执行键鼠操作。"
                  />
                ) : (
                  <Alert
                    showIcon
                    type="warning"
                    title={`当前缺少 ${missingMacPermsCount} 项 macOS 必需权限`}
                    description="缺少「屏幕录制」会导致截屏为深灰空白，缺少「辅助功能」会导致无法点击和输入，缺少「麦克风」会导致无法全双工语音对话。"
                  />
                )}

                <Card
                  variant="outlined"
                  title="macOS 隐私与安全性权限校验"
                  extra={
                    <Space size={8}>
                      <Button
                        size="small"
                        icon={<ReloadOutlined spin={permsLoading} />}
                        onClick={() => void refreshPermissions()}
                      >
                        重新校验
                      </Button>
                      <Button
                        size="small"
                        onClick={() => void window.skydiveBridge?.relaunchApp()}
                      >
                        重启应用
                      </Button>
                    </Space>
                  }
                >
                  {/* 1. 屏幕录制 */}
                  <Flex justify="space-between" align="center" gap={16}>
                    <div style={{ minWidth: 0 }}>
                      <Space size={8} align="center">
                        <span style={{ fontWeight: 500 }}>屏幕录制（Screen Recording）</span>
                        {screenGranted ? (
                          <Tag color="success" icon={<CheckCircleOutlined />}>
                            已授权
                          </Tag>
                        ) : (
                          <Tag color="error" icon={<ExclamationCircleOutlined />}>
                            未授权
                          </Tag>
                        )}
                      </Space>
                      <div style={{ marginTop: 4 }}>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          用于后台视觉模型截屏定位以及向 MiniCPM-o 5.5 同步画面。
                          {sidecarPermObj?.quartz_available
                            ? `（Sidecar 实测：${sidecarPermObj.screen_recording ? "已授权" : "未授权"}${
                                sidecarPermObj.logical_width && sidecarPermObj.logical_height
                                  ? ` · 主屏 ${Math.round(sidecarPermObj.logical_width)}×${Math.round(sidecarPermObj.logical_height)}`
                                  : ""
                              }）`
                            : macPerms
                              ? `（Electron 状态：${macPerms.screen}）`
                              : ""}
                        </Text>
                      </div>
                    </div>
                    <Button
                      type={screenGranted ? "default" : "primary"}
                      size="small"
                      icon={<ExportOutlined />}
                      onClick={() => void handleRequestMacPermission("screen")}
                    >
                      {screenGranted ? "系统设置" : "去授权"}
                    </Button>
                  </Flex>

                  <Divider style={{ margin: "14px 0" }} />

                  {/* 2. 辅助功能 */}
                  <Flex justify="space-between" align="center" gap={16}>
                    <div style={{ minWidth: 0 }}>
                      <Space size={8} align="center">
                        <span style={{ fontWeight: 500 }}>辅助功能（Accessibility）</span>
                        {accessibilityGranted ? (
                          <Tag color="success" icon={<CheckCircleOutlined />}>
                            已授权
                          </Tag>
                        ) : (
                          <Tag color="error" icon={<ExclamationCircleOutlined />}>
                            未授权
                          </Tag>
                        )}
                      </Space>
                      <div style={{ marginTop: 4 }}>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          用于向 macOS 注入鼠标点击、滚轮、键盘输入与快捷键操作。
                          {typeof sidecarPermObj?.accessibility === "boolean"
                            ? `（Sidecar 实测：${sidecarPermObj.accessibility ? "已授权" : "未授权"} · Electron：${
                                macPerms?.accessibility ? "已授权" : "未授权"
                              }）`
                            : ""}
                        </Text>
                      </div>
                    </div>
                    <Button
                      type={accessibilityGranted ? "default" : "primary"}
                      size="small"
                      icon={<ExportOutlined />}
                      onClick={() => void handleRequestMacPermission("accessibility")}
                    >
                      {accessibilityGranted ? "系统设置" : "去授权"}
                    </Button>
                  </Flex>

                  <Divider style={{ margin: "14px 0" }} />

                  {/* 3. 麦克风 */}
                  <Flex justify="space-between" align="center" gap={16}>
                    <div style={{ minWidth: 0 }}>
                      <Space size={8} align="center">
                        <span style={{ fontWeight: 500 }}>麦克风（Microphone）</span>
                        {micGranted ? (
                          <Tag color="success" icon={<CheckCircleOutlined />}>
                            已授权
                          </Tag>
                        ) : (
                          <Tag color="error" icon={<ExclamationCircleOutlined />}>
                            {macPerms?.microphone === "not-determined" ? "待请求" : "未授权"}
                          </Tag>
                        )}
                      </Space>
                      <div style={{ marginTop: 4 }}>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          用于全双工 AEC 语音采集与随时打断对话（当前状态：{macPerms?.microphone || "检测中"}）。
                        </Text>
                      </div>
                    </div>
                    <Button
                      type={micGranted ? "default" : "primary"}
                      size="small"
                      icon={<ExportOutlined />}
                      onClick={() => void handleRequestMacPermission("microphone")}
                    >
                      {micGranted ? "系统设置" : "去授权"}
                    </Button>
                  </Flex>

                  <Divider style={{ margin: "14px 0" }} />

                  <Text type="secondary" style={{ fontSize: 12 }}>
                    提示：通过终端运行 <Text code>./start_electron.sh</Text> 启动时，macOS 会将「屏幕录制」与「辅助功能」权限归属到启动脚本的终端应用（如 Terminal / iTerm / Warp / IDE 内置终端）。在系统设置勾选后，请彻底退出并重新打开该终端或点击上方「重启应用」使其生效。
                  </Text>
                </Card>
              </>
            )}

            {/* ==================== TAB 5: 常规与快捷键 ==================== */}
            {tab === "general" && (
              <>
                <Card variant="outlined" title="运行时与坐标">
                  <Form layout="vertical" requiredMark={false}>
                    <Row gutter={12}>
                      <Col span={14}>
                        <Form.Item label="Python Sidecar 状态" style={{ marginBottom: 0 }}>
                          <Space.Compact style={{ width: "100%" }}>
                            <Input className="ms-mono" readOnly value={sidecarStateText} />
                            <Button
                              icon={<ReloadOutlined />}
                              onClick={() => void window.skydiveBridge?.restartSidecar()}
                            >
                              重启
                            </Button>
                          </Space.Compact>
                        </Form.Item>
                      </Col>
                      <Col span={10}>
                        <Form.Item label="高 DPI 坐标模式（Windows）" style={{ marginBottom: 0 }}>
                          <Select
                            value={settings.dpiMode}
                            onChange={(v) => setSettings((p) => ({ ...p, dpiMode: v as AppSettings["dpiMode"] }))}
                            options={[
                              { value: "per_monitor_v2", label: "per_monitor_v2（推荐）" },
                              { value: "system", label: "system" },
                              { value: "auto", label: "auto" },
                            ]}
                          />
                        </Form.Item>
                      </Col>
                    </Row>
                  </Form>
                </Card>

                <Card variant="outlined" title="全局快捷键">
                  <Form layout="vertical" requiredMark={false}>
                    <Row gutter={12}>
                      <Col span={12}>
                        <Form.Item label="语音唤醒 / 暂停快捷键" style={{ marginBottom: 0 }}>
                          <Input
                            className="ms-mono"
                            value={settings.wakeHotkey}
                            onChange={(e) => setSettings((p) => ({ ...p, wakeHotkey: e.target.value }))}
                          />
                        </Form.Item>
                      </Col>
                      <Col span={12}>
                        <Form.Item label="全局急停快捷键 (Abort)" style={{ marginBottom: 0 }}>
                          <Input
                            className="ms-mono"
                            value={settings.abortHotkey}
                            onChange={(e) => setSettings((p) => ({ ...p, abortHotkey: e.target.value }))}
                          />
                        </Form.Item>
                      </Col>
                    </Row>
                  </Form>
                </Card>

                <Card variant="outlined" title="行为与安全">
                  <Flex justify="space-between" align="center" gap={16}>
                    <div>
                      <div style={{ fontWeight: 500 }}>显示透明覆盖层虚拟 AI 光标与字幕</div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        执行点击/输入时以 SkyDuplex 靛蓝指针和底部胶囊提示进度
                      </Text>
                    </div>
                    <Switch
                      checked={settings.virtualCursor}
                      onChange={(checked) => setSettings((p) => ({ ...p, virtualCursor: checked }))}
                    />
                  </Flex>

                  <Divider style={{ margin: "14px 0" }} />

                  <Flex justify="space-between" align="center" gap={16}>
                    <div>
                      <div style={{ fontWeight: 500 }}>高危操作安全审批拦截</div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        检测到删除、付款、发送等高危动作时弹出确认窗
                      </Text>
                    </div>
                    <Switch
                      checked={settings.safetyConfirmEnabled}
                      onChange={(checked) => setSettings((p) => ({ ...p, safetyConfirmEnabled: checked }))}
                    />
                  </Flex>

                  <Divider style={{ margin: "14px 0" }} />

                  <Flex justify="space-between" align="center" gap={16}>
                    <div>
                      <div style={{ fontWeight: 500 }}>仅演练模式（Dry-Run）</div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        只规划与显示虚拟光标，不向系统注入真实键鼠事件
                      </Text>
                    </div>
                    <Switch
                      checked={settings.dryRun}
                      onChange={(checked) => setSettings((p) => ({ ...p, dryRun: checked }))}
                    />
                  </Flex>
                </Card>
              </>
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
