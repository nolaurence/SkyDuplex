import React, { useEffect, useState } from "react";
import { Caption1, tokens } from "@fluentui/react-components";
import type { CursorTargetMessage } from "../../shared/protocol";

interface RippleItem {
  id: number;
  x: number;
  y: number;
}

export function CursorOverlay({ isDark }: { isDark: boolean }) {
  const [cursor, setCursor] = useState<CursorTargetMessage | null>(null);
  const [visible, setVisible] = useState(false);
  const [ripples, setRipples] = useState<RippleItem[]>([]);
  const [caption, setCaption] = useState<{ text: string; role: string } | null>(null);

  useEffect(() => {
    let hideCursorTimer: number | null = null;
    let hideCaptionTimer: number | null = null;

    const unsubCursor = window.skydiveBridge?.onCursorTarget((target) => {
      setCursor(target);
      setVisible(true);
      if (target.action === "click" || target.action === "scroll") {
        const id = Date.now() + Math.random();
        const rx = target.nx * window.innerWidth;
        const ry = target.ny * window.innerHeight;
        setRipples((prev) => [...prev.slice(-4), { id, x: rx, y: ry }]);
        window.setTimeout(() => {
          setRipples((prev) => prev.filter((r) => r.id !== id));
        }, 700);
      }
      if (hideCursorTimer !== null) window.clearTimeout(hideCursorTimer);
      hideCursorTimer = window.setTimeout(() => setVisible(false), 3500);
    });

    const unsubCaption = window.skydiveBridge?.onCaption((payload) => {
      setCaption(payload);
      if (hideCaptionTimer !== null) window.clearTimeout(hideCaptionTimer);
      hideCaptionTimer = window.setTimeout(() => setCaption(null), 5000);
    });

    return () => {
      unsubCursor?.();
      unsubCaption?.();
      if (hideCursorTimer !== null) window.clearTimeout(hideCursorTimer);
      if (hideCaptionTimer !== null) window.clearTimeout(hideCaptionTimer);
    };
  }, []);

  const cx = cursor ? cursor.nx * window.innerWidth : -100;
  const cy = cursor ? cursor.ny * window.innerHeight : -100;

  return (
    <div style={{ position: "fixed", inset: 0, pointerEvents: "none", overflow: "hidden" }}>
      {/* 点击/滚动波纹反馈 */}
      {ripples.map((r) => (
        <div
          key={r.id}
          className="cursor-ripple"
          style={{
            position: "absolute",
            left: r.x,
            top: r.y,
            width: 34,
            height: 34,
            borderRadius: "50%",
            border: `2.5px solid ${tokens.colorBrandBackground}`,
          }}
        />
      ))}

      {/* 平滑滑行 AI 虚拟光标 */}
      {cursor && visible && (
        <div
          style={{
            position: "absolute",
            left: 0,
            top: 0,
            transform: `translate3d(${cx}px, ${cy}px, 0)`,
            transition: "transform 160ms cubic-bezier(0.22, 1, 0.36, 1)",
            display: "flex",
            alignItems: "flex-start",
            gap: 6,
          }}
        >
          <svg width="24" height="24" viewBox="0 0 24 24" style={{ filter: "drop-shadow(0 2px 6px rgba(0,0,0,0.4))" }}>
            <path
              d="M4 3 L19 11 L12 13 L9 20 Z"
              fill="#0078D4"
              stroke="#FFFFFF"
              strokeWidth="1.8"
              strokeLinejoin="round"
            />
          </svg>
          {cursor.label && (
            <div
              style={{
                marginTop: 14,
                padding: "3px 8px",
                borderRadius: 6,
                background: isDark ? "rgba(24,24,24,0.88)" : "rgba(0,120,212,0.92)",
                color: "#fff",
                fontSize: 12,
                boxShadow: "0 4px 12px rgba(0,0,0,0.25)",
                whiteSpace: "nowrap",
              }}
            >
              {cursor.label}
            </div>
          )}
        </div>
      )}

      {/* 底部实时字幕气泡（位于悬浮条上方） */}
      {caption && (
        <div
          style={{
            position: "absolute",
            left: "50%",
            bottom: 158,
            transform: "translateX(-50%)",
            maxWidth: 640,
            padding: "8px 16px",
            borderRadius: 10,
            backdropFilter: "blur(20px)",
            background: isDark ? "rgba(28, 28, 28, 0.85)" : "rgba(255, 255, 255, 0.90)",
            boxShadow: "0 8px 24px rgba(0,0,0,0.18), 0 0 0 1px rgba(128,128,128,0.2)",
          }}
        >
          <Caption1 style={{ fontSize: 13 }}>
            <strong>{caption.role === "user" ? "你：" : caption.role === "assistant" ? "助手：" : "进度："}</strong>
            {caption.text}
          </Caption1>
        </div>
      )}
    </div>
  );
}
