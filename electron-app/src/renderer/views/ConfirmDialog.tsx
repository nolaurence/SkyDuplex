import React, { useEffect, useState } from "react";
import type { ApprovalDecision, ConfirmRequestMessage } from "../../shared/protocol";
import { MSBadge, MSButton, MSIcons } from "../components/MSComponents";

export function ConfirmDialog() {
  const [req, setReq] = useState<ConfirmRequestMessage | null>(null);

  useEffect(() => {
    const unsub = window.skydiveBridge?.onConfirmPayload((payload) => {
      setReq(payload);
    });
    return () => unsub?.();
  }, []);

  const decide = (decision: ApprovalDecision) => {
    if (!req) return;
    const approved = decision !== "deny";
    void window.skydiveBridge?.submitConfirmDecision(req.confirmId, approved, decision);
  };

  if (!req) {
    return (
      <div className="ms-confirm-window" style={{ padding: 24, justifyContent: "center", alignItems: "center" }}>
        <span style={{ color: "var(--ms-muted)" }}>正在等待安全审批请求...</span>
      </div>
    );
  }

  const isCritical = req.riskLevel === "critical";

  return (
    <div className="ms-confirm-window">
      <div className="ms-confirm-titlebar drag-region">
        <MSIcons.Shield
          size={15}
          color={isCritical ? "var(--ms-rose)" : "var(--ms-amber)"}
        />
        <span style={{ fontSize: 12.5, fontWeight: 600 }}>高危操作安全确认</span>
      </div>

      <div
        style={{
          flex: 1,
          padding: "14px 20px 18px 20px",
          display: "flex",
          flexDirection: "column",
          justifyContent: "space-between",
          gap: 12,
        }}
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
            <span style={{ fontSize: 15, fontWeight: 600 }}>检测到高危桌面操作</span>
            <MSBadge tone={isCritical ? "rose" : "amber"}>
              {isCritical ? "极高风险" : "高风险"}
            </MSBadge>
          </div>

          <div style={{ fontSize: 13, color: "var(--ms-secondary)", lineHeight: 1.5, userSelect: "text" }}>
            {req.description}
          </div>

          <div
            style={{
              padding: "10px 12px",
              borderRadius: 10,
              background: "var(--ms-card-bg)",
              border: "1px solid var(--ms-border)",
              display: "flex",
              flexDirection: "column",
              gap: 5,
              fontSize: 12,
            }}
          >
            <div>
              <span style={{ color: "var(--ms-muted)" }}>拟执行动作：</span>
              <span className="ms-mono" style={{ color: "var(--ms-fg)" }}>{req.action}</span>
            </div>
            {req.category && req.category !== "none" && (
              <div>
                <span style={{ color: "var(--ms-muted)" }}>风险类别：</span>
                <span className="ms-mono" style={{ color: "var(--ms-fg)" }}>{req.category}</span>
              </div>
            )}
            {req.target && (
              <div>
                <span style={{ color: "var(--ms-muted)" }}>目标窗口/位置：</span>
                <span style={{ color: "var(--ms-fg)" }}>{req.target}</span>
              </div>
            )}
          </div>

          <span className="ms-field-hint">
            快捷键 Alt+Y 本次批准 / Alt+N 拒绝，也可直接语音说出「确认」「本会话都允许」或「取消」。
          </span>
        </div>

        <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, flexWrap: "wrap" }}>
          <MSButton
            variant="secondary"
            icon={<MSIcons.Close size={13} />}
            onClick={() => decide("deny")}
          >
            拒绝 (Alt+N)
          </MSButton>
          <MSButton
            variant="secondary"
            icon={<MSIcons.Shield size={13} />}
            onClick={() => decide("allow_session")}
          >
            本会话允许此类
          </MSButton>
          <MSButton
            variant="primary"
            icon={<MSIcons.Check size={13} />}
            onClick={() => decide("allow_once")}
          >
            仅本次允许 (Alt+Y)
          </MSButton>
        </div>
      </div>
    </div>
  );
}
