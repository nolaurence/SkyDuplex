"""Local Omni GGUF model catalog, GPU/VRAM checker, resumable downloader & C++ llama.cpp-omni runner.

Zero PyTorch / zero transformers dependency — all local models run via lightweight C++
`OpenBMB/llama.cpp-omni` (`llama-omni-server`) or `ggml-org/llama.cpp` (`llama-server`)
with CUDA or Vulkan hardware acceleration.

Built-in GGUF catalog:
  1. MiniCPM-o 4.5 (9B · GGUF Q4_K_M)      -> OpenBMB/MiniCPM-o-4_5-gguf (~8.6 GB, full-duplex voice)
  2. Qwen3-Omni (30B-A3B MoE · GGUF Q4_K_M) -> ggml-org/Qwen3-Omni-30B-A3B-Instruct-GGUF (~20.5 GB, local VLM)
  3. Baichuan-Omni-1.5 (7B · 自定义 GGUF)    -> 支持填写自定义 GGUF 仓库或导入本地 .gguf 文件（无 404 默认仓）
"""
from __future__ import annotations

import asyncio
import atexit
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .llama_omni_runner import (
    LlamaOmniRuntimeManager,
    build_cpp_server_command,
    discover_local_o55_dir,
    kill_stale_listeners_on_port,
    locate_gguf_artifacts,
    pick_best_cuda_gpu,
    verify_gguf_header,
)

_OFFLOAD_LAYERS_RE = re.compile(r"offloaded\s+(\d+)\s*/\s*(\d+)\s+layers", re.IGNORECASE)
_TENSOR_LOAD_RE = re.compile(r"(?:load_tensors|llm_load_tensors|loading model tensors)", re.IGNORECASE)
_DEVICE_INIT_RE = re.compile(r"(?:using device|ggml_cuda_init|found\s+\d+\s+CUDA|Vulkan\d*)", re.IGNORECASE)
_KV_ALLOC_RE = re.compile(r"(?:kv_cache|kv self size|compute buffer|llama_new_context|graph_reserve)", re.IGNORECASE)
_MM_TTS_RE = re.compile(r"(?:vpm|apm|mmproj|clip_model_load|token2wav|tts_model|omni_init|whisper|siglip)", re.IGNORECASE)
_HTTP_LISTEN_RE = re.compile(r"(?:HTTP server is listening|server is listening on|all slots are idle)", re.IGNORECASE)
_FATAL_ERR_RE = re.compile(r"(?:out of memory|cudaMalloc failed|failed to load model|invalid gguf|abort\(\))", re.IGNORECASE)


def parse_llama_load_progress(
    line: str,
    *,
    current_progress: float = 0.08,
    current_stage: str = "正在启动 C++ 推理引擎...",
) -> tuple[float, str, int | None, int | None, str | None]:
    """Extract monotonic `(progress, stage, layers_loaded, layers_total, fatal_error)` from llama.cpp stdout."""
    s = (line or "").strip()
    if not s:
        return current_progress, current_stage, None, None, None

    if _FATAL_ERR_RE.search(s):
        return current_progress, f"加载异常：{s[:120]}", None, None, s[:220]

    if m := _OFFLOAD_LAYERS_RE.search(s):
        loaded = int(m.group(1))
        total = max(1, int(m.group(2)))
        ratio = max(0.0, min(1.0, loaded / float(total)))
        prog = max(current_progress, 0.22 + 0.48 * ratio)
        return prog, f"正在将模型权重写入显存（{loaded}/{total} 层）...", loaded, total, None

    if _HTTP_LISTEN_RE.search(s):
        return max(current_progress, 0.94), "推理服务端口已监听，等待健康检查就绪...", None, None, None

    if _MM_TTS_RE.search(s):
        return max(current_progress, 0.84), "正在加载视觉 / 语音与 TTS 模块到显存...", None, None, None

    if _KV_ALLOC_RE.search(s):
        return max(current_progress, 0.75), "正在分配 KV Cache 与显存计算缓冲区...", None, None, None

    if _TENSOR_LOAD_RE.search(s):
        return max(current_progress, 0.35), "正在读取 GGUF 权重张量到显存...", None, None, None

    if _DEVICE_INIT_RE.search(s):
        return max(current_progress, 0.18), "正在初始化 GPU（CUDA / Vulkan）设备...", None, None, None

    # llama.cpp prints progress dots (`.....`) while reading tensors
    if len(s) >= 2 and set(s) <= {"."}:
        bumped = min(0.72, max(current_progress, 0.25) + 0.04)
        return bumped, "正在持续读取 GGUF 模型权重到显存...", None, None, None

    return current_progress, current_stage, None, None, None


