import React, { useEffect, useRef, useState } from "react";
import {
  Badge,
  Body1,
  Button,
  Caption1,
  Card,
  CardHeader,
  Divider,
  Dropdown,
  Field,
  Input,
  MessageBar,
  MessageBarBody,
  Option,
  ProgressBar,
  Spinner,
  Subtitle2,
  Switch,
  Tab,
  TabList,
  Title3,
  tokens,
} from "@fluentui/react-components";
import {
  ArrowSyncRegular,
  CheckmarkRegular,
  CloudArrowDownRegular,
  DeleteRegular,
  DismissRegular,
  FolderOpenRegular,
  FolderRegular,
  PersonKeyRegular,
  PlayRegular,
  SignOutRegular,
  SparkleRegular,
  StopRegular,
} from "@fluentui/react-icons";
import {
  DEFAULT_APP_SETTINGS,
  type AntigravityAuthStatus,
  type AppSettings,
  type LocalModelEntry,
  type LocalModelsResponse,
  type RealtimeProviderId,
} from "../../shared/protocol";
import { REALTIME_PRESETS } from "../realtime/manager";
import { SidecarClient } from "../sidecar/client";

type SettingsTab = "general" | "antigravity" | "realtime" | "local_models";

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

export function SettingsWindow({ isDark }: { isDark: boolean }) {
  const [tab, setTab] = useState<SettingsTab>("antigravity");
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_APP_SETTINGS);
  const [savedBanner, setSavedBanner] = useState<string | null>(null);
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

  const clientRef = useRef<SidecarClient>(new SidecarClient(DEFAULT_APP_SETTINGS.sidecarUrl));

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
        if (st) setSidecarStateText(`${st.state} (${st.url}${st.pid ? ` · PID ${st.pid}` : ""})`);
      });
      unsubs.push(
        window.skydiveBridge.onSidecarStatus((st) => {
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
    setSavedBanner("配置已保存并实时同步到 Python Sidecar。");
    window.setTimeout(() => setSavedBanner(null), 3500);
  };

  const handleAgyLogin = async (methodId = "oauth-personal") => {
    setAgyLoading(true);
    try {
      const res = await clientRef.current.startAntigravityLogin(methodId);
      setAgyStatus(res.status);
      if (res.loginUrl) {
        void window.skydiveBridge?.openExternalUrl(res.loginUrl);
      }
      // 轮询 ACP 登录态直至浏览器 OAuth 回调完成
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
          // 本地 VLM 仅提供 OpenAI HTTP 接口，避免误连到全双工 WebSocket；如当前选了 local_omni 自动切回本地 SenseVoice ASR
          realtimeProvider:
            settings.realtimeProvider === "local_omni" ? "local_asr_fallback" : settings.realtimeProvider,
        };
        setModelNotice(
          `本地 VLM 引擎 llama-server 已启动（${openaiBase}），已自动设为 System 2 执行大脑（可搭配内置 SenseVoice 本地语音使用），正在加载显存...`
        );
      }
      setSettings(next);
      await handleSave(next);
      void refreshLocalModels();

      // 轮询显存加载进度直至模型就绪或报错（800ms 刷新一次，实时显示加载阶段与百分比）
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
              setModelsError(`本地模型加载失败：${cur?.serveState?.error || "请检查显存或 CUDA 驱动"}`);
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

  return (
    <div
      style={{
        height: "100%",
        width: "100%",
        display: "flex",
        flexDirection: "column",
        background: isDark ? "rgba(0, 0, 0, 0.04)" : "rgba(255, 255, 255, 0.12)",
      }}
    >
      {/* Windows 11 原生 Mica 融合标题栏 */}
      <div className="mica-titlebar drag-region">
        <SparkleRegular style={{ color: tokens.colorBrandForeground1, fontSize: 16 }} />
        <Caption1 style={{ fontWeight: 600 }}>MiniSkydive 设置</Caption1>
      </div>

      <div
        className="win-settings-scroll"
        style={{ padding: "8px 26px 24px 26px", display: "flex", flexDirection: "column", gap: 16 }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div>
            <Title3>MiniSkydive 设置中心</Title3>
            <Caption1 style={{ display: "block", color: tokens.colorNeutralForeground3 }}>
              Windows 11 原生 Fluent UI (Mica) · Python Sidecar 引擎 · Antigravity ACP · 全双工语音
            </Caption1>
          </div>
          <Button appearance="primary" icon={<CheckmarkRegular />} onClick={() => void handleSave()}>
            保存并立即生效
          </Button>
        </div>

      {savedBanner && (
        <MessageBar intent="success">
          <MessageBarBody>{savedBanner}</MessageBarBody>
        </MessageBar>
      )}

      <TabList selectedValue={tab} onTabSelect={(_ev, d) => setTab(d.value as SettingsTab)}>
        <Tab value="antigravity">Antigravity ACP 与执行大脑</Tab>
        <Tab value="realtime">实时语音前台 (云端/本地)</Tab>
        <Tab value="local_models">本地模型下载 (Omni)</Tab>
        <Tab value="general">常规与快捷键</Tab>
      </TabList>

      <Divider style={{ flex: "0 0 auto" }} />

      {/* TAB 1: Antigravity ACP 登录 & 执行大脑 */}
      {tab === "antigravity" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
          <Card>
            <CardHeader
              header={<Subtitle2>Antigravity ACP 独立登录（agy acp 标准协议）</Subtitle2>}
              description={
                <Caption1>
                  通过官方 agy acp --stdio 标准协议接入，使用独立隔离数据目录，绝不读取外部 IDE / App 登录态；请点击下方按钮完成显式 OAuth 登录。
                </Caption1>
              }
              action={
                <Button
                  appearance="subtle"
                  icon={<ArrowSyncRegular />}
                  disabled={agyLoading}
                  onClick={() => void refreshAntigravity(true)}
                >
                  刷新状态
                </Button>
              }
            />
            <div style={{ display: "flex", flexDirection: "column", gap: 10, paddingTop: 6 }}>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
                <Badge appearance="tint" color={agyStatus?.loggedIn ? "success" : "warning"}>
                  {agyStatus?.loggedIn ? "ACP 已登录" : "ACP 未登录"}
                </Badge>
                <Badge appearance="outline" color={agyStatus?.cliInstalled ? "informative" : "subtle"}>
                  agy-acp: {agyStatus?.cliInstalled ? agyStatus.agentVersion || "已就绪" : "未检测到 agy"}
                </Badge>
                <Badge appearance="outline" color="subtle">
                  隔离目录：{agyStatus?.appDataDir || "miniskydive-acp"}
                </Badge>
                {agyLoading && <Spinner size="tiny" />}
              </div>

              {agyStatus?.statusMessage && (
                <Caption1 style={{ color: tokens.colorNeutralForeground2 }}>{agyStatus.statusMessage}</Caption1>
              )}

              {agyStatus?.lastError && (
                <MessageBar intent="warning">
                  <MessageBarBody>{agyStatus.lastError}</MessageBarBody>
                </MessageBar>
              )}

              <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                {!agyStatus?.loggedIn ? (
                  <Button
                    appearance="primary"
                    icon={<PersonKeyRegular />}
                    disabled={agyLoading || !agyStatus?.cliInstalled || Boolean(agyStatus?.loginInProgress)}
                    onClick={() => void handleAgyLogin("oauth-personal")}
                  >
                    {agyStatus?.loginInProgress ? "正在浏览器中完成 ACP 登录..." : "通过 ACP 登录 Google 账号"}
                  </Button>
                ) : (
                  <Button
                    appearance="secondary"
                    icon={<SignOutRegular />}
                    disabled={agyLoading}
                    onClick={() => void handleAgyLogout()}
                  >
                    退出 ACP 登录
                  </Button>
                )}
              </div>

              {agyStatus?.loginUrl && (
                <Caption1>
                  若浏览器未自动弹出，可手动打开授权链接：{" "}
                  <a
                    href="#open"
                    onClick={(e) => {
                      e.preventDefault();
                      void window.skydiveBridge?.openExternalUrl(agyStatus.loginUrl!);
                    }}
                  >
                    {agyStatus.loginUrl}
                  </a>
                </Caption1>
              )}
            </div>
          </Card>

          <Card>
            <CardHeader header={<Subtitle2>System 2 后台执行大脑路由</Subtitle2>} />
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, paddingTop: 6 }}>
              <Field label="后端驱动模式">
                <Dropdown
                  value={
                    settings.backendProvider === "openai_compat"
                      ? "OpenAI 兼容视觉模型 (Qwen-VL / Claude / GPT / UI-TARS)"
                      : "Antigravity ACP（标准 agy acp 协议 · 独立登录）"
                  }
                  selectedOptions={[settings.backendProvider === "openai_compat" ? "openai_compat" : "agy_acp"]}
                  onOptionSelect={(_e, d) =>
                    setSettings((p) => ({
                      ...p,
                      backendProvider: d.optionValue as AppSettings["backendProvider"],
                    }))
                  }
                >
                  <Option value="agy_acp">Antigravity ACP（标准 agy acp 协议 · 独立登录）</Option>
                  <Option value="openai_compat">OpenAI 兼容视觉模型 (Qwen-VL / Claude / GPT / UI-TARS)</Option>
                </Dropdown>
              </Field>

              <Field label="Antigravity ACP 模型选择">
                <Dropdown
                  value={settings.antigravityModel}
                  selectedOptions={[settings.antigravityModel]}
                  onOptionSelect={(_e, d) =>
                    setSettings((p) => ({ ...p, antigravityModel: String(d.optionValue || "gemini-4-neon") }))
                  }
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
                    <Option key={m.id} value={m.id}>
                      {m.label}
                    </Option>
                  ))}
                </Dropdown>
              </Field>

              <Field label="OpenAI 兼容 VLM Endpoint（备用/自建）">
                <Input
                  value={settings.vlmEndpoint}
                  onChange={(_e, d) => setSettings((p) => ({ ...p, vlmEndpoint: d.value }))}
                />
              </Field>

              <Field label="OpenAI 兼容 VLM 模型名">
                <Input
                  value={settings.vlmModel}
                  onChange={(_e, d) => setSettings((p) => ({ ...p, vlmModel: d.value }))}
                />
              </Field>

              <Field label="OpenAI 兼容 VLM API Key（使用 ACP 登录时无需填写）" style={{ gridColumn: "1 / -1" }}>
                <Input
                  type="password"
                  value={settings.vlmApiKey}
                  onChange={(_e, d) => setSettings((p) => ({ ...p, vlmApiKey: d.value }))}
                  placeholder="sk-..."
                />
              </Field>
            </div>
          </Card>
        </div>
      )}

      {/* TAB 2: 上层实时语音前台 */}
      {tab === "realtime" && (
        <Card>
          <CardHeader
            header={<Subtitle2>全双工实时语音前台（内置 Chromium 原生 AEC 回声消除）</Subtitle2>}
            description={
              <Caption1>
                所有工具调用（run_cua / steer_cua / stop_cua / confirm_cua）均异步非阻塞执行，不会卡住语音对话。
              </Caption1>
            }
          />
          <div style={{ display: "flex", flexDirection: "column", gap: 12, paddingTop: 8 }}>
            <Field label="前台语音模型服务">
              <Dropdown
                value={REALTIME_PRESETS[settings.realtimeProvider].label}
                selectedOptions={[settings.realtimeProvider]}
                onOptionSelect={(_e, d) => handleRealtimePresetChange(d.optionValue as RealtimeProviderId)}
              >
                {(Object.keys(REALTIME_PRESETS) as RealtimeProviderId[]).map((pid) => (
                  <Option key={pid} value={pid}>
                    {REALTIME_PRESETS[pid].label}
                  </Option>
                ))}
              </Dropdown>
            </Field>

            <Caption1 style={{ color: tokens.colorNeutralForeground3 }}>
              {REALTIME_PRESETS[settings.realtimeProvider].note}
            </Caption1>

            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
              <Field label="Realtime WebSocket 地址">
                <Input
                  value={
                    settings.realtimeProvider === "local_omni"
                      ? settings.localOmniEndpoint
                      : settings.realtimeEndpoint
                  }
                  onChange={(_e, d) =>
                    setSettings((p) =>
                      p.realtimeProvider === "local_omni"
                        ? { ...p, localOmniEndpoint: d.value }
                        : { ...p, realtimeEndpoint: d.value }
                    )
                  }
                />
              </Field>

              <Field label="模型名称">
                <Input
                  value={settings.realtimeModel}
                  onChange={(_e, d) => setSettings((p) => ({ ...p, realtimeModel: d.value }))}
                />
              </Field>

              <Field label="Realtime API Key（本地模型 / ASR 回退可留空）">
                <Input
                  type="password"
                  value={settings.realtimeApiKey}
                  onChange={(_e, d) => setSettings((p) => ({ ...p, realtimeApiKey: d.value }))}
                  placeholder="输入百炼 / 智谱 / OpenAI / Gemini API Key"
                />
              </Field>

              <Field label="语音音色">
                <Input
                  value={settings.realtimeVoice}
                  onChange={(_e, d) => setSettings((p) => ({ ...p, realtimeVoice: d.value }))}
                />
              </Field>
            </div>

            <div style={{ display: "flex", alignItems: "center", gap: 24 }}>
              <Switch
                checked={settings.sendScreenFramesToRealtime}
                onChange={(_e, d) => setSettings((p) => ({ ...p, sendScreenFramesToRealtime: d.checked }))}
                label="从 Python Sidecar 转发低频屏幕帧（~1 FPS）给多模态前台"
              />
            </div>
          </div>
        </Card>
      )}

      {/* TAB 3: 本地全模态模型下载管理 */}
      {tab === "local_models" && (
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <Card>
            <CardHeader
              header={<Subtitle2>模型存储目录</Subtitle2>}
              description={
                <Caption1>
                  支持自定义本地模型下载与存放路径（例如切换到剩余空间更大的数据盘），修改后自动持久化并刷新可用空间。
                </Caption1>
              }
            />
            <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 4 }}>
              <Input
                style={{ flex: 1 }}
                value={modelsDirInput}
                onChange={(_e, d) => setModelsDirInput(d.value)}
                placeholder="例如 F:\models\MiniSkydive"
              />
              <Button
                appearance="secondary"
                icon={<FolderRegular />}
                onClick={() => void handleBrowseModelsDir()}
              >
                浏览文件夹
              </Button>
              <Button
                appearance="primary"
                disabled={!modelsDirInput.trim() || modelsDirInput.trim() === localModels?.modelsRoot}
                onClick={() => void applyModelsRoot(modelsDirInput)}
              >
                应用路径
              </Button>
              <Button
                appearance="subtle"
                icon={<FolderOpenRegular />}
                disabled={!modelsDirInput.trim()}
                onClick={() => void window.skydiveBridge?.openLocalPath(modelsDirInput)}
              >
                打开目录
              </Button>
            </div>
          </Card>

          <Card>
            {(() => {
              const rt = localModels?.runtime;
              const isRtDownloading = Boolean(rt && (rt.downloading || rt.status === "downloading"));
              const omniDownloading = isRtDownloading && rt?.target === "llama_omni";
              const llamaDownloading = isRtDownloading && rt?.target === "llama_cpp";
              const omniReady = !omniDownloading && Boolean(rt?.hasFullDuplexOmni);
              const llamaReady = !llamaDownloading && Boolean(rt?.hasLlamaServer);
              return (
                <>
                  <CardHeader
                    header={
                      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                        <Subtitle2>轻量 C++ 推理引擎（零 PyTorch · 完整校验后再就绪）</Subtitle2>
                        <Badge
                          appearance="tint"
                          color={omniDownloading ? "informative" : omniReady ? "success" : "warning"}
                        >
                          {omniDownloading
                            ? "全双工引擎 llama-omni-server 下载校验中..."
                            : omniReady
                              ? "全双工引擎 llama-omni-server 已就绪"
                              : "全双工引擎 llama-omni-server 未安装"}
                        </Badge>
                        <Badge
                          appearance="tint"
                          color={llamaDownloading ? "informative" : llamaReady ? "success" : "subtle"}
                        >
                          {llamaDownloading
                            ? "通用引擎 llama-server 下载校验中..."
                            : llamaReady
                              ? "通用 GGUF 引擎 llama-server 已就绪"
                              : "通用 GGUF 引擎 llama-server 未安装"}
                        </Badge>
                      </div>
                    }
                    description={
                      <Caption1>
                        MiniCPM-o 4.5 全双工语音需安装 `llama-omni-server`（自动从 Comni 官方包提取可执行文件与 CUDA DLL）；Qwen3-Omni 与自定义 GGUF 需安装通用 `llama-server`（CUDA 12.4 / Vulkan，全部压缩包解压并校验 DLL 后才会标为已就绪）。
                      </Caption1>
                    }
                  />
                  <div style={{ display: "flex", flexDirection: "column", gap: 10, marginTop: 4 }}>
                    <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                      <Caption1 style={{ color: tokens.colorNeutralForeground2 }}>下载加速源：</Caption1>
                      <Dropdown
                        style={{ minWidth: 270 }}
                        disabled={isRtDownloading}
                        value={
                          RUNTIME_MIRROR_PRESETS.find((p) => p.id === runtimeMirrorChoice)?.label ||
                          "自动国内加速镜像（推荐 · 失败自动回退）"
                        }
                        selectedOptions={[runtimeMirrorChoice]}
                        onOptionSelect={(_e, d) => {
                          const nextVal = String(d.optionValue || "auto");
                          setRuntimeMirrorChoice(nextVal);
                          if (nextVal !== "custom") {
                            void applyRuntimeMirror(nextVal);
                          }
                        }}
                      >
                        {RUNTIME_MIRROR_PRESETS.map((p) => (
                          <Option key={p.id} value={p.id}>
                            {p.label}
                          </Option>
                        ))}
                      </Dropdown>

                      {runtimeMirrorChoice === "custom" && (
                        <>
                          <Input
                            style={{ minWidth: 220, flex: 1 }}
                            disabled={isRtDownloading}
                            value={customMirrorInput}
                            onChange={(_e, d) => setCustomMirrorInput(d.value)}
                            placeholder="输入自定义镜像前缀，如 https://cdn.gh-proxy.com/"
                          />
                          <Button
                            appearance="secondary"
                            disabled={isRtDownloading || !customMirrorInput.trim()}
                            onClick={() => void applyRuntimeMirror(customMirrorInput.trim())}
                          >
                            应用镜像
                          </Button>
                        </>
                      )}

                      {isRtDownloading && rt?.activeMirror && (
                        <Badge appearance="outline" color="informative">
                          当前节点：{rt.activeMirror}
                        </Badge>
                      )}
                    </div>

                    <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                      {isRtDownloading ? (
                        <Button
                          appearance="secondary"
                          icon={<DismissRegular />}
                          onClick={() => void clientRef.current.cancelLocalRuntimeDownload()}
                        >
                          取消引擎下载
                        </Button>
                      ) : (
                        <>
                          <Button
                            appearance="primary"
                            icon={<CloudArrowDownRegular />}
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
                            {omniReady ? "重新安装 llama-omni-server（全双工）" : "按需安装 llama-omni-server（MiniCPM-o 全双工）"}
                          </Button>

                          <Dropdown
                            style={{ minWidth: 205 }}
                            value={runtimeBackend === "cuda" ? "CUDA 12.4（NVIDIA RTX 推荐）" : "Vulkan（通用 GPU 加速）"}
                            selectedOptions={[runtimeBackend]}
                            onOptionSelect={(_e, d) => setRuntimeBackend(d.optionValue === "vulkan" ? "vulkan" : "cuda")}
                          >
                            <Option value="cuda">CUDA 12.4（NVIDIA RTX 推荐）</Option>
                            <Option value="vulkan">Vulkan（通用 GPU 加速）</Option>
                          </Dropdown>

                          <Button
                            appearance="secondary"
                            icon={<CloudArrowDownRegular />}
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
                            {llamaReady ? "更新 llama-server（通用 GGUF）" : "按需下载 llama-server（Qwen3-Omni 等）"}
                          </Button>
                        </>
                      )}

                      <Button
                        appearance="subtle"
                        onClick={() =>
                          void window.skydiveBridge?.openExternalUrl(
                            rt?.omniReleasesUrl || "https://github.com/tc-mb/llama.cpp-omni/releases"
                          )
                        }
                      >
                        打开 llama.cpp-omni 发布页
                      </Button>
                    </div>

                    {isRtDownloading && (
                      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                        <ProgressBar value={rt?.progress ?? 0} />
                        <Caption1 style={{ color: tokens.colorNeutralForeground3 }}>
                          {rt?.message || "正在下载并校验预编译 C++ 二进制及运行库..."}
                        </Caption1>
                      </div>
                    )}

                    {!isRtDownloading && rt?.message && (
                      <Caption1
                        style={{
                          color:
                            rt.status === "error"
                              ? tokens.colorPaletteRedForeground1
                              : tokens.colorNeutralForeground3,
                        }}
                      >
                        {rt.message}
                      </Caption1>
                    )}
                  </div>
                </>
              );
            })()}
          </Card>

          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 10 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <Badge appearance="tint" color="informative">
                显存：{localModels?.hardware.totalVramGb || 0} GB ({localModels?.hardware.gpuCount || 0} 卡)
              </Badge>
              <Badge appearance="outline" color="subtle">
                可用磁盘：{localModels?.freeDiskGb || 0} GB
              </Badge>
              {localModels?.hardware.gpus.map((g, i) => (
                <Caption1 key={i} style={{ color: tokens.colorNeutralForeground3 }}>
                  {g.name} ({g.vramGb}GB)
                </Caption1>
              ))}
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <Dropdown
                style={{ minWidth: 180 }}
                value={settings.localModelSource === "modelscope" ? "ModelScope（国内高速）" : "HuggingFace 官方源"}
                selectedOptions={[settings.localModelSource]}
                onOptionSelect={(_e, d) =>
                  setSettings((p) => ({
                    ...p,
                    localModelSource: d.optionValue as "modelscope" | "huggingface",
                  }))
                }
              >
                <Option value="modelscope">ModelScope（国内高速）</Option>
                <Option value="huggingface">HuggingFace 官方源</Option>
              </Dropdown>
              <Button appearance="subtle" icon={<ArrowSyncRegular />} onClick={() => void refreshLocalModels()}>
                刷新
              </Button>
            </div>
          </div>

          {modelNotice && (
            <MessageBar intent="info">
              <MessageBarBody>{modelNotice}</MessageBarBody>
            </MessageBar>
          )}

          {modelsError && (
            <MessageBar intent="error">
              <MessageBarBody>{modelsError}</MessageBarBody>
            </MessageBar>
          )}

          {modelsLoading && !localModels && <Spinner label="正在读取本地模型目录与显卡信息..." />}

          {localModels?.models.map((m) => {
            const isDownloading = m.status === "downloading";
            const isFullDuplex = m.role === "full_duplex_voice";
            const customRepoVal = (customRepos[m.id] || "").trim();
            const activeRepoLabel =
              (settings.localModelSource === "modelscope" ? m.modelscope_repo : m.huggingface_repo) ||
              (customRepoVal || "未配置默认仓（请填写自定义 GGUF 仓库或导入本地 .gguf）");
            const fitBadge =
              m.vramFit === "recommended"
                ? { text: "显存充裕 · 推荐", color: "success" as const }
                : m.vramFit === "compatible"
                  ? { text: "显存兼容（建议量化）", color: "warning" as const }
                  : { text: `需 >= ${m.min_vram_gb}GB 显存`, color: "danger" as const };

            return (
              <Card key={m.id}>
                <CardHeader
                  header={
                    <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                      <Subtitle2>{m.name}</Subtitle2>
                      <Badge appearance="tint" color={isFullDuplex ? "success" : "informative"}>
                        {isFullDuplex ? "全双工语音前台" : "本地 VLM 后端"}
                      </Badge>
                      <Badge appearance="tint" color="brand">
                        {m.params}
                      </Badge>
                      {m.quant && (
                        <Badge appearance="outline" color="informative">
                          GGUF · {m.quant}
                        </Badge>
                      )}
                      <Badge appearance="tint" color={fitBadge.color}>
                        {fitBadge.text}
                      </Badge>
                      {m.installed && !isDownloading && (
                        <Badge appearance="filled" color="success">
                          已下载
                        </Badge>
                      )}
                      {m.serving && (
                        <Badge
                          appearance="filled"
                          color={
                            m.serveState?.status === "ready"
                              ? "success"
                              : m.serveState?.status === "error"
                                ? "danger"
                                : "informative"
                          }
                        >
                          {m.serveState?.status === "ready"
                            ? `已就绪 · ${m.serveState.device || "CUDA"}`
                            : m.serveState?.status === "error"
                              ? "加载失败"
                              : `正在加载显存 ${Math.round((m.serveState?.progress ?? 0.1) * 100)}%`}
                        </Badge>
                      )}
                    </div>
                  }
                  description={
                    <Caption1>
                      {m.vendor} · 预计磁盘 ~{m.estimated_disk_gb} GB · 模态：{m.modalities.join(" / ")} ·{" "}
                      {activeRepoLabel}
                    </Caption1>
                  }
                />

                <Body1 style={{ fontSize: 13 }}>{m.description}</Body1>

                {m.serving && m.serveState && m.serveState.status !== "ready" && m.serveState.status !== "error" && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 4, marginTop: 4 }}>
                    <ProgressBar value={Math.max(0.05, Math.min(0.99, m.serveState.progress ?? 0.1))} />
                    <Caption1 style={{ color: tokens.colorNeutralForeground2 }}>
                      {m.serveState.stage || "正在将模型权重加载到显存..."}（
                      {Math.round((m.serveState.progress ?? 0.1) * 100)}%）
                      {typeof m.serveState.elapsedSec === "number" ? ` · 已耗时 ${m.serveState.elapsedSec.toFixed(1)}s` : ""}
                    </Caption1>
                    {m.serveState.logLine && (
                      <Caption1
                        style={{
                          color: tokens.colorNeutralForeground3,
                          fontFamily: "Consolas, monospace",
                          whiteSpace: "nowrap",
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                        }}
                      >
                        {m.serveState.logLine}
                      </Caption1>
                    )}
                  </div>
                )}

                {m.custom_repo_required && !m.installed && !isDownloading && (
                  <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginTop: 4 }}>
                    <Input
                      style={{ flex: 1, minWidth: 260 }}
                      value={customRepos[m.id] || ""}
                      onChange={(_e, d) => setCustomRepos((prev) => ({ ...prev, [m.id]: d.value }))}
                      placeholder="填写自定义 ModelScope / HuggingFace GGUF 仓库 ID（如 org/model-gguf）"
                    />
                    <Button
                      appearance="secondary"
                      icon={<CloudArrowDownRegular />}
                      disabled={!customRepoVal}
                      onClick={async () => {
                        setModelsError(null);
                        const r = await clientRef.current.downloadLocalModel(
                          m.id,
                          settings.localModelSource,
                          customRepoVal
                        );
                        if (r && r.ok === false && r.error) {
                          setModelsError(r.error);
                        }
                      }}
                    >
                      从自定义仓库下载
                    </Button>
                    <Button
                      appearance="primary"
                      icon={<FolderOpenRegular />}
                      onClick={() => void handleImportLocalGguf(m.id, m.localDir)}
                    >
                      导入本地 .gguf 文件
                    </Button>
                  </div>
                )}

                {(isDownloading || m.progress > 0) && !m.installed && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                    <ProgressBar value={m.progress} />
                    <Caption1 style={{ color: tokens.colorNeutralForeground3 }}>
                      {m.message || `${formatBytes(m.downloadedBytes)} / ${formatBytes(m.totalBytes)}`}
                      {m.speedBps > 0 ? ` · ${formatBytes(m.speedBps)}/s` : ""}
                    </Caption1>
                  </div>
                )}

                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginTop: 4, gap: 8, flexWrap: "wrap" }}>
                  <Caption1 style={{ color: tokens.colorNeutralForeground3 }}>{m.localDir}</Caption1>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    {!m.custom_repo_required && !m.installed && !isDownloading && (
                      <>
                        <Button
                          appearance="primary"
                          icon={<CloudArrowDownRegular />}
                          onClick={async () => {
                            setModelsError(null);
                            const r = await clientRef.current.downloadLocalModel(m.id, settings.localModelSource);
                            if (r && r.ok === false && r.error) {
                              setModelsError(r.error);
                            }
                          }}
                        >
                          {m.downloadedBytes > 0 ? "断点续传下载" : "下载模型"}
                        </Button>
                        <Button
                          appearance="subtle"
                          icon={<FolderOpenRegular />}
                          onClick={() => void handleImportLocalGguf(m.id, m.localDir)}
                        >
                          导入本地 .gguf
                        </Button>
                      </>
                    )}
                    {isDownloading && (
                      <Button
                        appearance="secondary"
                        icon={<DismissRegular />}
                        onClick={() => void clientRef.current.cancelLocalModelDownload(m.id)}
                      >
                        暂停下载
                      </Button>
                    )}
                    {m.installed && !m.serving && (
                      <Button
                        appearance="primary"
                        icon={<PlayRegular />}
                        onClick={() => void handleServeLocalModel(m)}
                      >
                        {isFullDuplex ? "启动全双工服务并接入语音前台" : "启动本地 VLM 并设为执行大脑"}
                      </Button>
                    )}
                    {m.serving && (
                      <Button
                        appearance="secondary"
                        icon={<StopRegular />}
                        onClick={async () => {
                          await clientRef.current.stopLocalModelServer();
                          void refreshLocalModels();
                        }}
                      >
                        停止本地服务
                      </Button>
                    )}
                    {(m.installed || m.downloadedBytes > 0) && !isDownloading && (
                      <Button
                        appearance="subtle"
                        icon={<DeleteRegular />}
                        onClick={async () => {
                          await clientRef.current.deleteLocalModel(m.id);
                          void refreshLocalModels();
                        }}
                      >
                        删除
                      </Button>
                    )}
                  </div>
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {/* TAB 4: 常规、DPI 与快捷键 */}
      {tab === "general" && (
        <Card>
          <CardHeader header={<Subtitle2>Sidecar 引擎、Windows 高 DPI 与全局快捷键</Subtitle2>} />
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, paddingTop: 8 }}>
            <Field label="Python Sidecar 状态">
              <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <Input style={{ flex: 1 }} readOnly value={sidecarStateText} />
                <Button
                  appearance="secondary"
                  icon={<ArrowSyncRegular />}
                  onClick={() => void window.skydiveBridge?.restartSidecar()}
                >
                  重启引擎
                </Button>
              </div>
            </Field>

            <Field label="Windows 高 DPI 坐标模式">
              <Dropdown
                value={settings.dpiMode}
                selectedOptions={[settings.dpiMode]}
                onOptionSelect={(_e, d) =>
                  setSettings((p) => ({ ...p, dpiMode: d.optionValue as AppSettings["dpiMode"] }))
                }
              >
                <Option value="per_monitor_v2">per_monitor_v2（推荐：多屏 125%/150%/200% 零偏移）</Option>
                <Option value="system">system</Option>
                <Option value="auto">auto</Option>
              </Dropdown>
            </Field>

            <Field label="语音唤醒快捷键">
              <Input
                value={settings.wakeHotkey}
                onChange={(_e, d) => setSettings((p) => ({ ...p, wakeHotkey: d.value }))}
              />
            </Field>

            <Field label="全局急停快捷键 (Abort)">
              <Input
                value={settings.abortHotkey}
                onChange={(_e, d) => setSettings((p) => ({ ...p, abortHotkey: d.value }))}
              />
            </Field>

            <Switch
              checked={settings.virtualCursor}
              onChange={(_e, d) => setSettings((p) => ({ ...p, virtualCursor: d.checked }))}
              label="显示透明覆盖层虚拟 AI 光标"
            />

            <Switch
              checked={settings.safetyConfirmEnabled}
              onChange={(_e, d) => setSettings((p) => ({ ...p, safetyConfirmEnabled: d.checked }))}
              label="启用高危操作安全审批拦截（删除/付款/发送）"
            />

            <Switch
              checked={settings.dryRun}
              onChange={(_e, d) => setSettings((p) => ({ ...p, dryRun: d.checked }))}
              label="仅演练模式（Dry-Run：不注入真实键鼠事件）"
            />
          </div>
        </Card>
      )}
      </div>
    </div>
  );
}
