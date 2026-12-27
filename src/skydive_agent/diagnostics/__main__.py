"""支持通过 `python -m skydive_agent.diagnostics` 直接运行离线诊断工具。"""
from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
