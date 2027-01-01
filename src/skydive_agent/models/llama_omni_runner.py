"""Lightweight C++ `OpenBMB/llama.cpp-omni` & `ggml-org/llama.cpp` runtime manager (zero PyTorch).

Cleanly manages two distinct prebuilt C++ runtimes with strict completion validation:
  1. `llama_omni` (`OpenBMB/llama.cpp-omni` -> `llama-omni-server.exe`):
     Native full-duplex omni-modal engine for MiniCPM-o 4.5 (HTTP SSE `/v1/stream/*`).
     Supports on-demand extraction from official `tc-mb/llama.cpp-omni` `Comni-Setup-win64.exe`
     (using `7z` / `7za`), plus auto-detection of existing Comni / `SKYDIVE_LLAMA_OMNI_BIN` installs.
  2. `llama_cpp` (`ggml-org/llama.cpp` -> `llama-server.exe`):
     Standard CUDA 12.4 / Vulkan GGUF OpenAI-compatible VLM server for Qwen3-Omni & custom GGUFs.
     Stages multi-zip downloads (`llama-*.zip` + `cudart-*.zip`) in a temporary directory and only
     marks ready AFTER every archive is extracted and required executable + CUDA DLLs are verified.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

LLAMA_CPP_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=5"
OMNI_RELEASES_API = "https://api.github.com/repos/tc-mb/llama.cpp-omni/releases/latest"
OMNI_REPO_URL = "https://github.com/OpenBMB/llama.cpp-omni"
OMNI_RELEASES_PAGE = "https://github.com/tc-mb/llama.cpp-omni/releases"

# Verified China GitHub Release acceleration mirrors (support HTTP 206 Range + binary integrity)
GITHUB_MIRROR_CHAIN: tuple[str, ...] = (
    "https://cdn.gh-proxy.com/",
    "https://cdn.gh-proxy.org/",
    "https://hk.gh-proxy.org/",
    "https://edgeone.gh-proxy.org/",
    "",  # Fallback: GitHub official direct
)


def normalize_mirror_mode(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val:
        return "auto"
    low = val.lower()
    if low in ("auto", "direct"):
        return low
    if not low.startswith(("http://", "https://")):
        val = "https://" + val
    return val.rstrip("/") + "/"


def _mirror_label(prefix: str) -> str:
    if not prefix:
        return "github.com 直连"
    cleaned = prefix.replace("https://", "").replace("http://", "").strip("/")
    return cleaned or prefix


def build_github_mirror_candidates(url: str, mirror_mode: str = "auto") -> list[tuple[str, str]]:
    """Build ordered `(mirror_label, resolved_url)` candidates for a GitHub Release download URL."""
    mode = normalize_mirror_mode(mirror_mode)
    if mode == "direct":
        return [(_mirror_label(""), url)]

    prefixes: list[str] = []
    if mode != "auto":
        prefixes.append(mode)
    for p in GITHUB_MIRROR_CHAIN:
        if p not in prefixes:
            prefixes.append(p)

    is_github_url = url.startswith(("https://github.com/", "https://objects.githubusercontent.com/"))
    out: list[tuple[str, str]] = []
    for p in prefixes:
        if not p or not is_github_url:
            out.append((_mirror_label(""), url))
            if not is_github_url:
                break
        else:
            out.append((_mirror_label(p), f"{p.rstrip('/')}/{url}"))
    return out


def validate_download_magic(filename: str, first_chunk: bytes, content_type: str = "") -> str | None:
    """Reject HTML error pages and verify binary magic headers (`.exe` -> MZ, `.zip` -> PK)."""
    ct_low = (content_type or "").lower()
    if "text/html" in ct_low:
        return f"响应 Content-Type 异常（{content_type}），疑似代理错误页"
    if not first_chunk:
        return "服务端返回空内容"
    head_l = first_chunk[:256].lstrip().lower()
    if head_l.startswith((b"<!doctype", b"<html", b"<head", b"<?xml")):
        return "下载内容为 HTML/XML 页面而非二进制文件"
    fname_low = filename.lower()
    if fname_low.endswith(".exe") and not first_chunk.startswith(b"MZ"):
        return f"EXE 文件魔数校验失败（期望 MZ，实际 {first_chunk[:4]!r}）"
    if fname_low.endswith(".zip") and not first_chunk.startswith(b"PK"):
        return f"ZIP 文件魔数校验失败（期望 PK，实际 {first_chunk[:4]!r}）"
    if fname_low.endswith((".tar.gz", ".tgz")) and not first_chunk.startswith(b"\x1f\x8b"):
        return f"TAR.GZ 文件魔数校验失败（期望 GZIP，实际 {first_chunk[:4]!r}）"
    return None


def _parse_content_range_total(header_val: str | None) -> int:
    if not header_val or "/" not in header_val:
        return 0
    tail = header_val.rsplit("/", 1)[-1].strip()
    try:
        return int(tail)
    except ValueError:
        return 0


def download_with_mirror_fallback(
    url: str,
    dest: Path,
    *,
    filename: str,
    mirror_mode: str = "auto",
    cancel_ev: threading.Event | None = None,
    on_progress: Callable[[str, int, int, float], None] | None = None,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    timeout_s: float = 45.0,
) -> str:
    """Download `url` to `dest` with China mirror auto-fallback, HTTP 206 resume & magic check.

    Returns the label of the mirror node that succeeded.
    """
    candidates = build_github_mirror_candidates(url, mirror_mode)
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []

    for idx, (label, cand_url) in enumerate(candidates):
        if cancel_ev is not None and cancel_ev.is_set():
            raise RuntimeError("cancelled")

        # Validate any existing partial file header before trying HTTP 206 Range resume
        existing_bytes = 0
        if dest.is_file():
            try:
                existing_bytes = dest.stat().st_size
                if existing_bytes > 0:
                    with dest.open("rb") as rf:
                        head = rf.read(256)
                    if validate_download_magic(filename, head):
                        dest.unlink(missing_ok=True)
                        existing_bytes = 0
            except OSError:
                dest.unlink(missing_ok=True)
                existing_bytes = 0

        headers = {"User-Agent": "SkyDuplex/0.0.2"}
        if existing_bytes > 0:
            headers["Range"] = f"bytes={existing_bytes}-"

        if on_progress:
            on_progress(label, existing_bytes, 0, 0.0)

        try:
            req = urllib.request.Request(cand_url, headers=headers)
            with urlopen_fn(req, timeout=timeout_s) as resp:
                status_code = getattr(resp, "status", None) or getattr(resp, "code", 200)
                if status_code not in (200, 206):
                    raise RuntimeError(f"HTTP {status_code}")

                resp_headers = getattr(resp, "headers", {}) or {}
                ct = str(resp_headers.get("Content-Type") or "")
                content_len = int(resp_headers.get("Content-Length") or 0)

                if status_code == 206 and existing_bytes > 0:
                    mode_open = "ab"
                    done_len = existing_bytes
                    total_len = _parse_content_range_total(resp_headers.get("Content-Range")) or (
                        existing_bytes + content_len if content_len > 0 else 0
                    )
                    need_magic = False
                else:
                    mode_open = "wb"
                    done_len = 0
                    total_len = content_len
                    need_magic = True

                first_chunk = resp.read(256 * 1024)
                if need_magic:
                    magic_err = validate_download_magic(filename, first_chunk, ct)
                    if magic_err:
                        raise RuntimeError(magic_err)
                elif not first_chunk and (total_len <= 0 or done_len < total_len):
                    raise RuntimeError("断点续传返回空数据")

                t_start = time.monotonic()
                bytes_this_attempt = 0
                last_report = t_start

                with dest.open(mode_open) as out:
                    if first_chunk:
                        out.write(first_chunk)
                        done_len += len(first_chunk)
                        bytes_this_attempt += len(first_chunk)
                    while True:
                        if cancel_ev is not None and cancel_ev.is_set():
                            raise RuntimeError("cancelled")
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        done_len += len(chunk)
                        bytes_this_attempt += len(chunk)
                        now = time.monotonic()
                        if on_progress and (now - last_report >= 0.35):
                            elapsed = max(0.05, now - t_start)
                            speed_bps = bytes_this_attempt / elapsed
                            last_report = now
                            on_progress(label, done_len, total_len, speed_bps)

                # Verify final length if Content-Length / Content-Range was provided
                if total_len > 0 and done_len < total_len:
                    raise RuntimeError(f"下载不完整（已写入 {done_len} / {total_len} 字节）")
                # Final header sanity check on disk
                with dest.open("rb") as verify_f:
                    final_err = validate_download_magic(filename, verify_f.read(256))
                    if final_err:
                        dest.unlink(missing_ok=True)
                        raise RuntimeError(final_err)

                if on_progress:
                    elapsed = max(0.05, time.monotonic() - t_start)
                    on_progress(label, done_len, total_len or done_len, bytes_this_attempt / elapsed)
                return label
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and existing_bytes > 0:
                # Stale/oversized .part file -> clear and let next mirror retry cleanly
                dest.unlink(missing_ok=True)
            errors.append(f"{label}: HTTP {exc.code}")
        except Exception as exc:
            if cancel_ev is not None and cancel_ev.is_set():
                raise RuntimeError("cancelled") from exc
            if "cancelled" in str(exc).lower():
                raise
            errors.append(f"{label}: {str(exc)[:120]}")

        # Keep partial file only when its header is verified valid so the next 206-capable mirror can resume
        if idx < len(candidates) - 1 and on_progress:
            on_progress(f"切换镜像({candidates[idx + 1][0]})", existing_bytes, 0, 0.0)

    raise RuntimeError(f"所有下载源均失败（{'；'.join(errors[-4:])}）")


def default_runtime_root() -> Path:
    if env_dir := os.environ.get("SKYDIVE_LLAMA_RUNTIME_DIR"):
        return Path(env_dir).expanduser()
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base / "MiniSkydive" / "runtimes" / "llama-omni"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent" / "runtimes" / "llama-omni"
    return Path.home() / ".local" / "share" / "skydive-agent" / "runtimes" / "llama-omni"


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if sys.platform == "win32" else stem


def _find_7z_executable() -> str | None:
    for name in ("7z", "7za", "7zz"):
        if found := shutil.which(name):
            return found
    if sys.platform == "win32":
        candidates = [
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
            Path(os.environ.get("LOCALAPPDATA") or "") / "Microsoft" / "WindowsApps" / "7z.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
    return None


def _verify_cuda_dlls_if_needed(exe_path: Path) -> bool:
    """When running a CUDA-linked Windows binary (`ggml-cuda.dll` present), ensure `cudart64_*.dll`
    and `cublas64_*.dll` exist either alongside the binary or on system PATH."""
    if sys.platform != "win32":
        return True
    parent = exe_path.parent
    has_ggml_cuda = any(parent.glob("ggml-cuda*.dll"))
    if not has_ggml_cuda:
        return True

    def _has_dll(pattern: str) -> bool:
        if any(parent.glob(pattern)):
            return True
        for pdir in os.environ.get("PATH", "").split(os.pathsep):
            if pdir and Path(pdir).is_dir() and any(Path(pdir).glob(pattern)):
                return True
        return False

    return _has_dll("cudart64_*.dll") and _has_dll("cublas64_*.dll")


def _has_omni_library(exe_path: Path) -> bool:
    """Check whether `exe_path.parent` contains the full-duplex Omni shared library (`omni.dll` / `libomni.*`)."""
    parent = exe_path.parent
    if sys.platform == "win32":
        return (parent / "omni.dll").is_file() or any(parent.glob("omni*.dll"))
    return any(parent.glob("libomni.so*")) or any(parent.glob("libomni*.dylib"))


def _is_full_duplex_omni_binary(exe_path: Path) -> bool:
    if not exe_path.is_file():
        return False
    if not _verify_cuda_dlls_if_needed(exe_path):
        return False
    return exe_path.stem.lower() == "llama-omni-server" or _has_omni_library(exe_path)


def _comni_install_dirs() -> list[Path]:
    if sys.platform != "win32":
        return []
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    prog_files = Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files")
    return [
        local_app / "Comni",
        local_app / "Programs" / "Comni",
        prog_files / "Comni",
    ]


def find_llama_omni_server(runtime_root: Path | None = None) -> Path | None:
    """Locate a complete `OpenBMB/llama.cpp-omni` full-duplex binary.

    Recognizes both:
      1. `llama-omni-server[.exe]` (normalized runtime install or PATH), and
      2. Comni's `llama-server[.exe]` paired with sibling `omni.dll` / `libomni.*`
         (e.g. `%LOCALAPPDATA%\\Comni\\_internal\\resources\\build\\bin\\Release\\llama-server.exe`).
    Plain `llama-server[.exe]` without `omni.dll` is NEVER misclassified as full-duplex.
    """
    if env_bin := os.environ.get("SKYDIVE_LLAMA_OMNI_BIN"):
        p = Path(env_bin).expanduser()
        if p.is_file() and _verify_cuda_dlls_if_needed(p):
            return p

    omni_exe = _exe_name("llama-omni-server")
    server_exe = _exe_name("llama-server")
    root = runtime_root or default_runtime_root()

    # 1. Fast direct checks for our managed runtime dir, o55-duplex/cpm-harness & official Comni layouts
    home = Path.home()
    direct_candidates: list[Path] = [
        root / "omni" / omni_exe,
        root / "omni" / server_exe,
        home / "o55-duplex" / "bin" / omni_exe,
        home / "o55-duplex" / omni_exe,
    ]
    if sys.platform == "darwin":
        direct_candidates.extend(
            [
                home / "Library" / "Caches" / "cpm-harness" / "o55" / "bin" / omni_exe,
                home / "Library" / "Caches" / "cpm-harness" / "o55" / omni_exe,
                Path("/opt/homebrew/bin") / omni_exe,
                Path("/usr/local/bin") / omni_exe,
            ]
        )
    for cdir in _comni_install_dirs():
        direct_candidates.extend(
            [
                cdir / "_internal" / "resources" / "build" / "bin" / "Release" / server_exe,
                cdir / "_internal" / "resources" / "build" / "bin" / "Release" / omni_exe,
                cdir / "resources" / "build" / "bin" / "Release" / server_exe,
                cdir / omni_exe,
            ]
        )
    for cand in direct_candidates:
        if _is_full_duplex_omni_binary(cand):
            return cand

    # 2. Recursive scan across managed runtime & Comni install roots (skip staging/dl_cache)
    search_dirs: list[Path] = [root / "omni", root / "bin", root, *_comni_install_dirs()]
    for d in search_dirs:
        if not d.is_dir():
            continue
        try:
            for pattern in (omni_exe, server_exe):
                for cand in d.rglob(pattern):
                    posix = cand.as_posix()
                    if ".staging" in posix or ".dl_cache" in posix:
                        continue
                    if _is_full_duplex_omni_binary(cand):
                        return cand
        except OSError:
            continue

    if found := shutil.which("llama-omni-server"):
        p = Path(found)
        if _verify_cuda_dlls_if_needed(p):
            return p
    return None


def find_llama_server(runtime_root: Path | None = None) -> Path | None:
    """Locate a verified C++ `llama-server` (CUDA / Vulkan GGUF server, skipping staging dirs).

    Falls back to a detected Comni `llama-omni-server` / `llama-server` (which also implements
    standard OpenAI-compatible GGUF serving) so users with Comni installed don't have to download
    an extra 400 MB runtime.
    """
    if env_bin := os.environ.get("SKYDIVE_LLAMA_SERVER_BIN"):
        p = Path(env_bin).expanduser()
        if p.is_file() and _verify_cuda_dlls_if_needed(p):
            return p
    exe = _exe_name("llama-server")
    root = runtime_root or default_runtime_root()
    for d in (root / "llama-cpp", root / "bin", root):
        if not d.is_dir():
            continue
        direct = d / exe
        if direct.is_file() and _verify_cuda_dlls_if_needed(direct):
            return direct
        try:
            for cand in d.rglob(exe):
                posix = cand.as_posix()
                if ".staging" in posix or ".dl_cache" in posix:
                    continue
                if cand.is_file() and _verify_cuda_dlls_if_needed(cand):
                    return cand
        except OSError:
            continue
    if found := shutil.which("llama-server"):
        p = Path(found)
        if _verify_cuda_dlls_if_needed(p):
            return p
    # Reuse installed Comni full-duplex binary if available (supports standard GGUF /v1/chat/completions too)
    if omni_fallback := find_llama_omni_server(runtime_root):
        return omni_fallback
    return None


def locate_gguf_artifacts(model_dir: Path) -> dict[str, Path | None]:
    """Discover main LLM GGUF + optional omni/multimodal GGUF components inside `model_dir`."""
    all_ggufs = sorted(model_dir.rglob("*.gguf")) if model_dir.is_dir() else []
    main_candidates: list[Path] = []
    mmproj: Path | None = None
    vision: Path | None = None
    audio: Path | None = None
    tts: Path | None = None
    projector: Path | None = None

    for p in all_ggufs:
        rel_low = p.relative_to(model_dir).as_posix().lower()
        name_low = p.name.lower()
        if "token2wav" in rel_low:
            continue
        if "mmproj" in name_low:
            if mmproj is None or "q8" in name_low or "f16" in name_low:
                mmproj = p
            continue
        if rel_low.startswith("vision/") or "vision" in name_low:
            vision = p
            continue
        if rel_low.startswith("audio/") or "audio" in name_low:
            audio = p
            continue
        if "projector" in name_low:
            projector = p
            continue
        if rel_low.startswith("tts/") or "-tts-" in name_low:
            tts = p
            continue
        main_candidates.append(p)

    main_model: Path | None = None
    for pref in ("q4_k_m", "q5_k_m", "q6_k", "q8_0", "q4_0", "f16", "model.gguf"):
        for cand in main_candidates:
            if pref in cand.name.lower():
                main_model = cand
                break
        if main_model is not None:
            break
    if main_model is None and main_candidates:
        main_model = max(main_candidates, key=lambda x: x.stat().st_size if x.exists() else 0)

    token2wav_dir = model_dir / "token2wav-gguf"
    token2wav_files = sorted(token2wav_dir.glob("*.gguf")) if token2wav_dir.is_dir() else []

    return {
        "main": main_model,
        "mmproj": mmproj or vision,
        "vision": vision,
        "audio": audio,
        "tts": tts,
        "projector": projector,
        "token2wav_dir": token2wav_dir if token2wav_files else None,
    }


def verify_gguf_header(path: Path) -> bool:
    """Return True if `path` exists and starts with the 4-byte `GGUF` magic header."""
    try:
        with path.open("rb") as fh:
            return fh.read(4) == b"GGUF"
    except OSError:
        return False


def verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    """Stream-verify a file's SHA-256 digest without loading it into memory."""
    expected = (expected_sha256 or "").strip().lower()
    if not expected or not path.is_file():
        return False
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest().lower() == expected
    except OSError:
        return False


