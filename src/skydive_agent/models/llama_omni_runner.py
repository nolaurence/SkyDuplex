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
import json
import os
import shutil
import subprocess
import sys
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


def find_llama_omni_server(runtime_root: Path | None = None) -> Path | None:
    """Locate a complete `llama-omni-server` (`OpenBMB/llama.cpp-omni` full-duplex C++ binary)."""
    if env_bin := os.environ.get("SKYDIVE_LLAMA_OMNI_BIN"):
        p = Path(env_bin).expanduser()
        if p.is_file() and _verify_cuda_dlls_if_needed(p):
            return p
    exe = _exe_name("llama-omni-server")
    root = runtime_root or default_runtime_root()
    search_dirs: list[Path] = [
        root / "omni",
        root / "bin",
        root,
    ]
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        prog_files = Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files")
        search_dirs.extend(
            [
                local_app / "Programs" / "Comni",
                local_app / "Programs" / "Comni" / "resources",
                local_app / "Comni",
                prog_files / "Comni",
            ]
        )
    for d in search_dirs:
        if not d.is_dir():
            continue
        direct = d / exe
        if direct.is_file() and _verify_cuda_dlls_if_needed(direct):
            return direct
        try:
            for cand in d.rglob(exe):
                if ".staging" in cand.as_posix():
                    continue
                if cand.is_file() and _verify_cuda_dlls_if_needed(cand):
                    return cand
        except OSError:
            continue
    if found := shutil.which("llama-omni-server"):
        p = Path(found)
        if _verify_cuda_dlls_if_needed(p):
            return p
    return None


def find_llama_server(runtime_root: Path | None = None) -> Path | None:
    """Locate a verified C++ `llama-server` (CUDA / Vulkan GGUF server, skipping staging dirs)."""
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
                if ".staging" in cand.as_posix():
                    continue
                if cand.is_file() and _verify_cuda_dlls_if_needed(cand):
                    return cand
        except OSError:
            continue
    if found := shutil.which("llama-server"):
        p = Path(found)
        if _verify_cuda_dlls_if_needed(p):
            return p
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
    for pref in ("q4_k_m", "q5_k_m", "q6_k", "q8_0", "q4_0", "f16"):
        for cand in main_candidates:
            if pref in cand.name.lower():
                main_model = cand
                break
        if main_model is not None:
            break
    if main_model is None and main_candidates:
        main_model = max(main_candidates, key=lambda x: x.stat().st_size if x.exists() else 0)

    return {
        "main": main_model,
        "mmproj": mmproj or vision,
        "vision": vision,
        "audio": audio,
        "tts": tts,
        "projector": projector,
    }


