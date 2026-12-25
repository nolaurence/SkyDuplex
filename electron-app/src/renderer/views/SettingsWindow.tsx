import React, { useEffect, useRef, useState } from "react";
import {
  DEFAULT_APP_SETTINGS,
  type AntigravityAuthStatus,
  type AppSettings,
  type LocalModelEntry,
  type LocalModelsResponse,
  type RealtimeProviderId,
} from "../../shared/protocol";
import {
  MSBadge,
  MSBanner,
  MSButton,
  MSField,
  MSGroup,
  MSIcons,
  MSProgressBar,
  MSSegmentedControl,
  MSStatusOrb,
  MSSwitch,
} from "../components/MSComponents";
import { buildMiniCpmO55WsUrl, REALTIME_PRESETS } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";

type SettingsTab = "realtime" | "antigravity" | "local_models" | "general";

const NAV_ITEMS: Array<{
  id: SettingsTab;
  label: string;
  subtitle: string;
  color: string;
  icon: React.ReactNode;
}> = [
  {
    id: "realtime",
    label: "实时语音前台",
    subtitle: "MiniCPM-o 5.5 / 云端与本地全双工语音",
    color: "var(--ms-sky)",
    icon: <MSIcons.Radio size={12} color="#ffffff" />,
  },
  {
    id: "antigravity",
    label: "执行大脑 (VLM)",
    subtitle: "Antigravity ACP 登录与 OpenAI 兼容 VLM",
    color: "var(--ms-indigo)",
    icon: <MSIcons.Key size={12} color="#ffffff" />,
  },
  {
    id: "local_models",
    label: "本地模型 (GGUF)",
    subtitle: "零 PyTorch 本地全双工与 VLM 模型管理",
    color: "var(--ms-emerald)",
    icon: <MSIcons.Cpu size={12} color="#ffffff" />,
  },
  {
    id: "general",
    label: "常规与快捷键",
    subtitle: "Sidecar 状态、安全审批与全局热键",
    color: "#64748b",
    icon: <MSIcons.Gear size={12} color="#ffffff" />,
  },
];

const RUNTIME_MIRROR_PRESETS: Array<{ id: string; label: string }> = [
  { id: "auto", label: "自动国内加速镜像（推荐 · 失败自动回退）" },
  { id: "https://cdn.gh-proxy.com/", label: "cdn.gh-proxy.com（国内高速）" },
  { id: "https://cdn.gh-proxy.org/", label: "cdn.gh-proxy.org" },
  { id: "https://hk.gh-proxy.org/", label: "hk.gh-proxy.org（香港节点）" },
  { id: "https://edgeone.gh-proxy.org/", label: "edgeone.gh-proxy.org" },
  { id: "direct", label: "GitHub 官方直连" },
  { id: "custom", label: "自定义镜像前缀..." },
];

const KNOWN_MIRROR_IDS = new Set(RUNTIME_MIRROR_PRESETS.filter((p) => p.id !== "custom").map((p) => p.id));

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