def discover_local_o55_dir() -> Path | None:
    """Search standard local MiniCPM-o 5.5 GGUF directories (`CPM_O55_MODELS`, `~/o55-duplex/models`, Downloads)."""
    candidates: list[Path] = []
    if env_dir := os.environ.get("CPM_O55_MODELS"):
        candidates.append(Path(env_dir).expanduser())
    home = Path.home()
    candidates.append(home / "o55-duplex" / "models")
    candidates.append(home / "Downloads" / "MiniCPM-o-5.5-Q4_K_M")
    candidates.append(home / "Library" / "Caches" / "cpm-harness" / "o55" / "weights")
    for cand in candidates:
        if not cand.is_dir():
            continue
        arts = locate_gguf_artifacts(cand)
        if arts["main"] is not None and verify_gguf_header(arts["main"]) and arts["audio"] is not None:
            return cand
    return None


def pick_best_cuda_gpu() -> tuple[int, float] | None:
    """Pick the NVIDIA GPU index with the most free VRAM (via `nvidia-smi`).

    Returns `(gpu_index, free_gb)` or `None` if no NVIDIA GPU is available.
    """
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        best: tuple[int, float] | None = None
        for line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 2:
                continue
            try:
                idx = int(parts[0])
                free_gb = float(parts[1]) / 1024.0
            except ValueError:
                continue
            if best is None or free_gb > best[1]:
                best = (idx, free_gb)
        return best
    except Exception:
        return None


