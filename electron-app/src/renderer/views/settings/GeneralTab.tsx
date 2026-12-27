import React from "react";
import { Button, Card, Col, Divider, Flex, Form, Input, Row, Select, Space, Tag, Typography } from "antd";
import { ReloadOutlined, SafetyCertificateOutlined } from "@ant-design/icons";
import type { AppSettings, WindowsElevationStatus } from "../../../shared/protocol";
import { SettingToggleRow } from "./SettingToggleRow";

const { Text } = Typography;

export interface GeneralTabProps {
  settings: AppSettings;
  sidecarStateText: string;
  isWindows: boolean;
  windowsElevation: WindowsElevationStatus | null;
  elevating: boolean;
  onUpdateSettings: (updater: (prev: AppSettings) => AppSettings) => void;
  onRelaunchAsAdmin: () => void;
}

export function GeneralTab({
  settings,
  sidecarStateText,
  isWindows,
  windowsElevation,
  elevating,
  onUpdateSettings,
  onRelaunchAsAdmin,
}: GeneralTabProps) {
  const isElevated = Boolean(windowsElevation?.isElevated);

  return (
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
                  onChange={(v) => onUpdateSettings((p) => ({ ...p, dpiMode: v as AppSettings["dpiMode"] }))}
                  options={[
                    { value: "per_monitor_v2", label: "per_monitor_v2（推荐）" },
                    { value: "system", label: "system" },
                    { value: "auto", label: "auto" },
                  ]}
                />
              </Form.Item>
            </Col>
          </Row>

          {isWindows && (
            <>
              <Divider style={{ margin: "14px 0" }} />
              <Flex justify="space-between" align="center" gap={16}>
                <div>
                  <Space size={8} align="center">
                    <span style={{ fontWeight: 500 }}>Windows UIPI 管理员权限</span>
                    <Tag color={isElevated ? "success" : "default"}>
                      {isElevated ? "管理员模式" : "标准模式"}
                    </Tag>
                  </Space>
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      遇到管理员窗口被 UIPI 拦截无法点击或输入时，可一键以管理员身份重启
                    </Text>
                  </div>
                </div>
                <Button
                  icon={<SafetyCertificateOutlined />}
                  loading={elevating}
                  disabled={isElevated}
                  onClick={onRelaunchAsAdmin}
                >
                  {isElevated ? "已是管理员" : elevating ? "正在提权..." : "以管理员身份重启"}
                </Button>
              </Flex>
            </>
          )}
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
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, wakeHotkey: e.target.value }))}
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="全局急停快捷键 (Abort)" style={{ marginBottom: 0 }}>
                <Input
                  className="ms-mono"
                  value={settings.abortHotkey}
                  onChange={(e) => onUpdateSettings((p) => ({ ...p, abortHotkey: e.target.value }))}
                />
              </Form.Item>
            </Col>
          </Row>
        </Form>
      </Card>

      <Card variant="outlined" title="行为与安全">
        <SettingToggleRow
          title="显示透明覆盖层虚拟 AI 光标与字幕"
          description="执行点击/输入时以 SkyDuplex 靛蓝指针和底部胶囊提示进度"
          checked={settings.virtualCursor}
          onChange={(checked) => onUpdateSettings((p) => ({ ...p, virtualCursor: checked }))}
        />

        <Divider style={{ margin: "14px 0" }} />

        <SettingToggleRow
          title="高危操作安全审批拦截"
          description="检测到删除、付款、发送等高危动作时弹出确认窗"
          checked={settings.safetyConfirmEnabled}
          onChange={(checked) => onUpdateSettings((p) => ({ ...p, safetyConfirmEnabled: checked }))}
        />

        <Divider style={{ margin: "14px 0" }} />

        <SettingToggleRow
          title="仅演练模式（Dry-Run）"
          description="只规划与显示虚拟光标，不向系统注入真实键鼠事件"
          checked={settings.dryRun}
          onChange={(checked) => onUpdateSettings((p) => ({ ...p, dryRun: checked }))}
        />
      </Card>
    </>
  );
}
