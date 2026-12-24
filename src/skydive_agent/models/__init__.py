"""Local Omni GGUF model catalog, resumable downloader, and C++ llama.cpp-omni runtime manager."""
from .llama_omni_runner import (
    LlamaOmniRuntimeManager,
    build_cpp_server_command,
    find_llama_omni_server,
    find_llama_server,
    locate_gguf_artifacts,
)
from .local_models import LOCAL_OMNI_CATALOG, LocalModelManager, LocalModelSpec, detect_local_gpus
from .omni_bridge import LocalOmniDuplexBridge

__all__ = [
    "LOCAL_OMNI_CATALOG",
    "LlamaOmniRuntimeManager",
    "LocalModelManager",
    "LocalModelSpec",
    "LocalOmniDuplexBridge",
    "build_cpp_server_command",
    "detect_local_gpus",
    "find_llama_omni_server",
    "find_llama_server",
    "locate_gguf_artifacts",
]
