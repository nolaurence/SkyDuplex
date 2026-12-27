import React from "react";
import { Alert, Button, Card, Flex, Input, Progress, Select, Space, Spin, Tag, Typography } from "antd";
import {
  CloudDownloadOutlined,
  DeleteOutlined,
  DesktopOutlined,
  ExportOutlined,
  FolderOpenOutlined,
  FolderOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  StopOutlined,
} from "@ant-design/icons";
import type { AppSettings, LocalModelEntry, LocalModelsResponse } from "../../../shared/protocol";
import { formatBytes, RUNTIME_MIRROR_PRESETS } from "./types";

const { Text } = Typography;

export interface LocalModelsTabProps {
  settings: AppSettings;
  localModels: LocalModelsResponse | null;
  modelsDirInput: string;
  customRepos: Record<string, string>;
  runtimeBackend: "cuda" | "vulkan";
  runtimeMirrorChoice: string;
  customMirrorInput: string;
  modelsLoading: boolean;
  modelsError: string | null;
  modelNotice: string | null;
  onUpdateSettings: (updater: (prev: AppSettings) => AppSettings) => void;
  onModelsDirInputChange: (val: string) => void;
  onBrowseModelsDir: () => void;
  onApplyModelsRoot: (dir: string) => void;
  onCustomRepoChange: (modelId: string, val: string) => void;
  onRuntimeBackendChange: (val: "cuda" | "vulkan") => void;
  onRuntimeMirrorChoiceChange: (val: string) => void;
  onCustomMirrorInputChange: (val: string) => void;
  onApplyRuntimeMirror: (mirror: string) => void;
  onDownloadRuntime: (backend: "cuda" | "vulkan", target: "llama_omni" | "llama_cpp") => void;
  onCancelRuntimeDownload: () => void;
  onRefreshLocalModels: () => void;
  onDownloadLocalModel: (modelId: string, customRepo?: string) => void;
  onImportLocalGguf: (modelId: string, modelDir: string) => void;
  onCancelModelDownload: (modelId: string) => void;
  onServeLocalModel: (model: LocalModelEntry) => void;
  onStopLocalModelServer: () => void;
  onDeleteLocalModel: (modelId: string) => void;
}