def kill_stale_listeners_on_port(port: int) -> None:
    """Kill any leftover `llama-server` / `llama-omni-server` process still LISTENING on `port`."""
    if sys.platform != "win32":
        return
    try:
        raw = subprocess.check_output(
            ["netstat", "-ano", "-p", "TCP"],
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        text = raw.decode("mbcs", errors="replace")
    except Exception:
        return
    suffix = f":{port}"
    own_pid = os.getpid()
    pids: set[int] = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != "TCP":
            continue
        if parts[3] != "LISTENING" or not parts[1].endswith(suffix):
            continue
        try:
            pid = int(parts[-1])
            if pid > 0 and pid != own_pid:
                pids.add(pid)
        except ValueError:
            pass
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=8,
                check=False,
            )
        except Exception:
            pass


def build_cpp_server_command(
    model_id: str,
    model_dir: Path,
    *,
    port: int = 8795,
    host: str = "127.0.0.1",
    runtime_root: Path | None = None,
    gpu_layers: int = 99,
    ctx_size: int = 16384,
) -> tuple[list[str] | None, str, str | None]:
    """Build C++ `llama-omni-server` (for MiniCPM-o 5.5 / 4.5 full-duplex) or `llama-server` (for VLM GGUFs).

    Returns `(cmd, engine_kind, error_message)`.
    """
    artifacts = locate_gguf_artifacts(model_dir)
    main_gguf = artifacts["main"]
    if main_gguf is None:
        return (
            None,
            "none",
            f"目录 {model_dir} 中未找到 GGUF 权重文件（*.gguf）。请先下载 GGUF 量化模型或导入本地 .gguf 文件。",
        )

    omni_bin = find_llama_omni_server(runtime_root)
    llama_bin = find_llama_server(runtime_root)
    # Cap CPU threads (prevents 32~64 OpenMP threads from starving Windows UI & audio callbacks)
    cpu_threads = str(max(2, min(6, (os.cpu_count() or 8) // 4)))

    # 1. MiniCPM-o 5.5 / 4.5 require `llama-omni-server` (`OpenBMB/llama.cpp-omni`) for full-duplex `/v1/stream/*`
    #    Note: vision/audio/tts/projector are initialized dynamically via `POST /v1/stream/omni_init`!
    if model_id in ("minicpm-o-5.5", "minicpm-o-4.5"):
        if omni_bin is None:
            label = "MiniCPM-o 5.5" if model_id == "minicpm-o-5.5" else "MiniCPM-o 4.5"
            return (
                None,
                "none",
                f"{label} 全双工语音需要 `llama-omni-server`（OpenBMB/llama.cpp-omni），"
                "通用 `llama-server` 不支持全双工音频流。请先在上方点击「安装 llama-omni-server」，"
                "或在 macOS/Linux 上自行编译后通过 `SKYDIVE_LLAMA_OMNI_BIN` 指定路径。",
            )
        cmd = [
            str(omni_bin),
            "--host",
            host,
            "--port",
            str(port),
            "--model",
            str(main_gguf),
            "--ctx-size",
            str(ctx_size),
            "--n-gpu-layers",
            str(gpu_layers),
            "--threads",
            cpu_threads,
            "--threads-batch",
            cpu_threads,
            "--threads-http",
            "4",
            "--repeat-penalty",
            "1.05",
            "--temp",
            "0.7",
        ]
        return cmd, "llama.cpp-omni", None

    # 2. Local VLM / Multimodal GGUF models (Qwen3-Omni, Baichuan-Omni GGUF) use standard `llama-server`
    if llama_bin is not None:
        cmd = [
            str(llama_bin),
            "-m",
            str(main_gguf),
            "--host",
            host,
            "--port",
            str(port),
            "-ngl",
            str(gpu_layers),
            "-c",
            str(ctx_size),
            "-t",
            cpu_threads,
            "--alias",
            model_id,
        ]
        if artifacts["mmproj"]:
            cmd.extend(["--mmproj", str(artifacts["mmproj"])])
        return cmd, "llama.cpp", None

    return (
        None,
        "none",
        "尚未安装通用 GGUF 推理引擎 `llama-server`（CUDA / Vulkan）。"
        "请先在上方点击「按需下载 llama-server（CUDA / Vulkan）」，全程零 PyTorch 依赖。",
    )


class LlamaOmniRuntimeManager:
    """Manages on-demand downloading, atomic staging, and DLL verification for C++ runtimes."""

    def __init__(
        self,
        runtime_root: Path | None = None,
        *,
        github_mirror: str | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root) if runtime_root is not None else default_runtime_root()
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        self._on_progress = on_progress
        self._task: asyncio.Task[Any] | None = None
        self._cancel_ev = threading.Event()
        env_mirror = os.environ.get("SKYDIVE_GITHUB_MIRROR")
        self._github_mirror = normalize_mirror_mode(github_mirror if github_mirror is not None else env_mirror)
        self._state: dict[str, Any] = {
            "status": "idle",  # idle | downloading | installed | error | cancelled
            "target": "llama_omni",  # llama_omni | llama_cpp
            "backend": "cuda",
            "githubMirror": self._github_mirror,
            "activeMirror": "",
            "speedBps": 0.0,
            "progress": 0.0,
            "downloadedBytes": 0,
            "totalBytes": 0,
            "message": "",
            "tag": "",
        }

    def set_github_mirror(self, mirror: str | None) -> str:
        norm = normalize_mirror_mode(mirror)
        self._github_mirror = norm
        self._state["githubMirror"] = norm
        return norm

    def status(self) -> dict[str, Any]:
        is_downloading = self._task is not None and not self._task.done()
        # Never report a target as ready while that target is mid-download/extract!
        active_target = self._state.get("target") if is_downloading else None

        omni_bin = None if active_target == "llama_omni" else find_llama_omni_server(self.runtime_root)
        llama_bin = None if active_target == "llama_cpp" else find_llama_server(self.runtime_root)

        has_omni = omni_bin is not None
        has_llama = llama_bin is not None
        installed = (not is_downloading) and (has_omni or has_llama)

        cur_status = "downloading" if is_downloading else self._state["status"]
        if cur_status == "idle" and installed:
            cur_status = "installed"
        elif cur_status == "installed" and not installed:
            cur_status = "idle"

        return {
            "runtimeDir": str(self.runtime_root),
            "installed": installed,
            "downloading": is_downloading,
            "omniServerPath": str(omni_bin) if omni_bin else "",
            "llamaServerPath": str(llama_bin) if llama_bin else "",
            "hasFullDuplexOmni": has_omni,
            "hasLlamaServer": has_llama,
            "has7z": _find_7z_executable() is not None,
            "repoUrl": OMNI_REPO_URL,
            "omniReleasesUrl": OMNI_RELEASES_PAGE,
            "mirrorPresets": [
                {"id": "auto", "label": "自动国内加速镜像（推荐 · 失败自动切换）"},
                {"id": "https://cdn.gh-proxy.com/", "label": "cdn.gh-proxy.com（国内高速）"},
                {"id": "https://cdn.gh-proxy.org/", "label": "cdn.gh-proxy.org"},
                {"id": "https://hk.gh-proxy.org/", "label": "hk.gh-proxy.org（香港节点）"},
                {"id": "https://edgeone.gh-proxy.org/", "label": "edgeone.gh-proxy.org"},
                {"id": "direct", "label": "GitHub 官方直连（不使用代理）"},
            ],
            **self._state,
            "githubMirror": self._github_mirror,
            "status": cur_status,
        }

    def _emit(self, **patch: Any) -> None:
        self._state.update(patch)
        if self._on_progress:
            try:
                self._on_progress(self.status())
            except Exception:
                pass

    @staticmethod
    def _extract_archive(archive_path: Path, dest_dir: Path, filename: str) -> None:
        low = filename.lower()
        if low.endswith((".tar.gz", ".tgz")):
            with tarfile.open(archive_path, "r:gz") as tf:
                try:
                    tf.extractall(dest_dir, filter="data")
                except TypeError:
                    tf.extractall(dest_dir)
        else:
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(dest_dir)

    @staticmethod
    def _ensure_executable(path: Path) -> None:
        if sys.platform != "win32" and path.is_file():
            try:
                mode = path.stat().st_mode
                path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass

    @staticmethod
    def _resolve_llama_cpp_win_assets(backend: str) -> tuple[str, list[tuple[str, str]]]:
        """Resolve Windows x64 CUDA or Vulkan prebuilt zip URLs from official `ggml-org/llama.cpp`."""
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "SkyDuplex/0.0.2"}) as client:
            resp = client.get(LLAMA_CPP_RELEASES_API)
            resp.raise_for_status()
            releases = resp.json()
        return LlamaOmniRuntimeManager._pick_llama_cpp_assets_from_releases(
            releases, backend=backend, plat="win32", arch="x86_64"
        )

    @staticmethod
    def _pick_llama_cpp_assets_from_releases(
        releases: list[dict[str, Any]],
        *,
        backend: str,
        plat: str | None = None,
        arch: str | None = None,
    ) -> tuple[str, list[tuple[str, str]]]:
        cur_plat = plat or sys.platform
        cur_arch = (arch or platform.machine() or "").lower()
        is_arm64 = cur_arch in ("arm64", "aarch64")
        prefer = "vulkan" if backend.strip().lower() == "vulkan" else "cuda"

        for rel in releases:
            assets = rel.get("assets") or []
            tag = str(rel.get("tag_name") or "")
            if cur_plat == "win32":
                if prefer == "vulkan":
                    for a in assets:
                        name = str(a.get("name") or "")
                        low = name.lower()
                        if "win" in low and "vulkan" in low and "x64" in low and low.endswith(".zip"):
                            return tag, [(name, str(a["browser_download_url"]))]
                else:
                    main_zip: tuple[str, str] | None = None
                    cudart_zip: tuple[str, str] | None = None
                    for a in assets:
                        name = str(a.get("name") or "")
                        low = name.lower()
                        if not (low.endswith(".zip") and "win" in low and "x64" in low and "cuda" in low):
                            continue
                        if low.startswith("cudart-") and "12.4" in low:
                            cudart_zip = (name, str(a["browser_download_url"]))
                        elif low.startswith("llama-") and "12.4" in low:
                            main_zip = (name, str(a["browser_download_url"]))
                    if main_zip is None:
                        for a in assets:
                            name = str(a.get("name") or "")
                            low = name.lower()
                            if (
                                low.endswith(".zip")
                                and "win" in low
                                and "x64" in low
                                and "cuda" in low
                                and low.startswith("llama-")
                            ):
                                main_zip = (name, str(a["browser_download_url"]))
                                break
                    if cudart_zip is None and main_zip is not None:
                        for a in assets:
                            name = str(a.get("name") or "")
                            low = name.lower()
                            if (
                                low.endswith(".zip")
                                and "win" in low
                                and "x64" in low
                                and "cuda" in low
                                and low.startswith("cudart-")
                            ):
                                cudart_zip = (name, str(a["browser_download_url"]))
                                break
                    if main_zip is not None:
                        picked = [main_zip]
                        if cudart_zip is not None:
                            picked.append(cudart_zip)
                        return tag, picked
            elif cur_plat == "darwin":
                arch_tok = "arm64" if is_arm64 else "x64"
                for a in assets:
                    name = str(a.get("name") or "")
                    low = name.lower()
                    if (
                        low.startswith("llama-")
                        and "macos" in low
                        and arch_tok in low
                        and low.endswith((".zip", ".tar.gz", ".tgz"))
                    ):
                        return tag, [(name, str(a["browser_download_url"]))]
            else:
                arch_tok = "arm64" if is_arm64 else "x64"
                fallback_linux: tuple[str, str] | None = None
                for a in assets:
                    name = str(a.get("name") or "")
                    low = name.lower()
                    if not (
                        low.startswith("llama-")
                        and ("ubuntu" in low or "linux" in low)
                        and arch_tok in low
                        and low.endswith((".zip", ".tar.gz", ".tgz"))
                    ):
                        continue
                    if prefer == "vulkan" and "vulkan" in low:
                        return tag, [(name, str(a["browser_download_url"]))]
                    if prefer != "vulkan" and "vulkan" not in low:
                        return tag, [(name, str(a["browser_download_url"]))]
                    if fallback_linux is None:
                        fallback_linux = (name, str(a["browser_download_url"]))
                if fallback_linux is not None:
                    return tag, [fallback_linux]

        if cur_plat == "win32":
            raise RuntimeError(f"未在官方发布列表找到 Windows x64 {prefer.upper()} 预编译压缩包")
        raise RuntimeError(f"未在 ggml-org/llama.cpp 发布列表找到 {cur_plat} ({cur_arch}) 预编译包")

    @staticmethod
    def _resolve_llama_cpp_assets(backend: str) -> tuple[str, list[tuple[str, str]]]:
        """Resolve platform-appropriate prebuilt archive URLs from official `ggml-org/llama.cpp`."""
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "SkyDuplex/0.0.2"}) as client:
            resp = client.get(LLAMA_CPP_RELEASES_API)
            resp.raise_for_status()
            releases = resp.json()
        return LlamaOmniRuntimeManager._pick_llama_cpp_assets_from_releases(releases, backend=backend)

    @staticmethod
    def _pick_omni_asset_from_release(
        rel: dict[str, Any],
        *,
        plat: str | None = None,
        arch: str | None = None,
    ) -> tuple[str, str, str]:
        cur_plat = plat or sys.platform
        cur_arch = (arch or platform.machine() or "").lower()
        is_arm64 = cur_arch in ("arm64", "aarch64")
        tag = str(rel.get("tag_name") or "")
        assets = rel.get("assets") or []

        if cur_plat == "win32":
            for a in assets:
                name = str(a.get("name") or "")
                low = name.lower()
                if "win64" in low and low.endswith(".zip"):
                    return tag, name, str(a["browser_download_url"])
            for a in assets:
                name = str(a.get("name") or "")
                low = name.lower()
                if "win64" in low and low.endswith(".exe"):
                    return tag, name, str(a["browser_download_url"])
            raise RuntimeError("未在 tc-mb/llama.cpp-omni 最新 Release 中找到 Windows x64 预编译包")

        if cur_plat == "darwin":
            arch_pref = "arm64" if is_arm64 else "x64"
            candidates: list[tuple[int, str, str]] = []
            for a in assets:
                name = str(a.get("name") or "")
                low = name.lower()
                if any(k in low for k in ("macos", "darwin", "osx")) and low.endswith((".zip", ".tar.gz", ".tgz")):
                    score = 2 if arch_pref in low else 1
                    candidates.append((score, name, str(a["browser_download_url"])))
            if candidates:
                candidates.sort(key=lambda x: x[0], reverse=True)
                _, name, url = candidates[0]
                return tag, name, url
            raise RuntimeError(
                "上游 tc-mb/llama.cpp-omni 最新 Release 暂未提供 macOS 预编译包。"
                "请在 Apple Silicon/macOS 上参考 OpenBMB/llama.cpp-omni 编译 `llama-omni-server`，"
                "或将已有二进制路径配置到环境变量 `SKYDIVE_LLAMA_OMNI_BIN`（或放入 ~/o55-duplex/bin/）后点击刷新。"
            )

        for a in assets:
            name = str(a.get("name") or "")
            low = name.lower()
            if ("linux" in low or "ubuntu" in low) and low.endswith((".zip", ".tar.gz", ".tgz")):
                return tag, name, str(a["browser_download_url"])
        raise RuntimeError(
            f"上游 tc-mb/llama.cpp-omni 最新 Release 暂未提供 {cur_plat} ({cur_arch}) 预编译包，"
            "请自行编译 OpenBMB/llama.cpp-omni 并通过 `SKYDIVE_LLAMA_OMNI_BIN` 指定路径。"
        )

    @staticmethod
    def _resolve_omni_win_asset() -> tuple[str, str, str]:
        """Resolve latest `tc-mb/llama.cpp-omni` Windows x64 package (`Comni-Setup-win64.exe` or zip)."""
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "SkyDuplex/0.0.2"}) as client:
            resp = client.get(OMNI_RELEASES_API)
            resp.raise_for_status()
            rel = resp.json()
        return LlamaOmniRuntimeManager._pick_omni_asset_from_release(rel, plat="win32", arch="x86_64")

    @staticmethod
    def _resolve_omni_asset() -> tuple[str, str, str]:
        """Resolve latest `tc-mb/llama.cpp-omni` package for the current OS/architecture."""
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "SkyDuplex/0.0.2"}) as client:
            resp = client.get(OMNI_RELEASES_API)
            resp.raise_for_status()
            rel = resp.json()
        return LlamaOmniRuntimeManager._pick_omni_asset_from_release(rel)

    def _download_file(
        self,
        url: str,
        dest: Path,
        *,
        filename: str,
        progress_start: float,
        progress_span: float,
        label: str,
    ) -> str:
        def _on_prog(mirror_label: str, done_len: int, total_len: int, speed_bps: float) -> None:
            frac = (done_len / max(1, total_len)) if total_len > 0 else 0.0
            speed_str = f" · {speed_bps / (1024**2):.2f} MB/s" if speed_bps > 0 else ""
            if total_len > 0:
                size_str = f"{done_len / (1024**2):.1f} / {total_len / (1024**2):.1f} MB"
            elif done_len > 0:
                size_str = f"{done_len / (1024**2):.1f} MB"
            else:
                size_str = "连接中"
            self._emit(
                activeMirror=mirror_label,
                downloadedBytes=done_len,
                totalBytes=total_len,
                speedBps=round(speed_bps, 1),
                progress=round(min(0.95, progress_start + frac * progress_span), 4),
                message=f"正在通过 {mirror_label} 下载 {label} ({size_str}{speed_str})...",
            )

        return download_with_mirror_fallback(
            url,
            dest,
            filename=filename,
            mirror_mode=self._github_mirror,
            cancel_ev=self._cancel_ev,
            on_progress=_on_prog,
        )

    def _install_llama_cpp_sync(self, backend: str) -> None:
        tag, asset_list = self._resolve_llama_cpp_assets(backend)
        self._emit(tag=tag, message=f"已定位 llama-server {tag}（共 {len(asset_list)} 个包），开始下载...")

        cache_dir = self.runtime_root / ".dl_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = self.runtime_root / ".staging_llama_cpp"
        final_dir = self.runtime_root / "llama-cpp"
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        total_assets = len(asset_list)
        downloaded_parts: list[Path] = []
        try:
            for idx, (fname, url) in enumerate(asset_list):
                if self._cancel_ev.is_set():
                    raise RuntimeError("cancelled")
                archive_path = cache_dir / f"{fname}.part"
                span = 0.85 / total_assets
                self._download_file(
                    url,
                    archive_path,
                    filename=fname,
                    progress_start=0.05 + idx * span,
                    progress_span=span * 0.85,
                    label=f"{fname} ({idx + 1}/{total_assets})",
                )
                downloaded_parts.append(archive_path)
                self._emit(message=f"正在解压 ({idx + 1}/{total_assets}) {fname} ...")
                self._extract_archive(archive_path, staging_dir, fname)

            # Strictly verify binary + required CUDA runtime DLLs BEFORE moving out of staging!
            exe_name = _exe_name("llama-server")
            found_exe = next((p for p in staging_dir.rglob(exe_name) if p.is_file()), None)
            if found_exe is None:
                raise RuntimeError("解压完成但未找到 llama-server 可执行文件")
            self._ensure_executable(found_exe)
            # Flatten nested DLLs next to llama-server.exe if cudart extracted to a subfolder
            if sys.platform == "win32":
                for dll in staging_dir.rglob("*.dll"):
                    if dll.parent != found_exe.parent:
                        shutil.copy2(dll, found_exe.parent / dll.name)
                if backend == "cuda" and not _verify_cuda_dlls_if_needed(found_exe):
                    raise RuntimeError("CUDA 运行库不完整（缺少 cudart64 / cublas64 DLL），已回滚")

            shutil.rmtree(final_dir, ignore_errors=True)
            staging_dir.rename(final_dir)
            (final_dir / ".runtime_complete.json").write_text(
                json.dumps({"target": "llama_cpp", "backend": backend, "tag": tag}, ensure_ascii=False),
                encoding="utf-8",
            )
            for p in downloaded_parts:
                p.unlink(missing_ok=True)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    @staticmethod
    def _find_extracted_omni_binary(search_root: Path) -> Path | None:
        omni_name = _exe_name("llama-omni-server")
        srv_name = _exe_name("llama-server")
        direct = search_root / "_internal" / "resources" / "build" / "bin" / "Release" / srv_name
        if direct.is_file() and _has_omni_library(direct):
            return direct
        # 1. Explicit llama-omni-server executable
        found = next((p for p in search_root.rglob(omni_name) if p.is_file()), None)
        if found is not None:
            return found
        # 2. Comni llama-server executable paired with omni.dll / libomni.*
        for cand in search_root.rglob(srv_name):
            if cand.is_file() and _has_omni_library(cand):
                return cand
        # 3. Last resort inside Comni archive: any llama-server executable
        return next((p for p in search_root.rglob(srv_name) if p.is_file()), None)

    def _install_llama_omni_sync(self) -> None:
        seven_zip = _find_7z_executable()
        tag, fname, url = self._resolve_omni_asset()
        self._emit(tag=tag, message=f"已定位 OpenBMB/llama.cpp-omni {tag} ({fname})，开始下载...")

        cache_dir = self.runtime_root / ".dl_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = self.runtime_root / ".staging_omni"
        extract_dir = staging_dir / "extracted"
        inno_dir = staging_dir / "inno_install"
        final_dir = self.runtime_root / "omni"
        shutil.rmtree(staging_dir, ignore_errors=True)
        extract_dir.mkdir(parents=True, exist_ok=True)

        pkg_path = cache_dir / f"{fname}.part"
        try:
            self._download_file(
                url,
                pkg_path,
                filename=fname,
                progress_start=0.05,
                progress_span=0.72,
                label=fname,
            )
            self._emit(progress=0.80, message=f"正在从 {fname} 提取全双工引擎与依赖库...")

            omni_exe: Path | None = None
            active_extract_root = extract_dir

            if fname.lower().endswith((".zip", ".tar.gz", ".tgz")):
                self._extract_archive(pkg_path, extract_dir, fname)
                omni_exe = self._find_extracted_omni_binary(extract_dir)
            else:
                # Step A: try 7z first when available (works for NSIS / 7z-SFX archives)
                if seven_zip:
                    subprocess.run(
                        [seven_zip, "x", "-y", f"-o{extract_dir}", str(pkg_path)],
                        capture_output=True,
                        text=True,
                        timeout=240,
                        check=False,
                    )
                    for nested in list(extract_dir.rglob("*.7z")) + list(extract_dir.rglob("*.zip")):
                        sub_out = nested.parent / (nested.stem + "_unpacked")
                        sub_out.mkdir(exist_ok=True)
                        subprocess.run(
                            [seven_zip, "x", "-y", f"-o{sub_out}", str(nested)],
                            capture_output=True,
                            text=True,
                            timeout=240,
                            check=False,
                        )
                    omni_exe = self._find_extracted_omni_binary(extract_dir)

                # Step B: Official Comni-Setup-*.exe is an Inno Setup 6.x installer (which 7z cannot unpack).
                # Run Inno Setup silently into an isolated staging dir (zero 7-Zip dependency required!).
                if omni_exe is None and sys.platform == "win32":
                    self._emit(progress=0.84, message=f"检测到 Inno Setup 安装包，正在静默解包 {fname}...")
                    inno_dir.mkdir(parents=True, exist_ok=True)
                    inno_exe = staging_dir / fname
                    shutil.copy2(pkg_path, inno_exe)
                    proc = subprocess.run(
                        [
                            str(inno_exe),
                            "/VERYSILENT",
                            "/SUPPRESSMSGBOXES",
                            "/NORESTART",
                            "/SP-",
                            "/CURRENTUSER",
                            "/NOICONS",
                            f"/DIR={inno_dir}",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=300,
                        check=False,
                    )
                    omni_exe = self._find_extracted_omni_binary(inno_dir)
                    active_extract_root = inno_dir
                    if omni_exe is None:
                        raise RuntimeError(
                            f"Inno Setup 静默提取失败 (rc={proc.returncode})，"
                            "请点击「打开 llama.cpp-omni 发布页」手动安装 Comni 后点击刷新。"
                        )

            if omni_exe is None:
                raise RuntimeError("已解包安装包，但未在其中找到 llama-omni-server / llama-server（含 omni 动态库）")

            self._emit(progress=0.92, message="正在整理可执行文件与全部动态链接库...")
            out_dir = staging_dir / "ready"
            out_dir.mkdir(parents=True, exist_ok=True)
            src_bin_dir = omni_exe.parent
            # Copy the binary (normalized to llama-omni-server[.exe]) + all sibling shared libs
            dst_exe = out_dir / _exe_name("llama-omni-server")
            shutil.copy2(omni_exe, dst_exe)
            self._ensure_executable(dst_exe)
            lib_globs = ("*.dll",) if sys.platform == "win32" else ("*.dylib", "*.so*")
            for pattern in lib_globs:
                for sibling in src_bin_dir.glob(pattern):
                    if sibling.is_file():
                        shutil.copy2(sibling, out_dir / sibling.name)
            # Also collect any omni/CUDA/runtime shared libs placed in sibling dirs inside the extracted tree
            for pattern in lib_globs:
                for lib in active_extract_root.rglob(pattern):
                    if not lib.is_file():
                        continue
                    low = lib.name.lower()
                    if any(k in low for k in ("omni", "ggml", "llama", "cudart", "cublas", "vulkan", "vcruntime", "msvcp", "omp")):
                        target_lib = out_dir / lib.name
                        if not target_lib.exists():
                            shutil.copy2(lib, target_lib)

            if not _verify_cuda_dlls_if_needed(dst_exe):
                raise RuntimeError("提取的 llama-omni-server 缺少必需的 CUDA 运行库 DLL")

            shutil.rmtree(final_dir, ignore_errors=True)
            out_dir.rename(final_dir)
            (final_dir / ".runtime_complete.json").write_text(
                json.dumps({"target": "llama_omni", "tag": tag, "source": fname}, ensure_ascii=False),
                encoding="utf-8",
            )
            pkg_path.unlink(missing_ok=True)
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    async def start_download(
        self,
        *,
        backend: str = "cuda",
        target: str = "llama_omni",
        mirror: str | None = None,
    ) -> dict[str, Any]:
        if self._task is not None and not self._task.done():
            return {"ok": True, "alreadyDownloading": True, "runtime": self.status()}

        if mirror is not None and str(mirror).strip():
            self.set_github_mirror(mirror)

        norm_target = "llama_cpp" if target.strip().lower() in ("llama_cpp", "llama-server", "vlm") else "llama_omni"
        norm_backend = "vulkan" if backend.strip().lower() == "vulkan" else "cuda"
        self._cancel_ev.clear()
        self._emit(
            status="downloading",
            target=norm_target,
            backend=norm_backend,
            activeMirror="",
            speedBps=0.0,
            progress=0.02,
            downloadedBytes=0,
            totalBytes=0,
            message=(
                "正在获取 OpenBMB/llama.cpp-omni 全双工预编译包..."
                if norm_target == "llama_omni"
                else f"正在查询 llama-server ({norm_backend.upper()}) 预编译包..."
            ),
        )

        loop = asyncio.get_running_loop()

        async def _runner() -> None:
            try:
                if norm_target == "llama_omni":
                    await loop.run_in_executor(None, self._install_llama_omni_sync)
                    self._emit(
                        status="installed",
                        progress=1.0,
                        message="全双工引擎 llama-omni-server（OpenBMB/llama.cpp-omni）已校验就绪！",
                    )
                else:
                    await loop.run_in_executor(None, self._install_llama_cpp_sync, norm_backend)
                    self._emit(
                        status="installed",
                        progress=1.0,
                        message=f"通用 GGUF 引擎 llama-server ({norm_backend.upper()}) 与运行库已全部校验就绪！",
                    )
            except Exception as exc:
                if self._cancel_ev.is_set() or "cancelled" in str(exc).lower():
                    self._emit(status="cancelled", message="引擎下载已取消")
                else:
                    self._emit(status="error", message=f"引擎安装失败：{str(exc)[:260]}")

        self._task = asyncio.create_task(_runner())
        return {"ok": True, "runtime": self.status()}

    async def cancel_download(self) -> dict[str, Any]:
        self._cancel_ev.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        return {"ok": True, "runtime": self.status()}
