import React, { useEffect, useState } from "react";
import ReactDOM from "react-dom/client";
import "./styles.css";
import { ConfirmDialog } from "./views/ConfirmDialog";
import { CursorOverlay } from "./views/CursorOverlay";
import { FloatingBar } from "./views/FloatingBar";
import { SettingsWindow } from "./views/SettingsWindow";

function AppShell() {
  const [themeMode, setThemeMode] = useState<"dark" | "light">("dark");
  const surface = (window.location.hash || "#bar").replace(/^#/, "");

  useEffect(() => {
    let unsub = () => {};
    if (window.skydiveBridge) {
      void window.skydiveBridge.getTheme().then(setThemeMode);
      unsub = window.skydiveBridge.onThemeChange(setThemeMode);
    } else if (window.matchMedia?.("(prefers-color-scheme: light)").matches) {
      setThemeMode("light");
    }
    return unsub;
  }, []);

  const isDark = themeMode === "dark";

  return (
    <div className="ms-root" data-theme={isDark ? "dark" : "light"}>
      {surface === "overlay" ? (
        <CursorOverlay isDark={isDark} />
      ) : surface === "settings" ? (
        <SettingsWindow isDark={isDark} />
      ) : surface === "confirm" ? (
        <ConfirmDialog />
      ) : (
        <FloatingBar isDark={isDark} />
      )}
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <AppShell />
  </React.StrictMode>
);