export function LocalModelsTab({
  settings,
  localModels,
  modelsDirInput,
  customRepos,
  runtimeBackend,
  runtimeMirrorChoice,
  customMirrorInput,
  modelsLoading,
  modelsError,
  modelNotice,
  onUpdateSettings,
  onModelsDirInputChange,
  onBrowseModelsDir,
  onApplyModelsRoot,
  onCustomRepoChange,
  onRuntimeBackendChange,
  onRuntimeMirrorChoiceChange,
  onCustomMirrorInputChange,
  onApplyRuntimeMirror,
  onDownloadRuntime,
  onCancelRuntimeDownload,
  onRefreshLocalModels,
  onDownloadLocalModel,
  onImportLocalGguf,
  onCancelModelDownload,
  onServeLocalModel,
  onStopLocalModelServer,
  onDeleteLocalModel,
}: LocalModelsTabProps) {
  const rt = localModels?.runtime;
  const isRtDownloading = Boolean(rt && (rt.downloading || rt.status === "downloading"));
  const omniDownloading = isRtDownloading && rt?.target === "llama_omni";
  const llamaDownloading = isRtDownloading && rt?.target === "llama_cpp";
  const omniReady = !omniDownloading && Boolean(rt?.hasFullDuplexOmni);
  const llamaReady = !llamaDownloading && Boolean(rt?.hasLlamaServer);

  return (
    <>
      <Card variant="outlined" title="模型存储目录">
        <Space.Compact style={{ width: "100%" }}>
          <Input
            className="ms-mono"
            value={modelsDirInput}
            onChange={(e) => onModelsDirInputChange(e.target.value)}
            placeholder="例如 ~/models/SkyDuplex"
          />
          <Button icon={<FolderOutlined />} onClick={onBrowseModelsDir}>
            浏览
          </Button>
          <Button
            type="primary"
            disabled={!modelsDirInput.trim() || modelsDirInput.trim() === localModels?.modelsRoot}
            onClick={() => onApplyModelsRoot(modelsDirInput)}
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
            {isRtDownloading && rt?.activeMirror && <Tag color="blue">节点：{rt.activeMirror}</Tag>}
          </Space>

          <Flex gap={8} wrap="wrap" align="center">
            <Select
              style={{ minWidth: 270 }}
              disabled={isRtDownloading}
              value={runtimeMirrorChoice}
              options={RUNTIME_MIRROR_PRESETS}
              onChange={(nextVal) => {
                onRuntimeMirrorChoiceChange(nextVal);
                if (nextVal !== "custom") {
                  onApplyRuntimeMirror(nextVal);
                }
              }}
            />
            {runtimeMirrorChoice === "custom" && (
              <Space.Compact style={{ flex: 1, minWidth: 240 }}>
                <Input
                  className="ms-mono"
                  disabled={isRtDownloading}
                  value={customMirrorInput}
                  onChange={(e) => onCustomMirrorInputChange(e.target.value)}
                  placeholder="如 https://cdn.gh-proxy.com/"
                />
                <Button
                  disabled={isRtDownloading || !customMirrorInput.trim()}
                  onClick={() => onApplyRuntimeMirror(customMirrorInput.trim())}
                >
                  应用镜像
                </Button>
              </Space.Compact>
            )}
          </Flex>

          <Flex gap={8} wrap="wrap" align="center">
            {isRtDownloading ? (
              <Button danger icon={<PauseCircleOutlined />} onClick={onCancelRuntimeDownload}>
                取消引擎下载
              </Button>
            ) : (
              <>
                <Button
                  type="primary"
                  icon={<CloudDownloadOutlined />}
                  onClick={() => onDownloadRuntime("cuda", "llama_omni")}
                >
                  {omniReady ? "重装 llama-omni-server" : "安装 llama-omni-server"}
                </Button>

                <Select
                  style={{ width: 185 }}
                  value={runtimeBackend}
                  onChange={(v) => onRuntimeBackendChange(v === "vulkan" ? "vulkan" : "cuda")}
                  options={[
                    { value: "cuda", label: "CUDA 12.4（RTX 推荐）" },
                    { value: "vulkan", label: "Vulkan（通用 GPU）" },
                  ]}
                />

                <Button
                  icon={<CloudDownloadOutlined />}
                  onClick={() => onDownloadRuntime(runtimeBackend, "llama_cpp")}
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
              onUpdateSettings((p) => ({
                ...p,
                localModelSource: v as "modelscope" | "huggingface",
              }))
            }
            options={[
              { value: "modelscope", label: "ModelScope（国内高速）" },
              { value: "huggingface", label: "HuggingFace 官方源" },
            ]}
          />
          <Button icon={<ReloadOutlined spin={modelsLoading} />} onClick={onRefreshLocalModels}>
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
                    onChange={(e) => onCustomRepoChange(m.id, e.target.value)}
                    placeholder="自定义 GGUF 仓库 ID（如 org/model-gguf）"
                  />
                  <Button
                    icon={<CloudDownloadOutlined />}
                    disabled={!customRepoVal}
                    onClick={() => onDownloadLocalModel(m.id, customRepoVal)}
                  >
                    下载
                  </Button>
                  <Button
                    type="primary"
                    icon={<FolderOpenOutlined />}
                    onClick={() => onImportLocalGguf(m.id, m.localDir)}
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
                        onClick={() => onDownloadLocalModel(m.id)}
                      >
                        {m.downloadedBytes > 0 ? "断点续传" : "下载模型"}
                      </Button>
                      <Button
                        size="small"
                        icon={<FolderOpenOutlined />}
                        onClick={() => onImportLocalGguf(m.id, m.localDir)}
                      >
                        导入 .gguf
                      </Button>
                    </>
                  )}
                  {isDownloading && (
                    <Button
                      size="small"
                      icon={<PauseCircleOutlined />}
                      onClick={() => onCancelModelDownload(m.id)}
                    >
                      暂停
                    </Button>
                  )}
                  {m.installed && !m.serving && (
                    <Button
                      type="primary"
                      size="small"
                      icon={<PlayCircleOutlined />}
                      onClick={() => onServeLocalModel(m)}
                    >
                      {isFullDuplex ? "启动全双工并接入" : "启动并设为执行大脑"}
                    </Button>
                  )}
                  {m.serving && (
                    <Button size="small" danger icon={<StopOutlined />} onClick={onStopLocalModelServer}>
                      停止服务
                    </Button>
                  )}
                  {(m.installed || m.downloadedBytes > 0) && !isDownloading && (
                    <Button
                      size="small"
                      type="text"
                      danger
                      icon={<DeleteOutlined />}
                      onClick={() => onDeleteLocalModel(m.id)}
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
  );
}
