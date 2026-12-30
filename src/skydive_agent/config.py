"""Typed configuration for skydive-agent (defaults -> TOML -> SKYDIVE_DS_* env overrides)."""
from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_UNICODE_DASH_RE = re.compile(r"[\u2010-\u2015\u2212\ufe58\ufe63\uff0d]")
_NON_VISIBLE_ASCII_RE = re.compile(r"[^\x21-\x7e]+")


def sanitize_ascii_field(raw: str | None) -> str:
    """Normalize mobile/macOS IME punctuation & strip non-ASCII/control/Option-key chars (e.g. '\\xdf' ß, '\\xa0')."""
    if not raw:
        return ""
    s = _UNICODE_DASH_RE.sub("-", raw).replace("：", ":").replace("／", "/").strip()
    return _NON_VISIBLE_ASCII_RE.sub("", s)


def sanitize_api_token(raw: str | None) -> str:
    """Strip whitespace and any non-ASCII bytes from HTTP Bearer tokens so httpx never fails ASCII header encoding."""
    return sanitize_ascii_field(raw)


def _safe_cwd() -> Path | None:
    """Return `Path.cwd()` or `None` if the process working directory was deleted/unmounted."""
    try:
        return Path.cwd()
    except OSError:
        return None


def _default_user_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent"
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = Path(local_appdata) if local_appdata else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive"
    return Path.home() / ".local" / "share" / "skydive-agent"


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8790
    # Extra Host names (besides localhost and IP addresses) and extra browser origins that may use
    # the local API. Empty by default: only native clients and the brain's own /console page.
    allowed_hosts: list[str] = field(default_factory=list)
    allowed_origins: list[str] = field(default_factory=list)


@dataclass
class LLMConfig:
    provider: str = "openai_compat"  # "openai_compat" | "agy_acp"
    dialect: str = "deepseek"  # OpenAI-compatible wire dialect ("deepseek" | "qwen4")
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "your-vision-model"
    api_key_env: str = "SKYDIVE_API_TOKEN"
    api_key_value: str = ""
    api_key_cleared: bool = False
    antigravity_model: str = "gemini-4-neon"
    antigravity_effort: str = "medium"
    acp_app_data_dir: str = "miniskydive-acp"
    fallback_base_url: str = ""
    fallback_model: str = ""
    fallback_api_key_value: str = ""
    timeout_s: float = 60.0
    action_max_tokens: int = 768
    reflect_max_tokens: int = 2048
    action_temperature: float | None = 0.1
    reflect_temperature: float | None = 0.2
    fast_reasoning_effort: str = "none"
    reflect_reasoning_effort: str = "low"
    reflect_effort_int: int | None = 25

    def api_key(self) -> str | None:
        if self.api_key_cleared:
            return None
        if self.api_key_value:
            cleaned = sanitize_api_token(self.api_key_value)
            if cleaned:
                return cleaned
        for env_name in (
            self.api_key_env,
            "SKYDIVE_LLM_API_KEY",
            "SKYDIVE_API_TOKEN",
            "SKYDIVE_DS_LLM_API_KEY",
            "OPENAI_API_KEY",
        ):
            if env_name and (val := os.environ.get(env_name)):
                if cleaned := sanitize_api_token(val):
                    return cleaned
        return None


@dataclass
class ContextConfig:
    max_tokens: int = 131072  # 128K context window (auto-clamped if server advertises a smaller max_model_len)
    reserve_output_tokens: int = 4096
    evict_high_ratio: float = 0.90
    rollover_idle_ratio: float = 0.85  # Proactive rollover + background KV re-prefill once model output stops
    evict_target_ratio: float = 0.50  # Keep ~50% recent fast/slow interaction tail + compacted summary on rollover
    pin_prefix_tokens: int = 0  # 0 = lock System Prompt only (optional >0 pins earliest N tokens)
    keep_initial_frame: bool = False  # False = avoid pinning stale hours-old screenshots in 7x24 sessions
    compact_evicted_summary: bool = True
    prefill_on_rollover: bool = True
    max_summary_chars: int = 3200
    image_token_estimate: int = 900
    runs_dir: str = "runs"
    runs_max_count: int = 30  # max historical session directories retained in runs_dir (0 = unlimited)
    runs_max_age_days: float = 14.0  # max age in days for historical session directories (0 = unlimited)
    persistent_desktop_memory: bool = True
    desktop_memory_id: str = "desktop"
    restore_recent_memory: bool = True
    # Bounded on-disk screenshot retention for 7x24 sessions (`frames/`); 0 disables a dimension.
    frame_retention_max_files: int = 4000
    frame_retention_max_bytes: int = 1073741824  # 1 GiB
    frame_retention_max_age_hours: float = 0.0  # 0 = no age-based expiry
    frame_retention_min_keep: int = 64  # newest frames always retained


