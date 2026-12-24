import React, { useEffect, useState } from "react";
import ReactDOM from "react-dom/client";
import { FluentProvider, webDarkTheme, webLightTheme } from "@fluentui/react-components";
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
  const theme = isDark ? webDarkTheme : webLightTheme;

  return (
    <FluentProvider
      theme={theme}
      className={isDark ? "mica-surface-dark" : "mica-surface-light"}
      style={{
        height: "100%",
        width: "100%",
        // 必须保持透明，让 Windows 11 原生 DWM Mica 材质透出而不被 FluentProvider 默认不透明底色盖住
        background: "transparent",
      }}
    >
      {surface === "overlay" ? (
        <CursorOverlay isDark={isDark} />
      ) : surface === "settings" ? (
        <SettingsWindow isDark={isDark} />
      ) : surface === "confirm" ? (
        <ConfirmDialog />
      ) : (
        <FloatingBar isDark={isDark} />
      )}
    </FluentProvider>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <AppShell />
  </React.StrictMode>
);
