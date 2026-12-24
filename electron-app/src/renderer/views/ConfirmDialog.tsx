import React, { useEffect, useState } from "react";
import {
  Badge,
  Body1,
  Button,
  Caption1,
  Divider,
  Subtitle2,
  tokens,
} from "@fluentui/react-components";
import { CheckmarkRegular, DismissRegular, ShieldCheckmarkRegular } from "@fluentui/react-icons";
import type { ConfirmRequestMessage } from "../../shared/protocol";

export function ConfirmDialog() {
  const [req, setReq] = useState<ConfirmRequestMessage | null>(null);

  useEffect(() => {
    const unsub = window.skydiveBridge?.onConfirmPayload((payload) => {
      setReq(payload);
    });
    return () => unsub?.();
  }, []);

  const decide = (approved: boolean) => {
    if (!req) return;
    void window.skydiveBridge?.submitConfirmDecision(req.confirmId, approved);
  };

  if (!req) {
    return (
      <div style={{ padding: 24 }}>
        <Body1>正在等待安全审批请求...</Body1>
      </div>
    );
  }

  const isCritical = req.riskLevel === "critical";

  return (
    <div
      style={{
        height: "100%",
        boxSizing: "border-box",
        display: "flex",
        flexDirection: "column",
      }}
    >
      <div className="mica-titlebar drag-region">
        <ShieldCheckmarkRegular
          style={{
            fontSize: 16,
            color: isCritical ? tokens.colorPaletteRedForeground1 : tokens.colorPaletteDarkOrangeForeground1,
          }}
        />
        <Caption1 style={{ fontWeight: 600 }}>高危操作安全确认</Caption1>
      </div>
      <div
        style={{
          flex: 1,
          padding: "8px 20px 18px 20px",
          boxSizing: "border-box",
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
          gap: 12,
        }}
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
            <Subtitle2>检测到高危桌面操作</Subtitle2>
            <Badge appearance="filled" color={isCritical ? "danger" : "warning"}>
              {isCritical ? "极高风险" : "高风险"}
            </Badge>
          </div>

          <Divider style={{ flex: "0 0 auto" }} />

          <Body1 style={{ lineHeight: 1.5 }}>{req.description}</Body1>

          <div
            style={{
              padding: "8px 12px",
              borderRadius: 8,
              background: "rgba(128, 128, 128, 0.14)",
              display: "flex",
              flexDirection: "column",
              gap: 4,
            }}
          >
            <Caption1>
              <strong>拟执行动作：</strong> {req.action}
            </Caption1>
            {req.target && (
              <Caption1>
                <strong>目标窗口/位置：</strong> {req.target}
              </Caption1>
            )}
          </div>

          <Caption1 style={{ color: tokens.colorNeutralForeground3 }}>
            支持快捷键确认（Alt+Y 批准 / Alt+N 拒绝），也可直接语音说出「确认」或「取消」。
          </Caption1>
        </div>

        <div style={{ display: "flex", justifyContent: "flex-end", gap: 10 }}>
          <Button appearance="secondary" icon={<DismissRegular />} onClick={() => decide(false)}>
            拒绝并取消 (Alt+N)
          </Button>
          <Button appearance="primary" icon={<CheckmarkRegular />} onClick={() => decide(true)}>
            确认继续执行 (Alt+Y)
          </Button>
        </div>
      </div>
    </div>
  );
}
