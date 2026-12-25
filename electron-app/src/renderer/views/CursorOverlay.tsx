import React, { useEffect, useState } from "react";
import type { CursorTargetMessage } from "../../shared/protocol";
import { MSStatusOrb } from "../components/MSComponents";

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
  const isClick = cursor?.action === "click" || cursor?.action === "scroll";

  return (
    <div style={{ position: "fixed", inset: 0, pointerEvents: "none", overflow: "hidden" }}>
      {/* 点击/滚动靛青波纹反馈（复刻 MiniSkydive MSDesign） */}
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
            border: "2.5px solid #6366F1",
            boxShadow: "0 0 12px rgba(99, 102, 241, 0.45)",
          }}
        />
      ))}

      {/* 平滑滑行 MiniSkydive 虚拟 AI 光标（靛蓝指针 + AI 胶囊标签） */}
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
            gap: 4,
          }}
        >
          <svg width="24" height="24" viewBox="0 0 24 24" style={{ filter: "drop-shadow(0 2px 6px rgba(0,0,0,0.45))" }}>
            <path
              d="M4 3 L19 11 L12 13 L9 20 Z"
              fill={isClick ? "#38BDF8" : "#6366F1"}
              stroke="#FFFFFF"
              strokeWidth="1.8"
              strokeLinejoin="round"
            />
          </svg>
          <div style={{ marginTop: 14, display: "flex", alignItems: "center", gap: 4 }}>
            <span
              style={{
                padding: "1px 6px",
                borderRadius: 999,
                background: "#4F46E5",
                color: "#FFFFFF",
                fontSize: 10,
                fontWeight: 700,
                letterSpacing: "0.04em",
                boxShadow: "0 2px 8px rgba(79, 70, 229, 0.45)",
              }}
            >
              AI
            </span>
            {cursor.label && (
              <span
                style={{
                  padding: "2px 8px",
                  borderRadius: 999,
                  background: isDark ? "rgba(20, 24, 33, 0.88)" : "rgba(255, 255, 255, 0.92)",
                  border: isDark ? "1px solid rgba(255,255,255,0.14)" : "1px solid rgba(79,70,229,0.22)",
                  color: isDark ? "#F8FAFC" : "#1F3249",
                  fontSize: 11.5,
                  boxShadow: "0 4px 12px rgba(0,0,0,0.22)",
                  whiteSpace: "nowrap",
                }}
              >
                {cursor.label}
              </span>
            )}
          </div>
        </div>
      )}

      {/* 底部实时字幕气泡（复刻 MiniSkydive SkydiveCaptions + StatusOrb） */}
      {caption && (
        <div
          style={{
            position: "absolute",
            left: "50%",
            bottom: 124,
            transform: "translateX(-50%)",
            maxWidth: 620,
            padding: "8px 15px",
            borderRadius: 999,
            backdropFilter: "blur(22px)",
            WebkitBackdropFilter: "blur(22px)",
            background: isDark ? "rgba(20, 24, 33, 0.88)" : "rgba(252, 254, 255, 0.92)",
            border: isDark ? "1px solid rgba(255,255,255,0.14)" : "1px solid rgba(217,227,241,0.95)",
            boxShadow: isDark
              ? "0 8px 26px rgba(0,0,0,0.42)"
              : "0 8px 24px rgba(15,23,42,0.14)",
            display: "flex",
            alignItems: "center",
            gap: 9,
          }}
        >
          <MSStatusOrb size={18} done={caption.role === "status"} />
          <span style={{ fontSize: 13, color: isDark ? "#F8FAFC" : "#1F3249", lineHeight: 1.4 }}>
            <strong style={{ color: isDark ? "#94F2FF" : "#4F46E5" }}>
              {caption.role === "user" ? "你：" : caption.role === "assistant" ? "AI：" : ""}
            </strong>
            {caption.text}
          </span>
        </div>
      )}
    </div>
  );
}