def build_cpp_server_command(
    model_id: str,
    model_dir: Path,
    *,
    port: int = 8795,
    host: str = "127.0.0.1",
    runtime_root: Path | None = None,
    gpu_layers: int = 99,
    ctx_size: int = 8192,
) -> tuple[list[str] | None, str, str | None]:
    """Build C++ `llama-omni-server` (for MiniCPM-o 4.5 full-duplex) or `llama-server` (for VLM GGUFs).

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

    # 1. MiniCPM-o 4.5 requires `llama-omni-server` (`OpenBMB/llama.cpp-omni`) for full-duplex `/v1/stream/*`
    #    Note: vision/audio/tts/projector are initialized dynamically via `POST /v1/stream/omni_init`!
    if model_id == "minicpm-o-4.5":
        if omni_bin is None:
            return (
                None,
                "none",
                "MiniCPM-o 4.5 全双工语音需要 `llama-omni-server`（OpenBMB/llama.cpp-omni），"
                "通用 `llama-server` 不支持全双工音频流。请先在上方点击「按需安装 llama-omni-server（全双工）」。",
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
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root) if runtime_root is not None else default_runtime_root()
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        self._on_progress = on_progress
        self._task: asyncio.Task[Any] | None = None
        self._cancel_ev = threading.Event()
        self._state: dict[str, Any] = {
            "status": "idle",  # idle | downloading | installed | error | cancelled
            "target": "llama_omni",  # llama_omni | llama_cpp
            "backend": "cuda",
            "progress": 0.0,
            "downloadedBytes": 0,
            "totalBytes": 0,
            "message": "",
            "tag": "",
        }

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
            **self._state,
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
    def _resolve_llama_cpp_win_assets(backend: str) -> tuple[str, list[tuple[str, str]]]:
        """Resolve Windows x64 CUDA or Vulkan prebuilt zip URLs from official `ggml-org/llama.cpp`."""
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "MiniSkydive/0.3"}) as client:
            resp = client.get(LLAMA_CPP_RELEASES_API)
            resp.raise_for_status()
            releases = resp.json()

        prefer = "vulkan" if backend.strip().lower() == "vulkan" else "cuda"
        for rel in releases:
            assets = rel.get("assets") or []
            tag = str(rel.get("tag_name") or "")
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
                        if low.endswith(".zip") and "win" in low and "x64" in low and "cuda" in low and low.startswith("llama-"):
                            main_zip = (name, str(a["browser_download_url"]))
                            break
                if cudart_zip is None and main_zip is not None:
                    for a in assets:
                        name = str(a.get("name") or "")
                        low = name.lower()
                        if low.endswith(".zip") and "win" in low and "x64" in low and "cuda" in low and low.startswith("cudart-"):
                            cudart_zip = (name, str(a["browser_download_url"]))
                            break
                if main_zip is not None:
                    picked = [main_zip]
                    if cudart_zip is not None:
                        picked.append(cudart_zip)
                    return tag, picked
        raise RuntimeError(f"未在官方发布列表找到 Windows x64 {prefer.upper()} 预编译压缩包")

    @staticmethod
    def _resolve_omni_win_asset() -> tuple[str, str, str]:
        """Resolve latest `tc-mb/llama.cpp-omni` Windows x64 package (`Comni-Setup-win64.exe` or zip)."""
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "MiniSkydive/0.3"}) as client:
            resp = client.get(OMNI_RELEASES_API)
            resp.raise_for_status()
            rel = resp.json()
        tag = str(rel.get("tag_name") or "")
        assets = rel.get("assets") or []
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

    def _download_file(self, url: str, dest: Path, *, progress_start: float, progress_span: float, label: str) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": "MiniSkydive/0.3"})
        with urllib.request.urlopen(req, timeout=45) as resp, dest.open("wb") as out:
            total_len = int(resp.headers.get("Content-Length") or 0)
            done_len = 0
            last_report = time.monotonic()
            while True:
                if self._cancel_ev.is_set():
                    raise RuntimeError("cancelled")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done_len += len(chunk)
                now = time.monotonic()
                if now - last_report >= 0.35:
                    last_report = now
                    frac = (done_len / max(1, total_len)) if total_len > 0 else 0.5
                    self._emit(
                        downloadedBytes=done_len,
                        totalBytes=total_len,
                        progress=round(min(0.95, progress_start + frac * progress_span), 4),
                        message=f"正在下载 {label} ({done_len / (1024**2):.1f} / {total_len / (1024**2):.1f} MB)...",
                    )

    def _install_llama_cpp_sync(self, backend: str) -> None:
        tag, asset_list = self._resolve_llama_cpp_win_assets(backend)
        self._emit(tag=tag, message=f"已定位 llama-server {tag}（共 {len(asset_list)} 个包），开始下载...")

        staging_dir = self.runtime_root / ".staging_llama_cpp"
        final_dir = self.runtime_root / "llama-cpp"
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        total_assets = len(asset_list)
        try:
            for idx, (fname, url) in enumerate(asset_list):
                if self._cancel_ev.is_set():
                    raise RuntimeError("cancelled")
                zip_path = staging_dir / f".{fname}.part"
                span = 0.85 / total_assets
                self._download_file(
                    url,
                    zip_path,
                    progress_start=0.05 + idx * span,
                    progress_span=span * 0.85,
                    label=f"{fname} ({idx + 1}/{total_assets})",
                )
                self._emit(message=f"正在解压 ({idx + 1}/{total_assets}) {fname} ...")
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(staging_dir)
                zip_path.unlink(missing_ok=True)

            # Strictly verify binary + required CUDA runtime DLLs BEFORE moving out of staging!
            exe_name = _exe_name("llama-server")
            found_exe = next((p for p in staging_dir.rglob(exe_name) if p.is_file()), None)
            if found_exe is None:
                raise RuntimeError("解压完成但未找到 llama-server 可执行文件")
            # Flatten nested DLLs next to llama-server.exe if cudart extracted to a subfolder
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
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    def _install_llama_omni_sync(self) -> None:
        seven_zip = _find_7z_executable()
        if not seven_zip:
            raise RuntimeError(
                "未检测到 7z 解包工具，无法自动从 Comni-Setup-win64.exe 提取 llama-omni-server.exe。"
                "请安装 7-Zip，或点击「打开 llama.cpp-omni 发布页」手动安装 Comni 后点击刷新。"
            )
        tag, fname, url = self._resolve_omni_win_asset()
        self._emit(tag=tag, message=f"已定位 OpenBMB/llama.cpp-omni {tag} ({fname})，开始下载...")

        staging_dir = self.runtime_root / ".staging_omni"
        extract_dir = staging_dir / "extracted"
        final_dir = self.runtime_root / "omni"
        shutil.rmtree(staging_dir, ignore_errors=True)
        extract_dir.mkdir(parents=True, exist_ok=True)

        try:
            pkg_path = staging_dir / fname
            self._download_file(url, pkg_path, progress_start=0.05, progress_span=0.72, label=fname)
            self._emit(progress=0.80, message=f"正在从 {fname} 提取 llama-omni-server.exe 及 CUDA 依赖库...")

            if fname.lower().endswith(".zip"):
                with zipfile.ZipFile(pkg_path, "r") as zf:
                    zf.extractall(extract_dir)
            else:
                # 7z extracts NSIS / Inno / 7z-SFX installers directly without launching GUI
                proc = subprocess.run(
                    [seven_zip, "x", "-y", f"-o{extract_dir}", str(pkg_path)],
                    capture_output=True,
                    text=True,
                    timeout=240,
                    check=False,
                )
                # Some NSIS Electron/Comni installers nest an inner `app-64.7z` archive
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
                if proc.returncode not in (0, 1) and not any(extract_dir.rglob("*.exe")):
                    raise RuntimeError(f"7z 解包失败 (rc={proc.returncode}): {(proc.stderr or proc.stdout)[:200]}")

            # Locate llama-omni-server.exe (or Comni's omni-enabled llama-server.exe)
            omni_exe = next(
                (p for p in extract_dir.rglob(_exe_name("llama-omni-server")) if p.is_file()),
                None,
            )
            if omni_exe is None:
                # Comni bundles its omni-patched binary either as llama-omni-server.exe or llama-server.exe
                cand_server = next(
                    (p for p in extract_dir.rglob(_exe_name("llama-server")) if p.is_file()),
                    None,
                )
                if cand_server is not None:
                    omni_exe = cand_server
            if omni_exe is None:
                raise RuntimeError("已解包 Comni 安装包，但未在其中找到 llama-omni-server.exe / llama-server.exe")

            self._emit(progress=0.92, message="正在整理可执行文件与全部动态链接库...")
            out_dir = staging_dir / "ready"
            out_dir.mkdir(parents=True, exist_ok=True)
            src_bin_dir = omni_exe.parent
            # Copy the binary (normalized to llama-omni-server.exe) + all sibling DLLs
            dst_exe = out_dir / _exe_name("llama-omni-server")
            shutil.copy2(omni_exe, dst_exe)
            for sibling in src_bin_dir.glob("*.dll"):
                shutil.copy2(sibling, out_dir / sibling.name)
            # Also collect any CUDA/runtime DLLs placed in sibling dirs inside the extracted tree
            for dll in extract_dir.rglob("*.dll"):
                low = dll.name.lower()
                if any(k in low for k in ("ggml", "llama", "cudart", "cublas", "vulkan", "vcruntime", "msvcp", "omp")):
                    target_dll = out_dir / dll.name
                    if not target_dll.exists():
                        shutil.copy2(dll, target_dll)

            if not _verify_cuda_dlls_if_needed(dst_exe):
                raise RuntimeError("提取的 llama-omni-server 缺少必需的 CUDA 运行库 DLL")

            shutil.rmtree(final_dir, ignore_errors=True)
            out_dir.rename(final_dir)
            (final_dir / ".runtime_complete.json").write_text(
                json.dumps({"target": "llama_omni", "tag": tag, "source": fname}, ensure_ascii=False),
                encoding="utf-8",
            )
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    async def start_download(self, *, backend: str = "cuda", target: str = "llama_omni") -> dict[str, Any]:
        if self._task is not None and not self._task.done():
            return {"ok": True, "alreadyDownloading": True, "runtime": self.status()}

        norm_target = "llama_cpp" if target.strip().lower() in ("llama_cpp", "llama-server", "vlm") else "llama_omni"
        norm_backend = "vulkan" if backend.strip().lower() == "vulkan" else "cuda"
        self._cancel_ev.clear()
        self._emit(
            status="downloading",
            target=norm_target,
            backend=norm_backend,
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
