import React from "react";
import { Alert, Button, Card, Col, Divider, Flex, Form, Input, Row, Select, Space, Tag, Typography } from "antd";
import { ApiOutlined, ExportOutlined } from "@ant-design/icons";
import type { AppSettings, RealtimeProviderId } from "../../../shared/protocol";
import { buildMiniCpmO55WsUrl, REALTIME_PRESETS } from "../../realtime/manager";
import { SettingToggleRow } from "./SettingToggleRow";
import type { O55TestState } from "./types";

const { Text } = Typography;

export interface RealtimeTabProps {
  settings: AppSettings;
  o55TestState: O55TestState | null;
  o55Testing: boolean;
  onUpdateSettings: (updater: (prev: AppSettings) => AppSettings) => void;
  onPresetChange: (id: RealtimeProviderId) => void;
  onClearO55TestState: () => void;
  onTestMiniCpmO55: () => void;
}

export function RealtimeTab({
  settings,
  o55TestState,
  o55Testing,
  onUpdateSettings,
  onPresetChange,
  onClearO55TestState,
  onTestMiniCpmO55,
}: RealtimeTabProps) {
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

  return (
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
            onChange={(val) => onPresetChange(val as RealtimeProviderId)}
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
                    onClearO55TestState();
                    onUpdateSettings((p) => ({ ...p, realtimeEndpoint: e.target.value }));
                  }}
                  placeholder="https://api.modelbest.cn/v1"
                />
                <Button
                  onClick={() =>
                    onUpdateSettings((p) => ({ ...p, realtimeEndpoint: "https://api.modelbest.cn/v1" }))
                  }
                >
                  国内站
                </Button>
                <Button
                  onClick={() =>
                    onUpdateSettings((p) => ({ ...p, realtimeEndpoint: "https://api.modelbest.ai/v1" }))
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
                      onClearO55TestState();
                      onUpdateSettings((p) => ({ ...p, realtimeApiKey: e.target.value }));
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
                    onChange={(e) => onUpdateSettings((p) => ({ ...p, realtimeModel: e.target.value }))}
                    placeholder="MiniCPM-o-5.5"
                  />
                </Form.Item>
              </Col>
            </Row>

            <Flex
              justify="space-between"
              align="center"
              wrap="wrap"
              gap={8}
              style={{ marginBottom: o55TestState ? 12 : 0 }}
            >
              <Button icon={<ApiOutlined />} loading={o55Testing} onClick={onTestMiniCpmO55}>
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
                    onUpdateSettings((p) =>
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
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, realtimeModel: e.target.value }))}
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="Realtime API Key（本地模型可留空）" style={{ marginBottom: 8 }}>
                <Input.Password
                  className="ms-mono"
                  value={settings.realtimeApiKey}
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, realtimeApiKey: e.target.value }))}
                  placeholder="输入对应平台 API Key"
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="语音音色" style={{ marginBottom: 8 }}>
                <Input
                  value={settings.realtimeVoice}
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, realtimeVoice: e.target.value }))}
                />
              </Form.Item>
            </Col>
          </Row>
        )}

        <Divider style={{ margin: "16px 0" }} />

        <SettingToggleRow
          title="向全双工前台同步屏幕画面（omni 视觉模式）"
          description={
            settings.realtimeProvider === "minicpm_o_5_5"
              ? "开启：mode=omni（固定 640×360 画面，0.45 积分/分钟）；关闭：mode=audio（纯音频，0.3 积分/分钟）"
              : "从 Python Sidecar 转发低频屏幕帧（~1 FPS）给多模态语音前台"
          }
          checked={settings.sendScreenFramesToRealtime}
          onChange={(checked) => onUpdateSettings((p) => ({ ...p, sendScreenFramesToRealtime: checked }))}
        />

        <Divider style={{ margin: "14px 0" }} />

        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <SettingToggleRow
            title="语音预连接（Preconnect）"
            description="悬停悬浮条时提前完成 WebSocket 握手（不开麦克风，空闲 60s 自动释放），唤醒零延迟"
            checked={settings.voicePreconnectEnabled}
            onChange={(checked) => onUpdateSettings((p) => ({ ...p, voicePreconnectEnabled: checked }))}
          />
          <SettingToggleRow
            title="推测性提前委派（Speculative Delegation）"
            description="长指令中途短停顿（1.8s）或连续发言（3s）时提前预热 Planner 并识别安全第一步"
            checked={settings.speculativeDelegationEnabled}
            onChange={(checked) => onUpdateSettings((p) => ({ ...p, speculativeDelegationEnabled: checked }))}
          />
          <SettingToggleRow
            title="无感会话轮转（Session Handoff）"
            description="上下文逼近上限时自动从 SQLite 拉取摘要并预热新连接，在自然停顿无缝切换，突破单次会话时长限制"
            checked={settings.sessionRotationEnabled}
            onChange={(checked) => onUpdateSettings((p) => ({ ...p, sessionRotationEnabled: checked }))}
          />
        </Space>
      </Form>
    </Card>
  );
}
