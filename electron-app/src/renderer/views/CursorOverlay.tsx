import React, { useEffect, useState } from "react";
import type { CursorTargetMessage } from "../../shared/protocol";

interface RippleItem {
  id: number;
  x: number;
  y: number;
}

/**
 * Map normalized full-screen coordinates (0..1) into overlay-local CSS pixels.
 * Uses `window.screen.width/height` (full primary display bounds) instead of `window.innerWidth/Height`
 * so even if Windows DWM clamps the overlay height to `workArea` (excluding taskbar), the virtual
 * pointer and click ripple stay pixel-aligned with the real OS cursor.
 */
function mapNormalizedToOverlayPx(nx: number, ny: number): { x: number; y: number } {
  const fullW = window.screen?.width > 0 ? window.screen.width : window.innerWidth;
  const fullH = window.screen?.height > 0 ? window.screen.height : window.innerHeight;
  const originX = Number.isFinite(window.screenX) ? window.screenX : 0;
  const originY = Number.isFinite(window.screenY) ? window.screenY : 0;
  return {
    x: nx * fullW - originX,
    y: ny * fullH - originY,
  };
}

export function CursorOverlay({ isDark }: { isDark: boolean }) {
  const [cursor, setCursor] = useState<CursorTargetMessage | null>(null);
  const [visible, setVisible] = useState(false);
  const [ripples, setRipples] = useState<RippleItem[]>([]);

  useEffect(() => {
    let hideCursorTimer: number | null = null;

    const unsubCursor = window.skydiveBridge?.onCursorTarget((target) => {
      setCursor(target);
      setVisible(true);
      if (target.action === "click" || target.action === "scroll") {
        const id = Date.now() + Math.random();
        const pt = mapNormalizedToOverlayPx(target.nx, target.ny);
        setRipples((prev) => [...prev.slice(-4), { id, x: pt.x, y: pt.y }]);
        window.setTimeout(() => {
          setRipples((prev) => prev.filter((r) => r.id !== id));
        }, 700);
      }
      if (hideCursorTimer !== null) window.clearTimeout(hideCursorTimer);
      hideCursorTimer = window.setTimeout(() => setVisible(false), 3500);
    });

    return () => {
      unsubCursor?.();
      if (hideCursorTimer !== null) window.clearTimeout(hideCursorTimer);
    };
  }, []);

  const mapped = cursor ? mapNormalizedToOverlayPx(cursor.nx, cursor.ny) : { x: -100, y: -100 };
  const cx = mapped.x;
  const cy = mapped.y;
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
            // Align SVG pointer arrow tip (M4 3) directly onto exact click coordinate (cx, cy)
            transform: `translate3d(${cx - 4}px, ${cy - 3}px, 0)`,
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
    </div>
  );
}