class _Win32KillOnCloseJob:
    """Windows Kernel Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`.

    Guarantees child processes (`llama-omni-server.exe` / `llama-server.exe`) are immediately
    terminated by the OS kernel whenever Python exits, crashes, or the `.bat` console window closes.
    """

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform != "win32":
            return
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            hjob = kernel32.CreateJobObjectW(None, None)
            if not hjob:
                return

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            kernel32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
            ]
            kernel32.SetInformationJobObject.restype = ctypes.c_int
            ok = kernel32.SetInformationJobObject(
                hjob,
                self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = int(hjob)
            else:
                kernel32.CloseHandle(hjob)
        except Exception:
            self._handle = None

    def assign_pid(self, pid: int | None) -> bool:
        if not pid or not self._handle or sys.platform != "win32":
            return False
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.AssignProcessToJobObject.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            hproc = kernel32.OpenProcess(self._PROCESS_SET_QUOTA | self._PROCESS_TERMINATE, 0, int(pid))
            if not hproc:
                return False
            try:
                return bool(kernel32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), hproc))
            finally:
                kernel32.CloseHandle(hproc)
        except Exception:
            return False

    def close(self) -> None:
        if not self._handle or sys.platform != "win32":
            return
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))  # type: ignore[attr-defined]
        except Exception:
            pass
        finally:
            self._handle = None


@dataclass(frozen=True)
class LocalModelSpec:
    id: str
    name: str
    vendor: str
    params: str
    quant: str
    description: str
    modalities: tuple[str, ...]
    full_duplex: bool
    modelscope_repo: str
    huggingface_repo: str
    allow_patterns: tuple[str, ...]
    ignore_patterns: tuple[str, ...]
    estimated_disk_gb: float
    min_vram_gb: float
    recommended_vram_gb: float
    default_serve_port: int
    protocol: str  # "llama_omni_duplex" | "openai_compat"
    role: str  # "full_duplex_voice" | "local_vlm"
    custom_repo_required: bool = False


LOCAL_OMNI_CATALOG: tuple[LocalModelSpec, ...] = (
    LocalModelSpec(
        id="minicpm-o-5.5",
        name="MiniCPM-o 5.5 (Q4_K_M GGUF · 推荐)",
        vendor="面壁智能 (OpenBMB)",
        params="MiniCPM-o 5.5",
        quant="Q4_K_M + F16 Omni + Token2Wav",
        description="新一代端侧原生全双工全模态 GGUF 套件（支持原生 Tool Calling、全双工音视频流与本地目录自动探测；Apple Silicon 建议 32GB 统一内存，支持 ModelScope/HF 双源断点续传）。",
        modalities=("audio", "video", "image", "text"),
        full_duplex=True,
        modelscope_repo="OpenBMB/MiniCPM-o-5_5-gguf",
        huggingface_repo="openbmb/MiniCPM-o-5_5-gguf",
        allow_patterns=(
            "MiniCPM-o-5_5-Q4_K_M.gguf",
            "model.gguf",
            "audio/*.gguf",
            "vision/*.gguf",
            "tts/*.gguf",
            "token2wav-gguf/*.gguf",
            "configuration.json",
            "README.md",
        ),
        ignore_patterns=("*.mlmodelc*", "*F16.gguf"),
        estimated_disk_gb=23.0,
        min_vram_gb=20.0,
        recommended_vram_gb=32.0,
        default_serve_port=8795,
        protocol="llama_omni_duplex",
        role="full_duplex_voice",
        custom_repo_required=False,
    ),
    LocalModelSpec(
        id="minicpm-o-4.5",
        name="MiniCPM-o 4.5 (GGUF)",
        vendor="面壁智能 (OpenBMB)",
        params="9B",
        quant="Q4_K_M + F16 Omni",
        description="端侧原生全双工全模态 GGUF 量化套件（含 LLM Q4_K_M、Vision、Audio、TTS 与 Token2Wav），由 C++ llama-omni-server 驱动并通过 /v1/local-omni/ws 接入语音前台。",
        modalities=("audio", "video", "image", "text"),
        full_duplex=True,
        modelscope_repo="OpenBMB/MiniCPM-o-4_5-gguf",
        huggingface_repo="openbmb/MiniCPM-o-4_5-gguf",
        allow_patterns=(
            "MiniCPM-o-4_5-Q4_K_M.gguf",
            "audio/*.gguf",
            "vision/*.gguf",
            "tts/*.gguf",
            "token2wav-gguf/*.gguf",
            "configuration.json",
            "README.md",
        ),
        ignore_patterns=("*.mlmodelc*", "MiniCPM-o-4_5-F16.gguf"),
        estimated_disk_gb=8.6,
        min_vram_gb=8.5,
        recommended_vram_gb=10.0,
        default_serve_port=8795,
        protocol="llama_omni_duplex",
        role="full_duplex_voice",
        custom_repo_required=False,
    ),
    LocalModelSpec(
        id="qwen3-omni",
        name="Qwen3-Omni 30B-A3B (GGUF)",
        vendor="阿里云 (Qwen · ggml-org GGUF)",
        params="30B-A3B MoE",
        quant="Q4_K_M + mmproj Q8_0",
        description="阿里全模态 MoE 官方 ggml-org GGUF 量化版（激活参数 3B），由 C++ llama-server 启动为本地 OpenAI 兼容 VLM 后端（可搭配内置 SenseVoice 本地语音使用）。",
        modalities=("audio", "video", "image", "text"),
        full_duplex=False,
        modelscope_repo="ggml-org/Qwen3-Omni-30B-A3B-Instruct-GGUF",
        huggingface_repo="ggml-org/Qwen3-Omni-30B-A3B-Instruct-GGUF",
        allow_patterns=(
            "*Q4_K_M.gguf",
            "mmproj-*Q8_0.gguf",
            "*.json",
            "README.md",
        ),
        ignore_patterns=("*bf16.gguf", "*Q8_0.gguf"),
        estimated_disk_gb=20.5,
        min_vram_gb=20.0,
        recommended_vram_gb=24.0,
        default_serve_port=8795,
        protocol="openai_compat",
        role="local_vlm",
        custom_repo_required=False,
    ),
    LocalModelSpec(
        id="baichuan-omni-1.5",
        name="Baichuan-Omni-1.5 (自定义 GGUF)",
        vendor="百川智能 (Baichuan · 自定义/本地导入)",
        params="7B",
        quant="自定义 GGUF",
        description="官方暂未提供公开 GGUF 仓库：请在下方填写第三方/自建 ModelScope 或 HuggingFace GGUF 仓库 ID，或直接点击「导入本地 .gguf 文件」后以本地 VLM 后端启动。",
        modalities=("audio", "video", "image", "text"),
        full_duplex=False,
        modelscope_repo="",
        huggingface_repo="",
        allow_patterns=("*.gguf", "*.json", "README.md"),
        ignore_patterns=(),
        estimated_disk_gb=6.5,
        min_vram_gb=8.0,
        recommended_vram_gb=10.0,
        default_serve_port=8795,
        protocol="openai_compat",
        role="local_vlm",
        custom_repo_required=True,
    ),
)

