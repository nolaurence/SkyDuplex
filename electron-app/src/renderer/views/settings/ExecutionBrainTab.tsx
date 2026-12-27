import React from "react";
import { Alert, Button, Card, Col, Flex, Form, Input, Row, Segmented, Select, Space, Tag, Typography } from "antd";
import { LoginOutlined, LogoutOutlined, ReloadOutlined } from "@ant-design/icons";
import type { AntigravityAuthStatus, AppSettings } from "../../../shared/protocol";

const { Text } = Typography;

export interface ExecutionBrainTabProps {
  settings: AppSettings;
  agyStatus: AntigravityAuthStatus | null;
  agyLoading: boolean;
  onUpdateSettings: (updater: (prev: AppSettings) => AppSettings) => void;
  onRefreshAntigravity: (force: boolean) => void;
  onAgyLogin: (methodId?: string) => void;
  onAgyLogout: () => void;
}

export function ExecutionBrainTab({
  settings,
  agyStatus,
  agyLoading,
  onUpdateSettings,
  onRefreshAntigravity,
  onAgyLogin,
  onAgyLogout,
}: ExecutionBrainTabProps) {
  return (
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
                onUpdateSettings((p) => ({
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
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, vlmEndpoint: e.target.value }))}
                  placeholder="https://api.deepseek.com/v1"
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="视觉模型 ID" style={{ marginBottom: 14 }}>
                <Input
                  className="ms-mono"
                  value={settings.vlmModel}
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, vlmModel: e.target.value }))}
                  placeholder="Qwen/Qwen2.5-VL-72B-Instruct"
                />
              </Form.Item>
            </Col>
            <Col span={24}>
              <Form.Item label="VLM API Key（使用 ACP 登录时无需填写）" style={{ marginBottom: 0 }}>
                <Input.Password
                  className="ms-mono"
                  value={settings.vlmApiKey}
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, vlmApiKey: e.target.value }))}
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
            onClick={() => onRefreshAntigravity(true)}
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
            <Tag>隔离目录：{agyStatus?.appDataDir || "skyduplex-acp"}</Tag>
          </Space>

          {agyStatus?.statusMessage && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {agyStatus.statusMessage}
            </Text>
          )}

          {agyStatus?.lastError && <Alert showIcon type="warning" title={agyStatus.lastError} />}

          <Row gutter={12} align="bottom">
            <Col flex="auto">
              <Form layout="vertical" requiredMark={false}>
                <Form.Item label="Antigravity ACP 模型" style={{ marginBottom: 0 }}>
                  <Select
                    value={settings.antigravityModel}
                    onChange={(val) => onUpdateSettings((p) => ({ ...p, antigravityModel: val }))}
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
                  onClick={() => onAgyLogin("oauth-personal")}
                >
                  {agyStatus?.loginInProgress ? "正在浏览器登录..." : "通过 ACP 登录 Google"}
                </Button>
              ) : (
                <Button icon={<LogoutOutlined />} loading={agyLoading} onClick={onAgyLogout}>
                  退出 ACP 登录
                </Button>
              )}
            </Col>
          </Row>

          {agyStatus?.loginUrl && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              若浏览器未弹出，可手动打开：{" "}
              <Typography.Link onClick={() => void window.skydiveBridge?.openExternalUrl(agyStatus.loginUrl!)}>
                {agyStatus.loginUrl}
              </Typography.Link>
            </Text>
          )}
        </Space>
      </Card>
    </>
  );
}