@dataclass
class VADConfig:
    backend: str = "silero"  # silero (local CPU ONNX) | auto | energy
    sample_rate: int = 16000
    frame_ms: int = 30
    speech_dbfs: float = -38.0
    silero_threshold: float = 0.5
    silero_model_path: str = ""
    start_ms: int = 90
    hangover_ms: int = 450
    streaming_partial: bool = True
    partial_min_ms: int = 300
    partial_interval_ms: int = 250


@dataclass
class ASRConfig:
    mode: str = "local"  # local (built-in SenseVoice-Small int8) | http (remote OpenAI-compatible) | ws | auto | mock
    endpoint: str = "http://127.0.0.1:8001/v1/audio/transcriptions"
    model: str = "FunAudioLLM/SenseVoiceSmall"
    local_model_dir: str = ""
    api_key_env: str = "SKYDIVE_ASR_TOKEN"
    api_key_value: str = ""
    api_key_cleared: bool = False
    language: str = ""
    timeout_s: float = 15.0

    def api_key(self) -> str | None:
        if self.api_key_cleared:
            return None
        if self.api_key_value:
            cleaned = sanitize_api_token(self.api_key_value)
            if cleaned:
                return cleaned
        for env_name in (self.api_key_env, "SKYDIVE_ASR_API_KEY", "SKYDIVE_ASR_TOKEN", "SKYDIVE_DS_ASR_API_KEY"):
            if env_name and (val := os.environ.get(env_name)):
                if cleaned := sanitize_api_token(val):
                    return cleaned
        return None


@dataclass
class AgentConfig:
    max_steps_per_task: int = 36
    fast_burst_max_steps: int = 12  # Fast closed-loop steps before escalating to slow planner/verifier
    reflect_mode: str = "smart"  # "smart" (verify GUI tasks) | "always" | "turbo" (skip slow on clean fast `done`)
    coord_space: str = "pixel"  # "pixel" (native WxH screenshot pixels) | "1000" / "normalized" (0..1000)
    device_target: str = "auto"  # "auto" (macos/windows/linux host) | "macos" | "windows" | "linux" | "android" ("phone")
    adb_serial: str = ""  # Optional Android ADB device serial (e.g. "emulator-5554" or "192.168.1.20:5555")
    adb_path: str = "adb"
    dry_run: bool = True
    virtual_cursor: bool = True  # Show smooth click-through AI virtual pointer overlay on desktop shells
    post_action_settle_ms: int = 250
    adaptive_settle_ms: bool = True  # Cap settle sleep to <=60ms for atomic clicks/keys/scrolls
    annotate_pointer_marker: bool = True  # Draw compact red pinpoint marker on post-action JPEG (set False to skip re-encode)
    annotate_coord_ruler: bool = True  # Draw subtle 100..900 edge ruler ticks on screenshots sent to VLM for accurate grounding
    post_action_fresh_timeout_ms: int = 400
    auto_capture_screen: bool = False
    # Continuous visual screen-change trigger (audio + vision dual-driven)
    proactive_screen_watch: bool = False
    watch_min_interval_s: float = 0.6
    watch_min_change_ratio: float = 0.03
    watch_post_action_cooldown_s: float = 0.8
    active_stream_min_interval_s: float = 0.12
    active_stream_min_change_ratio: float = 0.012
    think_frame_interval_ms: int = 180
    watch_max_edge: int = 1470
    jpeg_quality: int = 65
    # Streaming partial-speech speculative early execution
    early_action_on_partial: bool = True
    early_action_min_chars: int = 3
    early_action_max_per_utterance: int = 5
    # Slow-model memory recall & controlled bash tool loop
    allow_slow_bash: bool = True
    slow_bash_timeout_s: float = 30.0
    slow_max_tool_rounds: int = 5
    # Lightweight cross-platform AX Tree / UIA hybrid perception
    ui_tree_enabled: bool = True
    ui_tree_max_nodes: int = 80
    ui_tree_timeout_ms: int = 350
    screenshot_mode: str = "always"  # "always" | "auto" (skip screenshot when AX/UIA is dense) | "off"
    ops_group_enabled: bool = True
    ops_group_max_steps: int = 16
    planner_prewarm_enabled: bool = True
    planner_prewarm_interval_s: float = 45.0
    # Windows DPI & Sidecar safety/frame stream defaults
    dpi_mode: str = "per_monitor_v2"
    safety_confirm_enabled: bool = True
    safety_confirm_timeout_s: float = 60.0
    sidecar_frame_fps: float = 1.0


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    vad: VADConfig = field(default_factory=VADConfig)
    asr: ASRConfig = field(default_factory=ASRConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)


