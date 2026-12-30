"""External Tool Bridge: stdio MCP Client & Local Coding Agent (ACP/CLI) Orchestrator.

Allows SkyDuplex to delegate code editing, file operations, and structured tool calls directly
to local MCP servers or installed coding CLIs (Claude Code, Codex, OpenCode, OpenHands, DeepSeek
Harness) instead of fragile GUI clicking, with optional Git worktree isolation and clean process
cancellation.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..config import _default_user_data_dir


@dataclass
class McpServerConfig:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CodingAgentProfile:
    id: str
    name: str
    binary: str
    acp_args: tuple[str, ...]
    headless_args: tuple[str, ...]
    description: str


CODING_AGENT_PROFILES: tuple[CodingAgentProfile, ...] = (
    CodingAgentProfile(
        id="claude",
        name="Claude Code",
        binary="claude",
        acp_args=("--print",),
        headless_args=("-p",),
        description="Anthropic Claude Code CLI（代码修改、重构、终端排查）",
    ),
    CodingAgentProfile(
        id="codex",
        name="OpenAI Codex",
        binary="codex",
        acp_args=("exec",),
        headless_args=("exec",),
        description="OpenAI Codex CLI（自动化代码开发与测试）",
    ),
    CodingAgentProfile(
        id="opencode",
        name="OpenCode",
        binary="opencode",
        acp_args=("run",),
        headless_args=("run",),
        description="OpenCode 开源终端编程智能体",
    ),
    CodingAgentProfile(
        id="openhands",
        name="OpenHands",
        binary="openhands",
        acp_args=("--headless", "-t"),
        headless_args=("--headless", "-t"),
        description="OpenHands 软件工程智能体",
    ),
    CodingAgentProfile(
        id="dsh",
        name="DeepSeek Harness",
        binary="dsh",
        acp_args=("run",),
        headless_args=("run",),
        description="DeepSeek CLI Harness",
    ),
)

_PROFILE_BY_ID: dict[str, CodingAgentProfile] = {p.id: p for p in CODING_AGENT_PROFILES}


def _mcp_config_path() -> Path:
    return _default_user_data_dir() / "mcp_servers.json"


async def _stdio_mcp_request(
    server: McpServerConfig,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Perform a short-lived JSON-RPC 2.0 handshake + call against a stdio MCP server."""
    env = dict(os.environ)
    env.update({str(k): str(v) for k, v in (server.env or {}).items()})
    proc = await asyncio.create_subprocess_exec(
        server.command,
        *server.args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None

    async def _send(obj: dict[str, Any]) -> None:
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(line)
        await proc.stdin.drain()

    async def _read_response(target_id: int) -> dict[str, Any]:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                stderr_bytes = await proc.stderr.read() if proc.stderr else b""
                raise RuntimeError(
                    f"MCP server {server.name!r} closed stdout prematurely: "
                    f"{stderr_bytes.decode('utf-8', errors='replace')[:240]}"
                )
            text = raw.decode("utf-8", errors="replace").strip()
            if not text or not text.startswith("{"):
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == target_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"MCP error: {msg['error']}")
                return dict(msg.get("result") or {})

    try:
        await _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "skyduplex", "version": "0.0.1"},
                },
            }
        )
        await asyncio.wait_for(_read_response(1), timeout=timeout_s)
        await _send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        await _send({"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}})
        return await asyncio.wait_for(_read_response(2), timeout=timeout_s)
    finally:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class ExternalToolBridge:
    """Manages registered MCP servers and local coding CLI agents."""

    def __init__(self, *, config_path: Path | None = None) -> None:
        self._config_path = config_path or _mcp_config_path()
        self._mcp_servers: dict[str, McpServerConfig] = {}
        self._active_runs: dict[str, asyncio.subprocess.Process] = {}
        self._load_mcp_servers()

    def _load_mcp_servers(self) -> None:
        try:
            if self._config_path.is_file():
                raw = json.loads(self._config_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("command"), str):
                            cfg = McpServerConfig(
                                name=item["name"].strip(),
                                command=item["command"].strip(),
                                args=[str(a) for a in item.get("args", [])],
                                env={str(k): str(v) for k, v in (item.get("env") or {}).items()},
                                enabled=bool(item.get("enabled", True)),
                                description=str(item.get("description") or ""),
                            )
                            if cfg.name and cfg.command:
                                self._mcp_servers[cfg.name] = cfg
        except Exception:
            pass

    def _save_mcp_servers(self) -> None:
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            payload = [s.to_dict() for s in self._mcp_servers.values()]
            self._config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def list_mcp_servers(self) -> list[dict[str, Any]]:
        return [
            {
                **s.to_dict(),
                "commandFound": bool(shutil.which(s.command) or Path(s.command).is_file()),
            }
            for s in self._mcp_servers.values()
        ]

    def upsert_mcp_server(self, cfg: McpServerConfig) -> dict[str, Any]:
        name = cfg.name.strip()
        cmd = cfg.command.strip()
        if not name or not cmd:
            raise ValueError("MCP server name and command are required")
        clean = McpServerConfig(
            name=name,
            command=cmd,
            args=list(cfg.args),
            env=dict(cfg.env),
            enabled=bool(cfg.enabled),
            description=cfg.description.strip(),
        )
        self._mcp_servers[name] = clean
        self._save_mcp_servers()
        return {**clean.to_dict(), "commandFound": bool(shutil.which(clean.command) or Path(clean.command).is_file())}

    def delete_mcp_server(self, name: str) -> bool:
        removed = self._mcp_servers.pop(name.strip(), None)
        if removed is not None:
            self._save_mcp_servers()
            return True
        return False

    async def list_mcp_tools(self, server_name: str, *, timeout_s: float = 15.0) -> list[dict[str, Any]]:
        srv = self._mcp_servers.get(server_name.strip())
        if srv is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        if not srv.enabled:
            raise RuntimeError(f"MCP server {server_name!r} is disabled")
        res = await _stdio_mcp_request(srv, "tools/list", {}, timeout_s=timeout_s)
        tools = res.get("tools")
        return list(tools) if isinstance(tools, list) else []

    async def call_mcp_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        srv = self._mcp_servers.get(server_name.strip())
        if srv is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        if not srv.enabled:
            raise RuntimeError(f"MCP server {server_name!r} is disabled")
        return await _stdio_mcp_request(
            srv,
            "tools/call",
            {"name": tool_name, "arguments": dict(arguments or {})},
            timeout_s=timeout_s,
        )

    def scan_coding_agents(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for prof in CODING_AGENT_PROFILES:
            resolved = shutil.which(prof.binary)
            out.append(
                {
                    "id": prof.id,
                    "name": prof.name,
                    "binary": prof.binary,
                    "installed": bool(resolved),
                    "path": resolved or "",
                    "description": prof.description,
                }
            )
        return out

    async def run_coding_agent(
        self,
        agent_id: str,
        prompt: str,
        *,
        workspace: str | None = None,
        use_worktree: bool = False,
        timeout_s: float = 180.0,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        prof = _PROFILE_BY_ID.get((agent_id or "").strip().lower())
        if prof is None:
            raise ValueError(f"Unsupported coding agent profile: {agent_id}")
        exe = shutil.which(prof.binary)
        if not exe:
            raise FileNotFoundError(f"Coding agent CLI not found in PATH: {prof.binary}")

        cwd = Path(workspace).expanduser().resolve() if workspace else Path.cwd()
        if not cwd.is_dir():
            raise FileNotFoundError(f"Workspace directory does not exist: {cwd}")

        worktree_path: Path | None = None
        if use_worktree and (cwd / ".git").exists():
            wt_dir = cwd.parent / f".skyduplex-wt-{uuid.uuid4().hex[:8]}"
            wt_proc = subprocess.run(
                ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=20,
            )
            if wt_proc.returncode == 0 and wt_dir.is_dir():
                worktree_path = wt_dir
                cwd = wt_dir

        rid = run_id or f"code_{uuid.uuid4().hex[:10]}"
        cmd = [exe, *prof.headless_args, prompt]
        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_runs[rid] = proc
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=max(5.0, float(timeout_s)))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            stdout_txt = stdout_b.decode("utf-8", errors="replace").strip()
            stderr_txt = stderr_b.decode("utf-8", errors="replace").strip()
            return {
                "ok": proc.returncode == 0,
                "runId": rid,
                "agentId": prof.id,
                "exitCode": proc.returncode,
                "workspace": str(cwd),
                "worktree": str(worktree_path) if worktree_path else None,
                "elapsedMs": round(elapsed_ms, 1),
                "stdout": stdout_txt[-8000:],
                "stderr": stderr_txt[-2000:],
            }
        except TimeoutError:
            await self.cancel_coding_run(rid)
            return {
                "ok": False,
                "runId": rid,
                "agentId": prof.id,
                "exitCode": -1,
                "workspace": str(cwd),
                "worktree": str(worktree_path) if worktree_path else None,
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
                "stdout": "",
                "stderr": f"timeout after {timeout_s}s",
            }
        finally:
            self._active_runs.pop(rid, None)

    async def cancel_coding_run(self, run_id: str) -> bool:
        proc = self._active_runs.pop(run_id, None)
        if proc is None:
            return False
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return True

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "mcpServers": self.list_mcp_servers(),
            "codingAgents": self.scan_coding_agents(),
            "activeCodingRuns": list(self._active_runs.keys()),
        }