export function SettingsWindow({ isDark: _isDark }: { isDark: boolean }) {
  const [tab, setTab] = useState<SettingsTab>("realtime");
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_APP_SETTINGS);
  const [savedBanner, setSavedBanner] = useState<string | null>(null);
  const [o55TestState, setO55TestState] = useState<{ tone: "info" | "success" | "error"; text: string } | null>(null);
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

  const clientRef = useRef<SidecarClient>(new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl));
  const isWindows = typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent);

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
                  ? {
                      ...m,
                      serving: true,
                      serveState: nextServe ?? m.serveState,
                    }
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
    }

    return () => {
      for (const fn of unsubs) fn();
      client.disconnect();
    };
  }, []);

  const handleSave = async (nextSettings: AppSettings = settings) => {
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
    setSavedBanner("配置已保存并立即生效。");
    window.setTimeout(() => setSavedBanner(null), 3500);
  };

  /** 快速测试 MiniCPM-o 5.5 实时 WebSocket 握手（session.init -> session.created -> session.close） */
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
    setO55TestState({ tone: "info", text: `正在测试连接 ${wsUrl} ...` });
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
            finish("success", `连通成功（${ms}ms · session_id=${String(data.session_id || "-")}），可直接保存并开麦对话！`);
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
              if (isFullDuplex) {
                setModelNotice(
                  `全双工模型 ${cur?.name} 已就绪（${cur?.serveState?.device || "llama.cpp-omni"}，耗时 ${cur?.serveState?.elapsedSec ?? 0}s），现在可在悬浮条直接开麦全双工对话！`
                );
              } else {
                setModelNotice(
                  `本地 VLM ${cur?.name} 已就绪（${res.openaiBaseUrl || `${res.serveUrl}/v1`}，耗时 ${cur?.serveState?.elapsedSec ?? 0}s），已接入本地 OpenAI 兼容执行大脑！`
                );
              }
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

  const activeNav = NAV_ITEMS.find((n) => n.id === tab) || NAV_ITEMS[0];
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
      o55PreviewUrl = "（Base URL 格式无效）";
    }
  }

  return (
    <div className="ms-settings-window">
      {/* 左侧 MiniSkydive NavigationSplitView 侧边栏 */}
      <aside className="ms-sidebar">
        <div className="ms-sidebar-top-drag drag-region" />
        <div className="ms-brand-header drag-region">
          <MSStatusOrb size={22} />
          <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
            <span style={{ fontSize: 13.5, fontWeight: 700, letterSpacing: "-0.01em" }}>MiniSkydive</span>
            <span style={{ fontSize: 11, color: "var(--ms-muted)" }}>全双工桌面智能体</span>
          </div>
        </div>

        <nav className="ms-nav-list">
          {NAV_ITEMS.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`ms-nav-item ${tab === item.id ? "is-selected" : ""}`}
              onClick={() => setTab(item.id)}
            >
              <span className="ms-nav-icon-badge" style={{ background: item.color }}>
                {item.icon}
              </span>
              <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                {item.label}
              </span>
            </button>
          ))}
        </nav>

        <div className="ms-sidebar-footer">
          <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 11.5, color: "var(--ms-muted)" }}>
            <span
              style={{
                width: 7,
                height: 7,
                borderRadius: "50%",
                background: sidecarRunning ? "var(--ms-emerald)" : "var(--ms-amber)",
                flexShrink: 0,
              }}
            />
            <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {sidecarRunning ? "Sidecar 已连接" : "Sidecar 重连中"}
            </span>
          </div>
          <MSButton
            variant="primary"
            icon={<MSIcons.Check size={13} />}
            style={{ width: "100%" }}
            onClick={() => void handleSave()}
          >
            保存并生效
          </MSButton>
        </div>
      </aside>

      {/* 右侧分组表单内容区 */}
      <main className="ms-detail-pane">
        <header className={`ms-detail-header drag-region ${isWindows ? "is-win" : ""}`}>
          <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
            <span style={{ fontSize: 15.5, fontWeight: 700 }}>{activeNav.label}</span>
            <span style={{ fontSize: 11.5, color: "var(--ms-muted)" }}>{activeNav.subtitle}</span>
          </div>
          <div className="no-drag" style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <MSButton
              variant="primary"
              icon={<MSIcons.Check size={13} />}
              onClick={() => void handleSave()}
            >
              保存并立即生效
            </MSButton>
          </div>
        </header>

        <div className="ms-detail-scroll">
          {savedBanner && <MSBanner tone="success">{savedBanner}</MSBanner>}

          {/* TAB 1: 实时语音前台（MiniCPM-o 5.5 置顶，填 Base URL + API Key 即用） */}
          {tab === "realtime" && (
            <>
              <MSGroup
                title="全双工语音服务（内置 AEC 回声消除 · 异步不阻塞桌面执行）"
                action={
                  settings.realtimeProvider === "minicpm_o_5_5" ? (
                    <MSBadge tone="sky">FC 双工 · 原生工具调用</MSBadge>
                  ) : null
                }
              >
                <div className="ms-row-col">
                  <MSField label="语音前台服务商" hint={activePreset.note}>
                    <select
                      className="ms-select"
                      value={settings.realtimeProvider}
                      onChange={(e) => handleRealtimePresetChange(e.target.value as RealtimeProviderId)}
                    >
                      {(Object.keys(REALTIME_PRESETS) as RealtimeProviderId[]).map((pid) => (
                        <option key={pid} value={pid}>
                          {REALTIME_PRESETS[pid].label}
                        </option>
                      ))}
                    </select>
                  </MSField>
                </div>

                {settings.realtimeProvider === "minicpm_o_5_5" ? (
                  <>
                    <div className="ms-row-col">
                      <MSField
                        label="Base URL（支持直接填 https://api.modelbest.cn/v1 或 wss:// 地址）"
                        hint={`实际实时连接地址：${o55PreviewUrl}`}
                      >
                        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                          <input
                            className="ms-input is-mono"
                            style={{ flex: 1 }}
                            value={settings.realtimeEndpoint}
                            onChange={(e) => {
                              setO55TestState(null);
                              setSettings((p) => ({ ...p, realtimeEndpoint: e.target.value }));
                            }}
                            placeholder="https://api.modelbest.cn/v1"
                          />
                          <MSButton
                            variant="secondary"
                            onClick={() =>
                              setSettings((p) => ({ ...p, realtimeEndpoint: "https://api.modelbest.cn/v1" }))
                            }
                          >
                            国内站
                          </MSButton>
                          <MSButton
                            variant="secondary"
                            onClick={() =>
                              setSettings((p) => ({ ...p, realtimeEndpoint: "https://api.modelbest.ai/v1" }))
                            }
                          >
                            国际站
                          </MSButton>
                        </div>
                      </MSField>
                    </div>

                    <div className="ms-row-col">
                      <div style={{ display: "grid", gridTemplateColumns: "2fr 1fr", gap: 12 }}>
                        <MSField label="API Key">
                          <input
                            type="password"
                            className="ms-input is-mono"
                            value={settings.realtimeApiKey}
                            onChange={(e) => {
                              setO55TestState(null);
                              setSettings((p) => ({ ...p, realtimeApiKey: e.target.value }));
                            }}
                            placeholder="粘贴 ModelBest API Key"
                          />
                        </MSField>

                        <MSField label="模型 ID">
                          <input
                            className="ms-input is-mono"
                            value={settings.realtimeModel}
                            onChange={(e) => setSettings((p) => ({ ...p, realtimeModel: e.target.value }))}
                            placeholder="MiniCPM-o-5.5"
                          />
                        </MSField>
                      </div>

                      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap", paddingTop: 2 }}>
                        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                          <MSButton
                            variant="secondary"
                            disabled={o55Testing}
                            icon={<MSIcons.Refresh size={13} className={o55Testing ? "ms-spin" : undefined} />}
                            onClick={() => void handleTestMiniCpmO55()}
                          >
                            {o55Testing ? "正在握手测试..." : "测试连通性"}
                          </MSButton>
                          <MSButton
                            variant="primary"
                            icon={<MSIcons.Check size={13} />}
                            onClick={() => void handleSave()}
                          >
                            保存并使用
                          </MSButton>
                        </div>
                        <MSButton
                          variant="ghost"
                          onClick={() =>
                            void window.skydiveBridge?.openExternalUrl("https://platform.modelbest.cn/console/keys")
                          }
                        >
                          打开 ModelBest 控制台获取 Key →
                        </MSButton>
                      </div>

                      {o55TestState && <MSBanner tone={o55TestState.tone}>{o55TestState.text}</MSBanner>}
                    </div>
                  </>
                ) : (
                  <div className="ms-row-col">
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                      <MSField label={settings.realtimeProvider === "local_omni" ? "本地桥接 WS 地址" : "Realtime WebSocket / Base URL"}>
                        <input
                          className="ms-input is-mono"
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
                      </MSField>

                      <MSField label="模型名称">
                        <input
                          className="ms-input is-mono"
                          value={settings.realtimeModel}
                          onChange={(e) => setSettings((p) => ({ ...p, realtimeModel: e.target.value }))}
                        />
                      </MSField>

                      <MSField label="Realtime API Key（本地模型 / ASR 回退可留空）">
                        <input
                          type="password"
                          className="ms-input is-mono"
                          value={settings.realtimeApiKey}
                          onChange={(e) => setSettings((p) => ({ ...p, realtimeApiKey: e.target.value }))}
                          placeholder="输入对应平台 API Key"
                        />
                      </MSField>

                      <MSField label="语音音色">
                        <input
                          className="ms-input"
                          value={settings.realtimeVoice}
                          onChange={(e) => setSettings((p) => ({ ...p, realtimeVoice: e.target.value }))}
                        />
                      </MSField>
                    </div>
                  </div>
                )}

                <div className="ms-row">
                  <MSSwitch
                    checked={settings.sendScreenFramesToRealtime}
                    onChange={(checked) => setSettings((p) => ({ ...p, sendScreenFramesToRealtime: checked }))}
                    label="向全双工前台同步屏幕画面（omni 视觉模式）"
                    description={
                      settings.realtimeProvider === "minicpm_o_5_5"
                        ? "开启：mode=omni（固定 640×360 画面，0.45 积分/分钟）；关闭：mode=audio（纯音频，0.3 积分/分钟）"
                        : "从 Python Sidecar 转发低频屏幕帧（~1 FPS）给多模态语音前台"
                    }
                  />
                </div>
              </MSGroup>
            </>
          )}

          {/* TAB 2: Antigravity ACP & VLM 执行大脑 */}
          {tab === "antigravity" && (
            <>
              <MSGroup
                title="System 2 后台执行大脑（MiniSkydive VLM 操盘引擎）"
              >
                <div className="ms-row">
                  <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
                    <span style={{ fontSize: 13, fontWeight: 500 }}>后端驱动协议</span>
                    <span className="ms-field-hint">选择使用 OpenAI 兼容视觉模型（如 DS V4.1 Flash / Qwen-VL）或 Antigravity ACP</span>
                  </div>
                  <MSSegmentedControl
                    value={settings.backendProvider}
                    options={[
                      { value: "openai_compat", label: "OpenAI 兼容 VLM" },
                      { value: "agy_acp", label: "Antigravity ACP" },
                    ]}
                    onChange={(v) => setSettings((p) => ({ ...p, backendProvider: v }))}
                  />
                </div>

                <div className="ms-row-col">
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                    <MSField label="OpenAI 兼容 VLM Base URL">
                      <input
                        className="ms-input is-mono"
                        value={settings.vlmEndpoint}
                        onChange={(e) => setSettings((p) => ({ ...p, vlmEndpoint: e.target.value }))}
                        placeholder="https://api.deepseek.com/v1"
                      />
                    </MSField>

                    <MSField label="视觉模型 ID">
                      <input
                        className="ms-input is-mono"
                        value={settings.vlmModel}
                        onChange={(e) => setSettings((p) => ({ ...p, vlmModel: e.target.value }))}
                        placeholder="Qwen/Qwen2.5-VL-72B-Instruct"
                      />
                    </MSField>

                    <MSField label="VLM API Key（使用 ACP 登录时无需填写）" style={{ gridColumn: "1 / -1" }}>
                      <input
                        type="password"
                        className="ms-input is-mono"
                        value={settings.vlmApiKey}
                        onChange={(e) => setSettings((p) => ({ ...p, vlmApiKey: e.target.value }))}
                        placeholder="sk-..."
                      />
                    </MSField>
                  </div>
                </div>
              </MSGroup>

              <MSGroup
                title="Antigravity ACP 独立登录（agy acp 标准协议）"
                action={
                  <MSButton
                    variant="ghost"
                    icon={<MSIcons.Refresh size={13} className={agyLoading ? "ms-spin" : undefined} />}
                    disabled={agyLoading}
                    onClick={() => void refreshAntigravity(true)}
                  >
                    刷新状态
                  </MSButton>
                }
              >
                <div className="ms-row-col">
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
                    <MSBadge tone={agyStatus?.loggedIn ? "emerald" : "amber"}>
                      {agyStatus?.loggedIn ? "ACP 已登录" : "ACP 未登录"}
                    </MSBadge>
                    <MSBadge tone={agyStatus?.cliInstalled ? "sky" : "neutral"}>
                      agy-acp: {agyStatus?.cliInstalled ? agyStatus.agentVersion || "已就绪" : "未检测到 agy"}
                    </MSBadge>
                    <MSBadge tone="neutral">
                      隔离目录：{agyStatus?.appDataDir || "miniskydive-acp"}
                    </MSBadge>
                  </div>

                  {agyStatus?.statusMessage && (
                    <span className="ms-field-hint">{agyStatus.statusMessage}</span>
                  )}

                  {agyStatus?.lastError && <MSBanner tone="warning">{agyStatus.lastError}</MSBanner>}

                  <div style={{ display: "grid", gridTemplateColumns: "1fr auto", gap: 10, alignItems: "end" }}>
                    <MSField label="Antigravity ACP 模型">
                      <select
                        className="ms-select"
                        value={settings.antigravityModel}
                        onChange={(e) => setSettings((p) => ({ ...p, antigravityModel: e.target.value }))}
                      >
                        {(agyStatus?.models?.length
                          ? agyStatus.models
                          : [
                              { id: "gemini-4-neon", label: "Gemini 4 Neon" },
                              { id: "gemini-4-carbon", label: "Gemini 4 Carbon" },
                              { id: "gemini-4-hydrogen", label: "Gemini 4 Hydrogen" },
                              { id: "orchestrator-neon", label: "Orchestrator" },
                            ]
                        ).map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.label}
                          </option>
                        ))}
                      </select>
                    </MSField>

                    {!agyStatus?.loggedIn ? (
                      <MSButton
                        variant="primary"
                        icon={<MSIcons.Key size={13} />}
                        disabled={agyLoading || !agyStatus?.cliInstalled || Boolean(agyStatus?.loginInProgress)}
                        onClick={() => void handleAgyLogin("oauth-personal")}
                      >
                        {agyStatus?.loginInProgress ? "正在浏览器登录..." : "通过 ACP 登录 Google"}
                      </MSButton>
                    ) : (
                      <MSButton
                        variant="secondary"
                        icon={<MSIcons.SignOut size={13} />}
                        disabled={agyLoading}
                        onClick={() => void handleAgyLogout()}
                      >
                        退出 ACP 登录
                      </MSButton>
                    )}
                  </div>

                  {agyStatus?.loginUrl && (
                    <span className="ms-field-hint">
                      若浏览器未弹出，可手动打开：{" "}
                      <a
                        href="#open"
                        style={{ color: "var(--ms-indigo-hi)" }}
                        onClick={(e) => {
                          e.preventDefault();
                          void window.skydiveBridge?.openExternalUrl(agyStatus.loginUrl!);
                        }}
                      >
                        {agyStatus.loginUrl}
                      </a>
                    </span>
                  )}
                </div>
              </MSGroup>
            </>
          )}

          {/* TAB 3: 本地模型下载与服务管理 */}
          {tab === "local_models" && (
            <>
              <MSGroup title="模型存储目录">
                <div className="ms-row-col">
                  <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                    <input
                      className="ms-input is-mono"
                      style={{ flex: 1 }}
                      value={modelsDirInput}
                      onChange={(e) => setModelsDirInput(e.target.value)}
                      placeholder="例如 ~/models/MiniSkydive"
                    />
                    <MSButton
                      variant="secondary"
                      icon={<MSIcons.Folder size={13} />}
                      onClick={() => void handleBrowseModelsDir()}
                    >
                      浏览
                    </MSButton>
                    <MSButton
                      variant="primary"
                      disabled={!modelsDirInput.trim() || modelsDirInput.trim() === localModels?.modelsRoot}
                      onClick={() => void applyModelsRoot(modelsDirInput)}
                    >
                      应用
                    </MSButton>
                    <MSButton
                      variant="ghost"
                      disabled={!modelsDirInput.trim()}
                      onClick={() => void window.skydiveBridge?.openLocalPath(modelsDirInput)}
                    >
                      打开目录
                    </MSButton>
                  </div>
                </div>
              </MSGroup>

              <MSGroup title="轻量 C++ 推理引擎（零 PyTorch · 完整校验后再就绪）">
                {(() => {
                  const rt = localModels?.runtime;
                  const isRtDownloading = Boolean(rt && (rt.downloading || rt.status === "downloading"));
                  const omniDownloading = isRtDownloading && rt?.target === "llama_omni";
                  const llamaDownloading = isRtDownloading && rt?.target === "llama_cpp";
                  const omniReady = !omniDownloading && Boolean(rt?.hasFullDuplexOmni);
                  const llamaReady = !llamaDownloading && Boolean(rt?.hasLlamaServer);
                  return (
                    <div className="ms-row-col">
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
                        <MSBadge tone={omniDownloading ? "sky" : omniReady ? "emerald" : "amber"}>
                          {omniDownloading
                            ? "llama-omni-server 下载中..."
                            : omniReady
                              ? "llama-omni-server 已就绪"
                              : "llama-omni-server 未安装"}
                        </MSBadge>
                        <MSBadge tone={llamaDownloading ? "sky" : llamaReady ? "emerald" : "neutral"}>
                          {llamaDownloading
                            ? "llama-server 下载中..."
                            : llamaReady
                              ? "llama-server 已就绪"
                              : "llama-server 未安装"}
                        </MSBadge>
                        {isRtDownloading && rt?.activeMirror && (
                          <MSBadge tone="indigo">节点：{rt.activeMirror}</MSBadge>
                        )}
                      </div>

                      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                        <select
                          className="ms-select"
                          style={{ width: 260 }}
                          disabled={isRtDownloading}
                          value={runtimeMirrorChoice}
                          onChange={(e) => {
                            const nextVal = e.target.value;
                            setRuntimeMirrorChoice(nextVal);
                            if (nextVal !== "custom") {
                              void applyRuntimeMirror(nextVal);
                            }
                          }}
                        >
                          {RUNTIME_MIRROR_PRESETS.map((p) => (
                            <option key={p.id} value={p.id}>
                              {p.label}
                            </option>
                          ))}
                        </select>

                        {runtimeMirrorChoice === "custom" && (
                          <>
                            <input
                              className="ms-input is-mono"
                              style={{ flex: 1, minWidth: 200 }}
                              disabled={isRtDownloading}
                              value={customMirrorInput}
                              onChange={(e) => setCustomMirrorInput(e.target.value)}
                              placeholder="自定义镜像前缀，如 https://cdn.gh-proxy.com/"
                            />
                            <MSButton
                              variant="secondary"
                              disabled={isRtDownloading || !customMirrorInput.trim()}
                              onClick={() => void applyRuntimeMirror(customMirrorInput.trim())}
                            >
                              应用镜像
                            </MSButton>
                          </>
                        )}
                      </div>

                      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                        {isRtDownloading ? (
                          <MSButton
                            variant="secondary"
                            icon={<MSIcons.Close size={13} />}
                            onClick={() => void clientRef.current.cancelLocalRuntimeDownload()}
                          >
                            取消引擎下载
                          </MSButton>
                        ) : (
                          <>
                            <MSButton
                              variant="primary"
                              icon={<MSIcons.Download size={13} />}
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
                            </MSButton>

                            <select
                              className="ms-select"
                              style={{ width: 190 }}
                              value={runtimeBackend}
                              onChange={(e) => setRuntimeBackend(e.target.value === "vulkan" ? "vulkan" : "cuda")}
                            >
                              <option value="cuda">CUDA 12.4（RTX 推荐）</option>
                              <option value="vulkan">Vulkan（通用 GPU）</option>
                            </select>

                            <MSButton
                              variant="secondary"
                              icon={<MSIcons.Download size={13} />}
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
                            </MSButton>
                          </>
                        )}

                        <MSButton
                          variant="ghost"
                          onClick={() =>
                            void window.skydiveBridge?.openExternalUrl(
                              rt?.omniReleasesUrl || "https://github.com/tc-mb/llama.cpp-omni/releases"
                            )
                          }
                        >
                          发布页 →
                        </MSButton>
                      </div>

                      {isRtDownloading && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                          <MSProgressBar value={rt?.progress ?? 0} />
                          <span className="ms-field-hint">{rt?.message || "正在下载并校验运行库..."}</span>
                        </div>
                      )}
                      {!isRtDownloading && rt?.message && (
                        <span
                          className="ms-field-hint"
                          style={{ color: rt.status === "error" ? "var(--ms-rose)" : "var(--ms-muted)" }}
                        >
                          {rt.message}
                        </span>
                      )}
                    </div>
                  );
                })()}
              </MSGroup>

              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <MSBadge tone="sky">
                    显存：{localModels?.hardware.totalVramGb || 0} GB ({localModels?.hardware.gpuCount || 0} 卡)
                  </MSBadge>
                  <MSBadge tone="neutral">可用磁盘：{localModels?.freeDiskGb || 0} GB</MSBadge>
                  {localModels?.hardware.gpus.map((g, i) => (
                    <span key={i} className="ms-field-hint">
                      {g.name} ({g.vramGb}GB)
                    </span>
                  ))}
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <select
                    className="ms-select"
                    style={{ width: 175 }}
                    value={settings.localModelSource}
                    onChange={(e) =>
                      setSettings((p) => ({
                        ...p,
                        localModelSource: e.target.value as "modelscope" | "huggingface",
                      }))
                    }
                  >
                    <option value="modelscope">ModelScope（国内高速）</option>
                    <option value="huggingface">HuggingFace 官方源</option>
                  </select>
                  <MSButton
                    variant="secondary"
                    icon={<MSIcons.Refresh size={13} className={modelsLoading ? "ms-spin" : undefined} />}
                    onClick={() => void refreshLocalModels()}
                  >
                    刷新
                  </MSButton>
                </div>
              </div>

              {modelNotice && <MSBanner tone="info">{modelNotice}</MSBanner>}
              {modelsError && <MSBanner tone="error">{modelsError}</MSBanner>}

              {localModels?.models.map((m) => {
                const isDownloading = m.status === "downloading";
                const isFullDuplex = m.role === "full_duplex_voice";
                const customRepoVal = (customRepos[m.id] || "").trim();
                const activeRepoLabel =
                  (settings.localModelSource === "modelscope" ? m.modelscope_repo : m.huggingface_repo) ||
                  customRepoVal ||
                  "未配置默认仓";
                const fitTone =
                  m.vramFit === "recommended" ? "emerald" : m.vramFit === "compatible" ? "amber" : "rose";
                const fitText =
                  m.vramFit === "recommended"
                    ? "显存充裕"
                    : m.vramFit === "compatible"
                      ? "显存兼容"
                      : `需 >= ${m.min_vram_gb}GB`;

                return (
                  <MSGroup
                    key={m.id}
                    title={`${m.vendor} · ~${m.estimated_disk_gb} GB · ${m.modalities.join(" / ")}`}
                  >
                    <div className="ms-row-col">
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <span style={{ fontSize: 14, fontWeight: 600 }}>{m.name}</span>
                        <MSBadge tone={isFullDuplex ? "emerald" : "sky"}>
                          {isFullDuplex ? "全双工语音" : "本地 VLM"}
                        </MSBadge>
                        <MSBadge tone="indigo">{m.params}</MSBadge>
                        {m.quant && <MSBadge tone="neutral">GGUF · {m.quant}</MSBadge>}
                        <MSBadge tone={fitTone}>{fitText}</MSBadge>
                        {m.installed && !isDownloading && <MSBadge tone="emerald">已下载</MSBadge>}
                        {m.serving && (
                          <MSBadge
                            tone={
                              m.serveState?.status === "ready"
                                ? "emerald"
                                : m.serveState?.status === "error"
                                  ? "rose"
                                  : "sky"
                            }
                          >
                            {m.serveState?.status === "ready"
                              ? `已就绪 · ${m.serveState.device || "GPU"}`
                              : m.serveState?.status === "error"
                                ? "加载失败"
                                : `加载显存 ${Math.round((m.serveState?.progress ?? 0.1) * 100)}%`}
                          </MSBadge>
                        )}
                      </div>

                      <span style={{ fontSize: 12.5, color: "var(--ms-secondary)" }}>{m.description}</span>
                      <span className="ms-field-hint ms-mono">{activeRepoLabel}</span>

                      {m.serving && m.serveState && m.serveState.status !== "ready" && m.serveState.status !== "error" && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                          <MSProgressBar value={Math.max(0.05, Math.min(0.99, m.serveState.progress ?? 0.1))} />
                          <span className="ms-field-hint">
                            {m.serveState.stage || "正在加载权重..."}（
                            {Math.round((m.serveState.progress ?? 0.1) * 100)}%）
                            {typeof m.serveState.elapsedSec === "number"
                              ? ` · ${m.serveState.elapsedSec.toFixed(1)}s`
                              : ""}
                          </span>
                        </div>
                      )}

                      {m.custom_repo_required && !m.installed && !isDownloading && (
                        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                          <input
                            className="ms-input is-mono"
                            style={{ flex: 1, minWidth: 220 }}
                            value={customRepos[m.id] || ""}
                            onChange={(e) => setCustomRepos((prev) => ({ ...prev, [m.id]: e.target.value }))}
                            placeholder="自定义 GGUF 仓库 ID（如 org/model-gguf）"
                          />
                          <MSButton
                            variant="secondary"
                            disabled={!customRepoVal}
                            icon={<MSIcons.Download size={13} />}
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
                          </MSButton>
                          <MSButton
                            variant="primary"
                            icon={<MSIcons.Folder size={13} />}
                            onClick={() => void handleImportLocalGguf(m.id, m.localDir)}
                          >
                            导入本地 .gguf
                          </MSButton>
                        </div>
                      )}

                      {(isDownloading || m.progress > 0) && !m.installed && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                          <MSProgressBar value={m.progress} />
                          <span className="ms-field-hint">
                            {m.message || `${formatBytes(m.downloadedBytes)} / ${formatBytes(m.totalBytes)}`}
                            {m.speedBps > 0 ? ` · ${formatBytes(m.speedBps)}/s` : ""}
                          </span>
                        </div>
                      )}

                      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                        <span className="ms-field-hint ms-mono" style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                          {m.localDir}
                        </span>
                        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                          {!m.custom_repo_required && !m.installed && !isDownloading && (
                            <>
                              <MSButton
                                variant="primary"
                                icon={<MSIcons.Download size={13} />}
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
                              </MSButton>
                              <MSButton
                                variant="secondary"
                                icon={<MSIcons.Folder size={13} />}
                                onClick={() => void handleImportLocalGguf(m.id, m.localDir)}
                              >
                                导入 .gguf
                              </MSButton>
                            </>
                          )}
                          {isDownloading && (
                            <MSButton
                              variant="secondary"
                              icon={<MSIcons.Close size={13} />}
                              onClick={() => void clientRef.current.cancelLocalModelDownload(m.id)}
                            >
                              暂停
                            </MSButton>
                          )}
                          {m.installed && !m.serving && (
                            <MSButton
                              variant="primary"
                              icon={<MSIcons.Play size={12} />}
                              onClick={() => void handleServeLocalModel(m)}
                            >
                              {isFullDuplex ? "启动全双工并接入" : "启动并设为执行大脑"}
                            </MSButton>
                          )}
                          {m.serving && (
                            <MSButton
                              variant="secondary"
                              icon={<MSIcons.StopSquare size={10} />}
                              onClick={async () => {
                                await clientRef.current.stopLocalModelServer();
                                void refreshLocalModels();
                              }}
                            >
                              停止服务
                            </MSButton>
                          )}
                          {(m.installed || m.downloadedBytes > 0) && !isDownloading && (
                            <MSButton
                              variant="ghost"
                              icon={<MSIcons.Trash size={13} />}
                              onClick={async () => {
                                await clientRef.current.deleteLocalModel(m.id);
                                void refreshLocalModels();
                              }}
                            >
                              删除
                            </MSButton>
                          )}
                        </div>
                      </div>
                    </div>
                  </MSGroup>
                );
              })}
            </>
          )}

          {/* TAB 4: 常规、安全与快捷键 */}
          {tab === "general" && (
            <>
              <MSGroup title="运行时连接与坐标">
                <div className="ms-row-col">
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                    <MSField label="Python Sidecar 状态">
                      <div style={{ display: "flex", gap: 8 }}>
                        <input className="ms-input is-mono" style={{ flex: 1 }} readOnly value={sidecarStateText} />
                        <MSButton
                          variant="secondary"
                          icon={<MSIcons.Refresh size={13} />}
                          onClick={() => void window.skydiveBridge?.restartSidecar()}
                        >
                          重启
                        </MSButton>
                      </div>
                    </MSField>

                    <MSField label="高 DPI 坐标模式（Windows）">
                      <select
                        className="ms-select"
                        value={settings.dpiMode}
                        onChange={(e) =>
                          setSettings((p) => ({ ...p, dpiMode: e.target.value as AppSettings["dpiMode"] }))
                        }
                      >
                        <option value="per_monitor_v2">per_monitor_v2（推荐）</option>
                        <option value="system">system</option>
                        <option value="auto">auto</option>
                      </select>
                    </MSField>
                  </div>
                </div>
              </MSGroup>

              <MSGroup title="全局快捷键">
                <div className="ms-row-col">
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                    <MSField label="语音唤醒 / 暂停快捷键">
                      <input
                        className="ms-input is-mono"
                        value={settings.wakeHotkey}
                        onChange={(e) => setSettings((p) => ({ ...p, wakeHotkey: e.target.value }))}
                      />
                    </MSField>
                    <MSField label="全局急停快捷键 (Abort)">
                      <input
                        className="ms-input is-mono"
                        value={settings.abortHotkey}
                        onChange={(e) => setSettings((p) => ({ ...p, abortHotkey: e.target.value }))}
                      />
                    </MSField>
                  </div>
                </div>
              </MSGroup>

              <MSGroup title="行为与安全">
                <div className="ms-row">
                  <MSSwitch
                    checked={settings.virtualCursor}
                    onChange={(checked) => setSettings((p) => ({ ...p, virtualCursor: checked }))}
                    label="显示透明覆盖层虚拟 AI 光标与字幕"
                    description="执行点击/输入时以 MiniSkydive 靛蓝指针和底部胶囊提示进度"
                  />
                </div>
                <div className="ms-row">
                  <MSSwitch
                    checked={settings.safetyConfirmEnabled}
                    onChange={(checked) => setSettings((p) => ({ ...p, safetyConfirmEnabled: checked }))}
                    label="高危操作安全审批拦截"
                    description="检测到删除、付款、发送等高危动作时弹出确认窗"
                  />
                </div>
                <div className="ms-row">
                  <MSSwitch
                    checked={settings.dryRun}
                    onChange={(checked) => setSettings((p) => ({ ...p, dryRun: checked }))}
                    label="仅演练模式（Dry-Run）"
                    description="只规划与显示虚拟光标，不向系统注入真实键鼠事件"
                  />
                </div>
              </MSGroup>
            </>
          )}
        </div>
      </main>
    </div>
  );
}
