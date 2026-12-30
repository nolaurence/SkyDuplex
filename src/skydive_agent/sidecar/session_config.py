"""Sidecar session_config hot-update helper."""
from __future__ import annotations

from typing import Any

from ..actions.executor import DryRunExecutor, make_platform_executor, normalize_device_target
from ..actions.windows_executor import set_windows_dpi_mode
from ..config import sanitize_ascii_field


def apply_sidecar_session_config(session: Any, msg: dict[str, Any]) -> None:
    """Apply live `session_config` updates from Electron to a `SidecarSession` and base runtime."""
    cfg_llm = session.runtime.cfg.llm
    cfg_agent = session.runtime.cfg.agent
    base_llm = session.base_runtime.cfg.llm
    base_agent = session.base_runtime.cfg.agent

    if isinstance(msg.get("provider"), str) and msg["provider"].strip():
        cfg_llm.provider = msg["provider"].strip().lower()
        base_llm.provider = cfg_llm.provider
    if isinstance(msg.get("vlmEndpoint"), str) and sanitize_ascii_field(msg["vlmEndpoint"]):
        new_base = sanitize_ascii_field(msg["vlmEndpoint"]).rstrip("/")
        endpoint_changed = new_base != cfg_llm.base_url
        cfg_llm.base_url = new_base
        base_llm.base_url = cfg_llm.base_url
        if endpoint_changed:
            session.runtime._server_len_checked = False
            session._schedule_llm_warmup()
    if isinstance(msg.get("model"), str) and sanitize_ascii_field(msg["model"]):
        cfg_llm.model = sanitize_ascii_field(msg["model"])
        base_llm.model = cfg_llm.model
    if isinstance(msg.get("antigravityModel"), str) and msg["antigravityModel"].strip():
        cfg_llm.antigravity_model = msg["antigravityModel"].strip()
        base_llm.antigravity_model = cfg_llm.antigravity_model
    if isinstance(msg.get("apiKey"), str):
        key = sanitize_ascii_field(msg["apiKey"])
        cfg_llm.api_key_value = key
        cfg_llm.api_key_cleared = key == ""
        base_llm.api_key_value = key
        base_llm.api_key_cleared = key == ""
    if isinstance(msg.get("dpiMode"), str) and msg["dpiMode"].strip():
        cfg_agent.dpi_mode = set_windows_dpi_mode(msg["dpiMode"].strip())
        base_agent.dpi_mode = cfg_agent.dpi_mode
    if isinstance(msg.get("safetyConfirmEnabled"), bool):
        cfg_agent.safety_confirm_enabled = msg["safetyConfirmEnabled"]
    if isinstance(msg.get("safetyConfirmTimeoutS"), (int, float)):
        cfg_agent.safety_confirm_timeout_s = max(1.0, float(msg["safetyConfirmTimeoutS"]))
        session.approval_gate.default_timeout_s = cfg_agent.safety_confirm_timeout_s
    if isinstance(msg.get("dryRun"), bool):
        cfg_agent.dry_run = msg["dryRun"]
        if not session.base_runtime._custom_executor:
            session._guarded_executor.inner = (
                DryRunExecutor()
                if cfg_agent.dry_run
                else make_platform_executor(
                    target=normalize_device_target(cfg_agent.device_target),
                    dry_run=False,
                    coord_space=cfg_agent.coord_space,
                    adb_serial=cfg_agent.adb_serial,
                    adb_path=cfg_agent.adb_path,
                )
            )
    if isinstance(msg.get("coordSpace"), str) and msg["coordSpace"].strip():
        cs = msg["coordSpace"].strip().lower()
        if cs in ("pixel", "1000", "normalized"):
            cfg_agent.coord_space = cs
            base_agent.coord_space = cs
            if hasattr(session._guarded_executor.inner, "coord_space"):
                session._guarded_executor.inner.coord_space = cs  # type: ignore[attr-defined]
            session.runtime.sync_target_prompt()
    if isinstance(msg.get("frameFps"), (int, float)):
        session._frame_fps = max(0.2, min(4.0, float(msg["frameFps"])))
    if isinstance(msg.get("frameStreamEnabled"), bool):
        session._set_frame_stream(msg["frameStreamEnabled"])
    if isinstance(msg.get("screenshotMode"), str):
        sm = msg["screenshotMode"].strip().lower()
        if sm in ("always", "auto", "off"):
            cfg_agent.screenshot_mode = sm
            base_agent.screenshot_mode = sm
    if isinstance(msg.get("opsGroupEnabled"), bool):
        cfg_agent.ops_group_enabled = msg["opsGroupEnabled"]
        base_agent.ops_group_enabled = msg["opsGroupEnabled"]
    if isinstance(msg.get("plannerPrewarmEnabled"), bool):
        cfg_agent.planner_prewarm_enabled = msg["plannerPrewarmEnabled"]
        base_agent.planner_prewarm_enabled = msg["plannerPrewarmEnabled"]
