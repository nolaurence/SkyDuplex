"""Local Omni GGUF model catalog, resumable downloader, and C++ llama.cpp-omni runtime manager."""
from .llama_omni_runner import (
    GITHUB_MIRROR_CHAIN,
    LlamaOmniRuntimeManager,
    build_cpp_server_command,
    build_github_mirror_candidates,
    download_with_mirror_fallback,
    find_llama_omni_server,
    find_llama_server,
    locate_gguf_artifacts,
    normalize_mirror_mode,
    validate_download_magic,
)
from .local_models import LOCAL_OMNI_CATALOG, LocalModelManager, LocalModelSpec, detect_local_gpus
from .omni_bridge import LocalOmniDuplexBridge

__all__ = [
    "GITHUB_MIRROR_CHAIN",
    "LOCAL_OMNI_CATALOG",
    "LlamaOmniRuntimeManager",
    "LocalModelManager",
    "LocalModelSpec",
    "LocalOmniDuplexBridge",
    "build_cpp_server_command",
    "build_github_mirror_candidates",
    "detect_local_gpus",
    "download_with_mirror_fallback",
    "find_llama_omni_server",
    "find_llama_server",
    "locate_gguf_artifacts",
    "normalize_mirror_mode",
    "validate_download_magic",
]