_CATALOG_BY_ID: dict[str, LocalModelSpec] = {spec.id: spec for spec in LOCAL_OMNI_CATALOG}


def _models_config_file() -> Path:
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive" / "local_models_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent" / "local_models_config.json"
    return Path.home() / ".local" / "share" / "skydive-agent" / "local_models_config.json"


def _load_models_config() -> dict[str, Any]:
    cfg_file = _models_config_file()
    try:
        if cfg_file.is_file():
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_models_config(patch: dict[str, Any]) -> None:
    cfg_file = _models_config_file()
    try:
        current = _load_models_config()
        current.update(patch)
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _load_saved_models_root() -> Path | None:
    raw = _load_models_config().get("modelsRoot")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return None


def _load_saved_github_mirror() -> str | None:
    if env_m := os.environ.get("SKYDIVE_GITHUB_MIRROR"):
        return env_m.strip()
    raw = _load_models_config().get("githubMirror")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _save_models_root(root: Path) -> None:
    _save_models_config({"modelsRoot": str(root)})


def _save_github_mirror(mirror: str) -> None:
    _save_models_config({"githubMirror": mirror})


def default_models_root() -> Path:
    if env_dir := os.environ.get("SKYDIVE_LOCAL_MODELS_DIR"):
        return Path(env_dir).expanduser()
    if saved := _load_saved_models_root():
        return saved
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive" / "local_models"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent" / "local_models"
    return Path.home() / ".local" / "share" / "skydive-agent" / "local_models"


def detect_local_gpus() -> dict[str, Any]:
    """Probe NVIDIA GPUs & total VRAM via `nvidia-smi` (non-blocking best-effort)."""
    gpus: list[dict[str, Any]] = []
    total_mb = 0
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            for line in proc.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2:
                    name = parts[0]
                    try:
                        mem_mb = int(float(parts[1]))
                    except ValueError:
                        mem_mb = 0
                    total_mb += mem_mb
                    gpus.append({"name": name, "vramGb": round(mem_mb / 1024.0, 1)})
    except Exception:
        pass
    return {
        "gpus": gpus,
        "gpuCount": len(gpus),
        "totalVramGb": round(total_mb / 1024.0, 1),
    }


def _vram_fit(spec: LocalModelSpec, total_vram_gb: float) -> str:
    if total_vram_gb <= 0:
        return "unknown"
    if total_vram_gb >= spec.recommended_vram_gb:
        return "recommended"
    if total_vram_gb >= spec.min_vram_gb:
        return "compatible"
    return "insufficient"


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file():
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _is_gguf_model_ready(model_dir: Path) -> bool:
    if not model_dir.is_dir():
        return False
    artifacts = locate_gguf_artifacts(model_dir)
    return artifacts["main"] is not None