def _apply_section(target: Any, data: dict[str, Any]) -> None:
    for k, v in data.items():
        if hasattr(target, k):
            setattr(target, k, v)


def _load_local_env(env_path: Path) -> None:
    """Populate missing env vars from a local gitignored `.env.local` file."""
    if not env_path.is_file():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg = AppConfig()
    if path is not None:
        p = Path(path).expanduser().resolve()
        in_app_bundle = (
            ".app/Contents/" in p.as_posix()
            or "/resources/backend/" in p.as_posix().lower()
            or os.environ.get("SKYDIVE_PACKAGED", "").strip().lower() in {"1", "true", "yes"}
        )
        if in_app_bundle:
            _load_local_env(_default_user_data_dir() / ".env.local")
        _load_local_env(p.parent / ".env.local")
        with p.open("rb") as fh:
            raw = tomllib.load(fh)
        for sec in ("server", "llm", "context", "vad", "asr", "agent"):
            if isinstance(raw.get(sec), dict):
                _apply_section(getattr(cfg, sec), raw[sec])
        # Resolve relative runs_dir safely: never write inside a signed/read-only `.app` bundle or packaged install dir!
        runs_p = Path(cfg.context.runs_dir).expanduser()
        if not runs_p.is_absolute():
            base_dir = _default_user_data_dir() if (in_app_bundle or not os.access(p.parent, os.W_OK)) else p.parent
            cfg.context.runs_dir = str((base_dir / runs_p).resolve())
    else:
        runs_p = Path(cfg.context.runs_dir).expanduser()
        if not runs_p.is_absolute():
            cwd = _safe_cwd()
            if cwd is None or not os.access(cwd, os.W_OK):
                cfg.context.runs_dir = str((_default_user_data_dir() / runs_p).resolve())

    if v := os.environ.get("SKYDIVE_DS_HOST"):
        cfg.server.host = v
    if v := os.environ.get("SKYDIVE_DS_PORT"):
        cfg.server.port = int(v)
    if v := os.environ.get("SKYDIVE_DS_DIALECT"):
        cfg.llm.dialect = v
    if v := os.environ.get("SKYDIVE_LLM_PROVIDER"):
        cfg.llm.provider = v.strip().lower()
    if v := os.environ.get("SKYDIVE_ANTIGRAVITY_MODEL"):
        cfg.llm.antigravity_model = v.strip()
    if v := os.environ.get("SKYDIVE_DPI_MODE"):
        cfg.agent.dpi_mode = v.strip().lower()
    if v := (os.environ.get("SKYDIVE_API_BASE_URL") or os.environ.get("SKYDIVE_DS_LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL")):
        cfg.llm.base_url = v.rstrip("/")
    if v := (os.environ.get("SKYDIVE_MODEL") or os.environ.get("SKYDIVE_DS_LLM_MODEL")):
        cfg.llm.model = v
    if v := (
        os.environ.get("SKYDIVE_LLM_API_KEY")
        or os.environ.get("SKYDIVE_API_TOKEN")
        or os.environ.get("SKYDIVE_DS_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    ):
        cfg.llm.api_key_value = v
    if v := (os.environ.get("SKYDIVE_FALLBACK_API_BASE_URL") or os.environ.get("SKYDIVE_FALLBACK_LLM_BASE_URL")):
        cfg.llm.fallback_base_url = v.rstrip("/")
    if v := (os.environ.get("SKYDIVE_FALLBACK_MODEL") or os.environ.get("SKYDIVE_FALLBACK_LLM_MODEL")):
        cfg.llm.fallback_model = v
    if v := (os.environ.get("SKYDIVE_FALLBACK_API_TOKEN") or os.environ.get("SKYDIVE_FALLBACK_API_KEY")):
        cfg.llm.fallback_api_key_value = v
    if v := (os.environ.get("SKYDIVE_ASR_MODE") or os.environ.get("SKYDIVE_DS_ASR_MODE")):
        cfg.asr.mode = v
    if v := os.environ.get("SKYDIVE_LOCAL_ASR_DIR"):
        cfg.asr.local_model_dir = v
    if v := (os.environ.get("SKYDIVE_ASR_URL") or os.environ.get("SKYDIVE_DS_ASR_ENDPOINT")):
        cfg.asr.endpoint = v
    if v := (os.environ.get("SKYDIVE_ASR_MODEL") or os.environ.get("SKYDIVE_DS_ASR_MODEL")):
        cfg.asr.model = v
    if v := (
        os.environ.get("SKYDIVE_ASR_API_KEY")
        or os.environ.get("SKYDIVE_ASR_TOKEN")
        or os.environ.get("SKYDIVE_DS_ASR_API_KEY")
    ):
        cfg.asr.api_key_value = v
    if v := os.environ.get("SKYDIVE_DS_DRY_RUN"):
        cfg.agent.dry_run = v.lower() in {"1", "true", "yes", "on"}
    if v := os.environ.get("SKYDIVE_REFLECT_MODE"):
        mode_v = v.strip().lower()
        if mode_v in ("always", "smart", "turbo"):
            cfg.agent.reflect_mode = mode_v
    if v := os.environ.get("SKYDIVE_ADAPTIVE_SETTLE"):
        cfg.agent.adaptive_settle_ms = v.lower() in {"1", "true", "yes", "on"}
    if v := os.environ.get("SKYDIVE_ANNOTATE_POINTER"):
        cfg.agent.annotate_pointer_marker = v.lower() in {"1", "true", "yes", "on"}
    if v := os.environ.get("SKYDIVE_COORD_RULER"):
        cfg.agent.annotate_coord_ruler = v.lower() in {"1", "true", "yes", "on"}
    if v := os.environ.get("SKYDIVE_COORD_SPACE"):
        cs_v = v.strip().lower()
        if cs_v in ("pixel", "1000", "normalized"):
            cfg.agent.coord_space = cs_v
    if v := os.environ.get("SKYDIVE_UI_TREE"):
        cfg.agent.ui_tree_enabled = v.lower() in {"1", "true", "yes", "on"}
    if v := os.environ.get("SKYDIVE_SCREENSHOT_MODE"):
        sm_v = v.strip().lower()
        if sm_v in ("always", "auto", "off"):
            cfg.agent.screenshot_mode = sm_v
    if v := os.environ.get("SKYDIVE_OPS_GROUP"):
        cfg.agent.ops_group_enabled = v.lower() in {"1", "true", "yes", "on"}
    if v := os.environ.get("SKYDIVE_PLANNER_PREWARM"):
        cfg.agent.planner_prewarm_enabled = v.lower() in {"1", "true", "yes", "on"}
    if v := (os.environ.get("SKYDIVE_TARGET") or os.environ.get("SKYDIVE_DEVICE_TARGET")):
        cfg.agent.device_target = v.strip().lower()
    if v := (os.environ.get("SKYDIVE_ADB_SERIAL") or os.environ.get("ANDROID_SERIAL")):
        cfg.agent.adb_serial = v.strip()
    if v := os.environ.get("SKYDIVE_ADB_PATH"):
        cfg.agent.adb_path = v.strip()
    if v := os.environ.get("SKYDIVE_RUNS_MAX_COUNT"):
        try:
            cfg.context.runs_max_count = max(0, int(v.strip()))
        except ValueError:
            pass
    if v := os.environ.get("SKYDIVE_RUNS_MAX_AGE_DAYS"):
        try:
            cfg.context.runs_max_age_days = max(0.0, float(v.strip()))
        except ValueError:
            pass
    return cfg
