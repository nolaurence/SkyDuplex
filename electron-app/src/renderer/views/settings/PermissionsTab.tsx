import React from "react";
import { Alert, Button, Card, Divider, Flex, Space, Tag, Typography } from "antd";
import {
  CheckCircleOutlined,
  ExclamationCircleOutlined,
  ExportOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
} from "@ant-design/icons";
import type {
  MacOSPermissionsSnapshot,
  SidecarDevicePermissions,
  WindowsElevationStatus,
} from "../../../shared/protocol";

const { Text } = Typography;

export interface PermissionsTabProps {
  isMacOS: boolean;
  isWindows: boolean;
  macPerms: MacOSPermissionsSnapshot | null;
  sidecarPerms: SidecarDevicePermissions | null;
  windowsElevation: WindowsElevationStatus | null;
  permsLoading: boolean;
  elevating: boolean;
  screenGranted: boolean;
  accessibilityGranted: boolean;
  micGranted: boolean;
  missingMacPermsCount: number;
  onRefreshPermissions: () => void;
  onRequestMacPermission: (kind: "microphone" | "screen" | "accessibility") => void;
  onRelaunchAsAdmin: () => void;
}

export function PermissionsTab({
  isMacOS,
  isWindows,
  macPerms,
  sidecarPerms,
  windowsElevation,
  permsLoading,
  elevating,
  screenGranted,
  accessibilityGranted,
  micGranted,
  missingMacPermsCount,
  onRefreshPermissions,
  onRequestMacPermission,
  onRelaunchAsAdmin,
}: PermissionsTabProps) {
  if (isWindows && !isMacOS) {
    const isElevated = Boolean(windowsElevation?.isElevated);
    return (
      <>
        {isElevated ? (
          <Alert
            showIcon
            type="success"
            title="当前正以 Windows 管理员权限运行，可直接操控任务管理器、管理员终端与安装程序等高权限窗口。"
          />
        ) : (
          <Alert
            showIcon
            type="info"
            title="当前为标准用户权限（Medium Integrity）"
            description="日常桌面应用均可正常操控；但根据 Windows UIPI 安全隔离机制，如需操控「以管理员身份运行」的窗口（如任务管理器、UAC 提权终端、软件安装向导），请点击下方按钮以管理员身份重启 SkyDuplex。"
          />
        )}

        <Card
          variant="outlined"
          title="Windows 管理员权限与 UIPI 提权"
          extra={
            <Button
              size="small"
              icon={<ReloadOutlined spin={permsLoading} />}
              onClick={onRefreshPermissions}
            >
              重新检测
            </Button>
          }
        >
          <Flex justify="space-between" align="center" gap={16}>
            <div style={{ minWidth: 0 }}>
              <Space size={8} align="center">
                <span style={{ fontWeight: 500 }}>进程完整性级别（UIPI 权限）</span>
                {isElevated ? (
                  <Tag color="success" icon={<CheckCircleOutlined />}>
                    管理员权限 (High)
                  </Tag>
                ) : (
                  <Tag color="warning" icon={<ExclamationCircleOutlined />}>
                    标准权限 (Medium)
                  </Tag>
                )}
              </Space>
              <div style={{ marginTop: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  当 Python 执行引擎检测到目标窗口权限高于 SkyDuplex 时，会触发 Windows UIPI 保护拦截并阻止键鼠注入。通过管理员提权重启可同步提升 Electron 与 Python Sidecar 进程权限。
                </Text>
              </div>
            </div>
            <Button
              type={isElevated ? "default" : "primary"}
              icon={<SafetyCertificateOutlined />}
              loading={elevating}
              disabled={isElevated}
              onClick={onRelaunchAsAdmin}
            >
              {isElevated ? "已是管理员" : elevating ? "正在提权重启..." : "以管理员身份重启"}
            </Button>
          </Flex>

          <Divider style={{ margin: "14px 0" }} />

          <Text type="secondary" style={{ fontSize: 12 }}>
            提示：点击「以管理员身份重启」后将弹出 Windows UAC 确认框；确认后当前实例会自动优雅关闭 Python Sidecar 并切换至管理员新实例。若取消 UAC 弹窗，当前实例会自动恢复运行。
          </Text>
        </Card>
      </>
    );
  }

  const sidecarPermObj = sidecarPerms?.permissions;

  return (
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
              onClick={onRefreshPermissions}
            >
              重新校验
            </Button>
            <Button size="small" onClick={() => void window.skydiveBridge?.relaunchApp()}>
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
            onClick={() => onRequestMacPermission("screen")}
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
            onClick={() => onRequestMacPermission("accessibility")}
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
            onClick={() => onRequestMacPermission("microphone")}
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
  );
}