class LocalModelManager:
    """Manages local Omni GGUF model catalog, resumable downloads, and C++ llama.cpp-omni serving."""

    def __init__(self, models_root: Path | None = None, *, runtime_root: Path | None = None) -> None:
        self.models_root = Path(models_root) if models_root is not None else default_models_root()
        self.models_root.mkdir(parents=True, exist_ok=True)
        self._gpu_info: dict[str, Any] | None = None
        self._downloads: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._server_proc: asyncio.subprocess.Process | None = None
        self._serving_model_id: str | None = None
        self._serving_port: int | None = None
        self._serving_engine: str | None = None
        self._serving_gpu_id: int | None = None
        self._omni_session_state: dict[str, Any] = {}
        self._server_log_tail: list[str] = []
        self._server_log_task: asyncio.Task[Any] | None = None
        self._serve_started_at: float = 0.0
        self._serve_progress: float = 0.0
        self._serve_stage: str = ""
        self._serve_layers_loaded: int | None = None
        self._serve_layers_total: int | None = None
        self._serve_error: str | None = None
        self._win_job = _Win32KillOnCloseJob()
        import weakref

        _self_ref = weakref.ref(self)

        def _atexit_cleanup() -> None:
            mgr = _self_ref()
            if mgr is not None:
                mgr.stop_server_sync()

        atexit.register(_atexit_cleanup)
        self.runtime_mgr = LlamaOmniRuntimeManager(
            runtime_root=runtime_root,
            github_mirror=_load_saved_github_mirror(),
            on_progress=lambda st: self._publish(
                {
                    "modelId": "__runtime__",
                    "status": st.get("status", "idle"),
                    "target": st.get("target", "llama_omni"),
                    "downloading": bool(st.get("downloading", False)),
                    "installed": bool(st.get("installed", False)),
                    "hasFullDuplexOmni": bool(st.get("hasFullDuplexOmni", False)),
                    "hasLlamaServer": bool(st.get("hasLlamaServer", False)),
                    "githubMirror": st.get("githubMirror", "auto"),
                    "activeMirror": st.get("activeMirror", ""),
                    "downloadedBytes": st.get("downloadedBytes", 0),
                    "totalBytes": st.get("totalBytes", 0),
                    "progress": st.get("progress", 0.0),
                    "speedBps": float(st.get("speedBps", 0.0)),
                    "message": st.get("message", ""),
                }
            ),
        )

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _publish(self, event: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except Exception:
                pass

    def gpu_info(self, *, refresh: bool = False) -> dict[str, Any]:
        if refresh or self._gpu_info is None:
            self._gpu_info = detect_local_gpus()
        return dict(self._gpu_info)

    def model_dir(self, model_id: str, custom_root: str | None = None) -> Path:
        root = Path(custom_root).expanduser() if custom_root else self.models_root
        # Dedicated `-gguf` folder so GGUF downloads never clash with legacy safetensors folders
        gguf_dir = root / f"{model_id}-gguf"
        legacy_dir = root / model_id
        if _is_gguf_model_ready(legacy_dir) and not gguf_dir.exists():
            return legacy_dir
        if model_id == "minicpm-o-5.5" and not _is_gguf_model_ready(gguf_dir):
            discovered = discover_local_o55_dir()
            if discovered is not None:
                return discovered
        return gguf_dir

    def set_models_root(self, new_root: str | Path, *, persist: bool = True) -> dict[str, Any]:
        raw = str(new_root or "").strip()
        if not raw:
            raise ValueError("模型存储路径不能为空")
        resolved = Path(raw).expanduser().resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        self.models_root = resolved
        if persist:
            _save_models_root(resolved)
        return self.list_models()

    def set_github_mirror(self, mirror: str | None, *, persist: bool = True) -> dict[str, Any]:
        norm = self.runtime_mgr.set_github_mirror(mirror)
        if persist:
            _save_github_mirror(norm)
        return self.list_models()

    def _build_serve_state_payload(
        self,
        *,
        ok: bool,
        status: str,
        error: str | None = None,
    ) -> dict[str, Any]:
        elapsed_s = round(max(0.0, time.monotonic() - self._serve_started_at), 1) if self._serve_started_at > 0 else 0.0
        if status == "ready":
            prog = 1.0
            stage = "模型已加载到显存，就绪可用"
        elif status == "error":
            prog = round(self._serve_progress, 3)
            stage = self._serve_stage or "模型加载失败"
        else:
            # Smooth asymptotic time estimate so the bar never stalls silently between C++ log lines
            time_hint = min(0.88, 0.10 + 0.78 * (1.0 - (1.0 / (1.0 + elapsed_s / 14.0))))
            prog = round(max(self._serve_progress, time_hint), 3)
            stage = self._serve_stage or "正在将 GGUF 模型加载到显存..."
        return {
            "ok": ok,
            "status": status,
            "device": self._serving_engine or "llama.cpp-omni",
            "progress": prog,
            "stage": stage,
            "elapsedSec": elapsed_s,
            "layersLoaded": self._serve_layers_loaded,
            "layersTotal": self._serve_layers_total,
            "logLine": self._server_log_tail[-1] if self._server_log_tail else "",
            "error": error if error is not None else self._serve_error,
        }

    def _probe_local_server_state(self) -> dict[str, Any] | None:
        if not self._serving_port or not self._server_proc:
            return None
        if self._server_proc.returncode is not None:
            err = self._serve_error or (
                " | ".join(self._server_log_tail[-2:])
                if self._server_log_tail
                else f"推理进程已退出 (code={self._server_proc.returncode})"
            )
            return self._build_serve_state_payload(ok=False, status="error", error=err)
        if self._serve_error:
            return self._build_serve_state_payload(ok=False, status="error", error=self._serve_error)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{self._serving_port}/health", timeout=0.35) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                data = json.loads(raw) if raw.startswith("{") else {"status": "ok"}
                st_str = str(data.get("status") or "").lower()
                is_ready = resp.status == 200 and st_str in ("ok", "ready", "")
                if is_ready:
                    self._serve_progress = 1.0
                    self._serve_stage = "模型已加载到显存，就绪可用"
                return self._build_serve_state_payload(
                    ok=is_ready,
                    status="ready" if is_ready else ("loading" if "load" in st_str else "ready"),
                    error=None,
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                self._serve_progress = max(self._serve_progress, 0.30)
                return self._build_serve_state_payload(ok=False, status="loading")
            return self._build_serve_state_payload(ok=False, status="starting")
        except Exception:
            return self._build_serve_state_payload(ok=False, status="starting")

    def list_models(self) -> dict[str, Any]:
        gpu = self.gpu_info()
        total_vram = float(gpu.get("totalVramGb") or 0.0)
        try:
            disk = shutil.disk_usage(self.models_root)
            free_gb = round(disk.free / (1024**3), 1)
        except OSError:
            free_gb = 0.0

        items: list[dict[str, Any]] = []
        for spec in LOCAL_OMNI_CATALOG:
            mdir = self.model_dir(spec.id)
            dl = self._downloads.get(spec.id) or {}
            is_downloading = dl.get("status") == "downloading"
            installed = (not is_downloading) and _is_gguf_model_ready(mdir)
            disk_bytes = _dir_size_bytes(mdir)
            status = dl.get("status") or ("installed" if installed else "not_installed")
            serving = (
                self._serving_model_id == spec.id
                and self._server_proc is not None
                and self._server_proc.returncode is None
            )
            items.append(
                {
                    **asdict(spec),
                    "modalities": list(spec.modalities),
                    "allow_patterns": list(spec.allow_patterns),
                    "ignore_patterns": list(spec.ignore_patterns),
                    "localDir": str(mdir),
                    "installed": installed,
                    "downloadedBytes": dl.get("downloadedBytes", disk_bytes),
                    "totalBytes": dl.get("totalBytes", int(spec.estimated_disk_gb * (1024**3))),
                    "progress": 1.0 if installed else float(dl.get("progress", 0.0)),
                    "speedBps": float(dl.get("speedBps", 0.0)),
                    "status": status,
                    "message": dl.get("message", "GGUF 已就绪" if installed else ""),
                    "vramFit": _vram_fit(spec, total_vram),
                    "serving": serving,
                    "serveUrl": f"http://127.0.0.1:{self._serving_port}" if serving and self._serving_port else None,
                    "openaiBaseUrl": (
                        f"http://127.0.0.1:{self._serving_port}/v1" if serving and self._serving_port else None
                    ),
                    "bridgeWsPath": (
                        "/v1/local-omni/ws" if serving and spec.role == "full_duplex_voice" else None
                    ),
                    "serveState": self._probe_local_server_state() if serving else None,
                    "serveLog": "\n".join(self._server_log_tail[-4:]) if serving else "",
                }
            )
        return {
            "modelsRoot": str(self.models_root),
            "freeDiskGb": free_gb,
            "hardware": gpu,
            "runtime": self.runtime_mgr.status(),
            "servingModelId": self._serving_model_id if (self._server_proc and self._server_proc.returncode is None) else None,
            "servingState": self._probe_local_server_state() if (self._server_proc and self._server_proc.returncode is None) else None,
            "models": items,
        }

    async def start_download(
        self,
        model_id: str,
        *,
        source: str = "modelscope",
        target_dir: str | None = None,
        custom_repo: str | None = None,
    ) -> dict[str, Any]:
        spec = _CATALOG_BY_ID.get(model_id)
        if spec is None:
            raise ValueError(f"Unknown local model id: {model_id}")
        existing = self._tasks.get(model_id)
        if existing is not None and not existing.done():
            return {"ok": True, "alreadyDownloading": True, "modelId": model_id, "state": self._downloads.get(model_id)}

        src_norm = "huggingface" if source.strip().lower() in ("hf", "huggingface") else "modelscope"
        repo_id = (custom_repo or "").strip() or (
            spec.huggingface_repo if src_norm == "huggingface" else spec.modelscope_repo
        )
        if not repo_id:
            raise ValueError(
                f"{spec.name} 暂无官方公开 GGUF 仓库，请在输入框填写自定义 ModelScope/HuggingFace GGUF 仓库 ID，"
                "或点击「导入本地 .gguf 文件」。"
            )

        dest_dir = Path(target_dir).expanduser() if target_dir else self.model_dir(model_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        cancel_ev = threading.Event()
        self._cancel_events[model_id] = cancel_ev
        total_est = int(spec.estimated_disk_gb * (1024**3))

        self._downloads[model_id] = {
            "modelId": model_id,
            "status": "downloading",
            "source": src_norm,
            "downloadedBytes": _dir_size_bytes(dest_dir),
            "totalBytes": total_est,
            "progress": 0.0,
            "speedBps": 0.0,
            "message": f"正在通过 {src_norm} 拉取 GGUF 量化权重 {repo_id}（支持断点续传）...",
        }
        self._publish(dict(self._downloads[model_id]))

        loop = asyncio.get_running_loop()

        async def _progress_poller(stop_ev: asyncio.Event) -> None:
            prev_bytes = _dir_size_bytes(dest_dir)
            prev_t = time.monotonic()
            while not stop_ev.is_set():
                await asyncio.sleep(0.8)
                cur_bytes = _dir_size_bytes(dest_dir)
                now = time.monotonic()
                dt = max(0.1, now - prev_t)
                speed = max(0.0, (cur_bytes - prev_bytes) / dt)
                prev_bytes, prev_t = cur_bytes, now
                prog = min(0.99, cur_bytes / max(1.0, float(total_est)))
                st = {
                    "modelId": model_id,
                    "status": "downloading",
                    "source": src_norm,
                    "downloadedBytes": cur_bytes,
                    "totalBytes": total_est,
                    "progress": round(prog, 4),
                    "speedBps": round(speed, 1),
                    "message": f"正在下载 {spec.name} ({cur_bytes / (1024**3):.2f} / ~{spec.estimated_disk_gb:.1f} GB)",
                }
                self._downloads[model_id] = st
                self._publish(dict(st))

        def _sync_download() -> str:
            if cancel_ev.is_set():
                raise RuntimeError("cancelled")
            allow = list(spec.allow_patterns) or None
            ignore = list(spec.ignore_patterns) or None
            if src_norm == "modelscope":
                from modelscope.hub.snapshot_download import snapshot_download  # type: ignore[import-not-found]

                return str(
                    snapshot_download(
                        repo_id,
                        local_dir=str(dest_dir),
                        allow_patterns=allow,
                        ignore_patterns=ignore,
                    )
                )
            from huggingface_hub import snapshot_download as hf_download  # type: ignore[import-not-found]

            return str(
                hf_download(
                    repo_id=repo_id,
                    local_dir=str(dest_dir),
                    allow_patterns=allow,
                    ignore_patterns=ignore,
                )
            )

        async def _runner() -> None:
            stop_poll = asyncio.Event()
            poller = asyncio.create_task(_progress_poller(stop_poll))
            try:
                await loop.run_in_executor(None, _sync_download)
                if cancel_ev.is_set():
                    raise asyncio.CancelledError()
                (dest_dir / ".skydive_complete").write_text(f"{spec.id}\n{src_norm}\n{repo_id}\n", encoding="utf-8")
                final_bytes = _dir_size_bytes(dest_dir)
                done_state = {
                    "modelId": model_id,
                    "status": "installed",
                    "source": src_norm,
                    "downloadedBytes": final_bytes,
                    "totalBytes": final_bytes or total_est,
                    "progress": 1.0,
                    "speedBps": 0.0,
                    "message": f"{spec.name} GGUF 下载完成，可立即通过 C++ llama.cpp-omni 启动",
                }
                self._downloads[model_id] = done_state
                self._publish(dict(done_state))
            except asyncio.CancelledError:
                cancel_state = {
                    "modelId": model_id,
                    "status": "cancelled",
                    "source": src_norm,
                    "downloadedBytes": _dir_size_bytes(dest_dir),
                    "totalBytes": total_est,
                    "progress": round(min(0.99, _dir_size_bytes(dest_dir) / max(1.0, float(total_est))), 4),
                    "speedBps": 0.0,
                    "message": "下载已暂停/取消，再次点击可断点续传",
                }
                self._downloads[model_id] = cancel_state
                self._publish(dict(cancel_state))
                raise
            except Exception as exc:
                err_state = {
                    "modelId": model_id,
                    "status": "error",
                    "source": src_norm,
                    "downloadedBytes": _dir_size_bytes(dest_dir),
                    "totalBytes": total_est,
                    "progress": round(min(0.99, _dir_size_bytes(dest_dir) / max(1.0, float(total_est))), 4),
                    "speedBps": 0.0,
                    "message": f"下载失败：{str(exc)[:220]}",
                }
                self._downloads[model_id] = err_state
                self._publish(dict(err_state))
            finally:
                stop_poll.set()
                poller.cancel()
                await asyncio.gather(poller, return_exceptions=True)

        task = asyncio.create_task(_runner())
        self._tasks[model_id] = task
        return {"ok": True, "modelId": model_id, "source": src_norm, "repo": repo_id, "localDir": str(dest_dir)}

    async def cancel_download(self, model_id: str) -> dict[str, Any]:
        if ev := self._cancel_events.get(model_id):
            ev.set()
        task = self._tasks.get(model_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return {"ok": True, "modelId": model_id, "cancelled": True}

    async def delete_model(self, model_id: str) -> dict[str, Any]:
        if model_id not in _CATALOG_BY_ID:
            raise ValueError(f"Unknown local model id: {model_id}")
        await self.cancel_download(model_id)
        if self._serving_model_id == model_id:
            await self.stop_server()
        mdir = self.model_dir(model_id)
        removed = False
        if mdir.exists():
            await asyncio.to_thread(shutil.rmtree, mdir, True)
            removed = True
        self._downloads.pop(model_id, None)
        self._publish(
            {
                "modelId": model_id,
                "status": "not_installed",
                "downloadedBytes": 0,
                "totalBytes": int(_CATALOG_BY_ID[model_id].estimated_disk_gb * (1024**3)),
                "progress": 0.0,
                "speedBps": 0.0,
                "message": "已删除本地 GGUF 模型文件",
            }
        )
        return {"ok": True, "modelId": model_id, "deleted": removed}

    def import_local_gguf(self, model_id: str, file_paths: list[str]) -> dict[str, Any]:
        """Import one or more local `.gguf` files into a model's directory (no remote download needed)."""
        spec = _CATALOG_BY_ID.get(model_id)
        if spec is None:
            raise KeyError(f"Unknown local model id: {model_id}")
        valid_paths: list[Path] = []
        for raw in file_paths:
            p = Path(str(raw).strip()).expanduser()
            if p.is_file() and p.suffix.lower() == ".gguf":
                valid_paths.append(p)
        if not valid_paths:
            raise ValueError("请选择至少一个有效的 .gguf 模型文件")

        dest_dir = self.model_dir(model_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        imported: list[str] = []
        for src in valid_paths:
            dst = dest_dir / src.name
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
            imported.append(src.name)

        (dest_dir / ".skydive_complete").write_text(
            f"{spec.id}\nlocal_import\n{','.join(imported)}\n",
            encoding="utf-8",
        )
        total_bytes = _dir_size_bytes(dest_dir)
        done_state = {
            "modelId": model_id,
            "status": "installed",
            "source": "local_import",
            "downloadedBytes": total_bytes,
            "totalBytes": total_bytes,
            "progress": 1.0,
            "speedBps": 0.0,
            "message": f"已导入 {len(imported)} 个本地 GGUF 文件：{', '.join(imported[:3])}",
        }
        self._downloads[model_id] = done_state
        self._publish(dict(done_state))
        return {
            "ok": True,
            "modelId": model_id,
            "imported": imported,
            "localDir": str(dest_dir),
            "downloadedBytes": total_bytes,
        }

    def get_active_omni_server(self) -> tuple[str, Path, str, dict[str, Any]] | None:
        """Return `(http_base_url, model_dir, model_id, shared_state)` when `llama-omni-server` is active."""
        if (
            self._server_proc is not None
            and self._server_proc.returncode is None
            and self._serving_port is not None
            and self._serving_model_id is not None
            and self._serving_engine == "llama.cpp-omni"
        ):
            return (
                f"http://127.0.0.1:{self._serving_port}",
                self.model_dir(self._serving_model_id),
                self._serving_model_id,
                self._omni_session_state,
            )
        return None

    async def start_server(
        self,
        model_id: str,
        *,
        port: int | None = None,
        custom_cmd: list[str] | None = None,
    ) -> dict[str, Any]:
        spec = _CATALOG_BY_ID.get(model_id)
        if spec is None:
            raise ValueError(f"Unknown local model id: {model_id}")
        mdir = self.model_dir(model_id)
        if not _is_gguf_model_ready(mdir):
            return {
                "ok": False,
                "error": f"{spec.name} 尚未下载 GGUF 权重（目录：{mdir}），请先点击「下载模型」。",
                "localDir": str(mdir),
            }

        await self.stop_server()
        serve_port = int(port or spec.default_serve_port)
        # Clear any orphan llama-server left listening on the target port from a previous run
        await asyncio.to_thread(kill_stale_listeners_on_port, serve_port)

        best_gpu = await asyncio.to_thread(pick_best_cuda_gpu)
        # Align with Comni vram_probe: 8K ctx needs >= 14GB free VRAM; drop to 4096 on tighter GPUs
        ctx_size = 8192 if (best_gpu is None or best_gpu[1] >= 14.0) else 4096

        cmd = custom_cmd
        engine_kind = "custom"
        if not cmd:
            cmd, engine_kind, err = build_cpp_server_command(
                model_id,
                mdir,
                port=serve_port,
                runtime_root=self.runtime_mgr.runtime_root,
                ctx_size=ctx_size,
            )
            if err or not cmd:
                return {"ok": False, "error": err or "未找到 C++ 推理引擎", "localDir": str(mdir)}

        proc_env = os.environ.copy()
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            proc_env.pop(k, None)
        proc_env["NO_PROXY"] = "*"
        if best_gpu is not None:
            # Pin to the single GPU with the most free VRAM (avoids WDDM display GPU OOM)
            proc_env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
            proc_env["CUDA_VISIBLE_DEVICES"] = str(best_gpu[0])

        self._server_log_tail.clear()
        self._omni_session_state = {}
        self._serve_started_at = time.monotonic()
        self._serve_progress = 0.08
        self._serve_stage = "正在拉起 C++ 推理引擎进程..."
        self._serve_layers_loaded = None
        self._serve_layers_total = None
        self._serve_error = None

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(Path(cmd[0]).parent) if Path(cmd[0]).is_file() else None,
            env=proc_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        # Bind child process to Windows Kill-On-Close Job Object so closing the .bat console
        # or killing Python ALWAYS terminates llama-omni-server.exe and frees VRAM immediately.
        self._win_job.assign_pid(proc.pid)

        self._server_proc = proc
        self._serving_model_id = model_id
        self._serving_port = serve_port
        self._serving_engine = engine_kind
        self._serving_gpu_id = best_gpu[0] if best_gpu is not None else None

        async def _tail_logs() -> None:
            important_kw = (
                "error",
                "ERR",
                "fail",
                "abort",
                "exception",
                "out of memory",
                "using device",
                "offloaded",
                "omni_init",
                "update_session_config",
                "LLM->TTS: text=",
                "RTF=",
                "HTTP server is listening",
                "ready",
            )
            try:
                assert proc.stdout is not None
                while True:
                    line_b = await proc.stdout.readline()
                    if not line_b:
                        break
                    line = line_b.decode("utf-8", errors="replace").strip()
                    if line:
                        self._server_log_tail.append(line)
                        if len(self._server_log_tail) > 40:
                            self._server_log_tail = self._server_log_tail[-40:]
                        prev_prog = self._serve_progress
                        prev_stage = self._serve_stage
                        new_prog, new_stage, l_loaded, l_total, fatal_err = parse_llama_load_progress(
                            line,
                            current_progress=self._serve_progress,
                            current_stage=self._serve_stage,
                        )
                        self._serve_progress = new_prog
                        self._serve_stage = new_stage
                        if l_loaded is not None:
                            self._serve_layers_loaded = l_loaded
                        if l_total is not None:
                            self._serve_layers_total = l_total
                        if fatal_err:
                            self._serve_error = fatal_err
                        if new_prog > prev_prog + 0.01 or new_stage != prev_stage or fatal_err:
                            self._publish(
                                {
                                    "modelId": model_id,
                                    "eventKind": "serve_loading",
                                    "status": "error" if fatal_err else "loading",
                                    "progress": round(new_prog, 3),
                                    "message": new_stage,
                                    "serveState": self._build_serve_state_payload(
                                        ok=False,
                                        status="error" if fatal_err else "loading",
                                        error=fatal_err,
                                    ),
                                }
                            )
                        # Only forward high-signal events to stdout to avoid flooding the terminal pipe
                        if (
                            any(k in line for k in important_kw)
                            and "LLM->TTS: text=''" not in line
                            and "Mel spectrogram ready" not in line
                        ):
                            print(f"[{engine_kind}:{model_id}] {line}", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        self._server_log_task = asyncio.create_task(_tail_logs())

        await asyncio.sleep(0.8)
        if proc.returncode is not None:
            tail = " | ".join(self._server_log_tail[-4:])
            self._server_proc = None
            self._serving_model_id = None
            self._serving_port = None
            self._serving_engine = None
            return {
                "ok": False,
                "error": f"C++ 推理引擎启动失败（退出码 {proc.returncode}）：{tail or '请检查 CUDA/Vulkan 驱动或 GGUF 完整性'}",
            }

        return {
            "ok": True,
            "modelId": model_id,
            "pid": proc.pid,
            "engine": engine_kind,
            "role": spec.role,
            "serveUrl": f"http://127.0.0.1:{serve_port}",
            "openaiBaseUrl": f"http://127.0.0.1:{serve_port}/v1",
            "bridgeWsPath": "/v1/local-omni/ws" if spec.role == "full_duplex_voice" else None,
            "wsUrl": "/v1/local-omni/ws" if spec.role == "full_duplex_voice" else None,
            "protocol": spec.protocol,
            "status": "loading",
            "serveState": self._build_serve_state_payload(ok=False, status="starting"),
        }

    def stop_server_sync(self) -> None:
        """Synchronous process-tree cleanup safe for `atexit` and emergency shutdown."""
        proc = self._server_proc
        stopped_port = self._serving_port
        self._server_proc = None
        self._serving_model_id = None
        self._serving_port = None
        self._serving_engine = None
        self._serving_gpu_id = None
        self._serve_started_at = 0.0
        self._serve_progress = 0.0
        self._serve_stage = ""
        self._serve_layers_loaded = None
        self._serve_layers_total = None
        self._serve_error = None
        old_out = self._omni_session_state.get("output_dir")
        self._omni_session_state = {}
        if isinstance(old_out, str) and old_out:
            shutil.rmtree(old_out, ignore_errors=True)
        if proc is not None and proc.returncode is None:
            try:
                if sys.platform == "win32" and proc.pid:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=6,
                        check=False,
                    )
                else:
                    proc.terminate()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if stopped_port:
            try:
                kill_stale_listeners_on_port(stopped_port)
            except Exception:
                pass

    async def stop_server(self) -> dict[str, Any]:
        log_task = self._server_log_task
        self._server_log_task = None
        if log_task is not None and not log_task.done():
            log_task.cancel()
            await asyncio.gather(log_task, return_exceptions=True)
        proc = self._server_proc
        self._server_proc = None
        stopped_id = self._serving_model_id
        stopped_port = self._serving_port
        self._serving_model_id = None
        self._serving_port = None
        self._serving_engine = None
        self._serving_gpu_id = None
        self._serve_started_at = 0.0
        self._serve_progress = 0.0
        self._serve_stage = ""
        self._serve_layers_loaded = None
        self._serve_layers_total = None
        self._serve_error = None
        old_out = self._omni_session_state.get("output_dir")
        self._omni_session_state = {}
        if isinstance(old_out, str) and old_out:
            shutil.rmtree(old_out, ignore_errors=True)
        if proc is not None and proc.returncode is None:
            try:
                if sys.platform == "win32" and proc.pid:
                    await asyncio.to_thread(
                        subprocess.run,
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=8,
                        check=False,
                    )
                else:
                    proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                proc.kill()
                await proc.wait()
        if stopped_port:
            await asyncio.to_thread(kill_stale_listeners_on_port, stopped_port)
        return {"ok": True, "stoppedModelId": stopped_id}

    async def aclose(self) -> None:
        await self.runtime_mgr.cancel_download()
        for mid in list(self._tasks.keys()):
            await self.cancel_download(mid)
        await self.stop_server()
        self._win_job.close()
