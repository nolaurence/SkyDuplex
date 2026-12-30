"""External Tool Bridge: Persistent MCP Client Pool (stdio + HTTP/SSE) & Local Coding Agent Orchestrator.

Allows SkyDuplex to delegate code editing, file operations, and structured tool calls directly
to local MCP servers or installed coding CLIs (Claude Code, Codex, OpenCode, OpenHands, DeepSeek
Harness) instead of fragile GUI clicking, with persistent stdio session pooling, Streamable HTTP/SSE
MCP transport, optional Git worktree isolation, and clean process cancellation.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..config import _default_user_data_dir

_MCP_DIRECTIVE_RE = re.compile(
    r"^\s*mcp_(?P<action>list|call)\b(?:\s+(?P<rest>.*))?$",
    re.IGNORECASE,
)


@dataclass
class McpServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    transport: str = "stdio"  # "stdio" | "http"
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    description: str = ""

    def resolved_transport(self) -> str:
        t = (self.transport or "").strip().lower()
        if t in ("http", "sse", "streamable_http"):
            return "http"
        if not self.command.strip() and self.url.strip():
            return "http"
        return "stdio"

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


def parse_mcp_directive(plan_text: str) -> dict[str, Any] | None:
    """Parse `mcp_list` or `mcp_call <server>.<tool> [json_args]` from a reflection plan."""
    if not plan_text or not plan_text.strip():
        return None
    first_line = plan_text.strip().splitlines()[0].strip().strip("`")
    m = _MCP_DIRECTIVE_RE.match(first_line)
    if not m:
        return None
    action = m.group("action").lower()
    rest = (m.group("rest") or "").strip()
    if action == "list":
        return {"action": "list", "server": rest.split()[0] if rest else None}

    if not rest:
        return None
    # Support `mcp_call server.tool {json}` or `mcp_call server/tool {json}` or `mcp_call server tool {json}`
    json_idx = rest.find("{")
    args_dict: dict[str, Any] = {}
    head = rest
    if json_idx >= 0:
        head = rest[:json_idx].strip()
        raw_json = rest[json_idx:].strip()
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                args_dict = parsed
        except json.JSONDecodeError:
            pass
    parts = head.split()
    if not parts:
        return None
    if len(parts) == 1:
        token = parts[0]
        if "." in token:
            srv, tool = token.split(".", 1)
        elif "/" in token:
            srv, tool = token.split("/", 1)
        else:
            return None
    else:
        srv, tool = parts[0], parts[1]
    srv, tool = srv.strip(), tool.strip()
    if not srv or not tool:
        return None
    return {"action": "call", "server": srv, "tool": tool, "arguments": args_dict}


class McpStdioSession:
    """Persistent, lock-serialized JSON-RPC 2.0 stdio session for one MCP server."""

    def __init__(self, server: McpServerConfig) -> None:
        self.server = server
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 1
        self._initialized = False

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def _ensure_started(self, timeout_s: float) -> None:
        if self.is_alive and self._initialized:
            return
        await self._close_unlocked()
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (self.server.env or {}).items()})
        proc = await asyncio.create_subprocess_exec(
            self.server.command,
            *self.server.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        self._proc = proc
        self._next_id = 1
        self._initialized = False
        init_id = self._next_id
        self._next_id += 1
        await self._send_unlocked(
            {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "skyduplex", "version": "0.0.2"},
                },
            }
        )
        await asyncio.wait_for(self._read_response_unlocked(init_id), timeout=timeout_s)
        await self._send_unlocked({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        self._initialized = True

    async def _send_unlocked(self, obj: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _read_response_unlocked(self, target_id: int) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            raw = await self._proc.stdout.readline()
            if not raw:
                stderr_bytes = await self._proc.stderr.read() if self._proc.stderr else b""
                raise RuntimeError(
                    f"MCP server {self.server.name!r} closed stdout prematurely: "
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

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        async with self._lock:
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    await self._ensure_started(timeout_s)
                    req_id = self._next_id
                    self._next_id += 1
                    await self._send_unlocked(
                        {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
                    )
                    return await asyncio.wait_for(self._read_response_unlocked(req_id), timeout=timeout_s)
                except Exception as exc:
                    last_exc = exc
                    await self._close_unlocked()
                    if attempt == 1:
                        break
            assert last_exc is not None
            raise last_exc

    async def _close_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is None:
            return
        try:
            if proc.returncode is None:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    async def aclose(self) -> None:
        async with self._lock:
            await self._close_unlocked()


async def _http_mcp_request(
    server: McpServerConfig,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Perform a Streamable HTTP / SSE JSON-RPC 2.0 call against a remote/local HTTP MCP server."""
    url = server.url.strip()
    if not url:
        raise ValueError(f"MCP HTTP server {server.name!r} has no url configured")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **{str(k): str(v) for k, v in (server.headers or {}).items()},
    }
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()
        body_text = resp.text.strip()
        msg: dict[str, Any] | None = None
        if "text/event-stream" in ctype or body_text.startswith("data:") or "\ndata:" in body_text:
            for line in body_text.splitlines():
                ln = line.strip()
                if not ln.startswith("data:"):
                    continue
                chunk = ln[5:].strip()
                if not chunk or chunk == "[DONE]":
                    continue
                try:
                    cand = json.loads(chunk)
                    if isinstance(cand, dict) and ("result" in cand or "error" in cand):
                        msg = cand
                except json.JSONDecodeError:
                    continue
        else:
            parsed = resp.json()
            if isinstance(parsed, dict):
                msg = parsed
        if msg is None:
            raise RuntimeError(f"MCP HTTP server {server.name!r} returned non-JSON-RPC body")
        if "error" in msg and msg["error"] is not None:
            raise RuntimeError(f"MCP error: {msg['error']}")
        return dict(msg.get("result") or {})


async def _stdio_mcp_request(
    server: McpServerConfig,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """One-shot helper preserved for compatibility; delegates to `McpStdioSession`."""
    sess = McpStdioSession(server)
    try:
        return await sess.request(method, params, timeout_s=timeout_s)
    finally:
        await sess.aclose()


class ExternalToolBridge:
    """Manages registered MCP servers (with persistent stdio pool & HTTP/SSE) and local coding CLI agents."""

    def __init__(self, *, config_path: Path | None = None) -> None:
        self._config_path = config_path or _mcp_config_path()
        self._mcp_servers: dict[str, McpServerConfig] = {}
        self._stdio_sessions: dict[str, McpStdioSession] = {}
        self._tool_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._active_runs: dict[str, asyncio.subprocess.Process] = {}
        self._load_mcp_servers()

    def _load_mcp_servers(self) -> None:
        try:
            if self._config_path.is_file():
                raw = json.loads(self._config_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw:
                        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                            continue
                        cmd = str(item.get("command") or "").strip()
                        url = str(item.get("url") or "").strip()
                        if not cmd and not url:
                            continue
                        cfg = McpServerConfig(
                            name=item["name"].strip(),
                            command=cmd,
                            args=[str(a) for a in item.get("args", [])],
                            env={str(k): str(v) for k, v in (item.get("env") or {}).items()},
                            url=url,
                            transport=str(item.get("transport") or ("http" if (url and not cmd) else "stdio")),
                            headers={str(k): str(v) for k, v in (item.get("headers") or {}).items()},
                            enabled=bool(item.get("enabled", True)),
                            description=str(item.get("description") or ""),
                        )
                        if cfg.name:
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

    def _server_ready_flag(self, s: McpServerConfig) -> bool:
        if s.resolved_transport() == "http":
            return bool(s.url.strip())
        return bool(shutil.which(s.command) or Path(s.command).is_file())

    def list_mcp_servers(self) -> list[dict[str, Any]]:
        return [
            {
                **s.to_dict(),
                "transport": s.resolved_transport(),
                "commandFound": self._server_ready_flag(s),
                "pooled": bool(
                    (sess := self._stdio_sessions.get(s.name)) is not None and sess.is_alive
                ),
            }
            for s in self._mcp_servers.values()
        ]

    def _drop_session_sync(self, name: str) -> None:
        sess = self._stdio_sessions.pop(name, None)
        self._tool_cache.pop(name, None)
        if sess is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(sess.aclose())
            except RuntimeError:
                pass

    def upsert_mcp_server(self, cfg: McpServerConfig) -> dict[str, Any]:
        name = cfg.name.strip()
        cmd = (cfg.command or "").strip()
        url = (cfg.url or "").strip()
        if not name or (not cmd and not url):
            raise ValueError("MCP server name and command (or url) are required")
        transport = cfg.resolved_transport()
        clean = McpServerConfig(
            name=name,
            command=cmd,
            args=list(cfg.args),
            env=dict(cfg.env),
            url=url,
            transport=transport,
            headers=dict(cfg.headers),
            enabled=bool(cfg.enabled),
            description=cfg.description.strip(),
        )
        self._drop_session_sync(name)
        self._mcp_servers[name] = clean
        self._save_mcp_servers()
        return {
            **clean.to_dict(),
            "commandFound": self._server_ready_flag(clean),
            "pooled": False,
        }

    def delete_mcp_server(self, name: str) -> bool:
        key = name.strip()
        removed = self._mcp_servers.pop(key, None)
        self._drop_session_sync(key)
        if removed is not None:
            self._save_mcp_servers()
            return True
        return False

    async def _mcp_request(
        self,
        srv: McpServerConfig,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        if srv.resolved_transport() == "http":
            return await _http_mcp_request(srv, method, params, timeout_s=timeout_s)
        sess = self._stdio_sessions.get(srv.name)
        if sess is None:
            sess = McpStdioSession(srv)
            self._stdio_sessions[srv.name] = sess
        return await sess.request(method, params, timeout_s=timeout_s)

    async def list_mcp_tools(self, server_name: str, *, timeout_s: float = 15.0, use_cache: bool = False) -> list[dict[str, Any]]:
        key = server_name.strip()
        srv = self._mcp_servers.get(key)
        if srv is None:
            raise KeyError(f"Unknown MCP server: {server_name}")
        if not srv.enabled:
            raise RuntimeError(f"MCP server {server_name!r} is disabled")
        if use_cache and key in self._tool_cache:
            ts, cached = self._tool_cache[key]
            if (time.monotonic() - ts) < 60.0:
                return list(cached)
        res = await self._mcp_request(srv, "tools/list", {}, timeout_s=timeout_s)
        tools = list(res.get("tools") or []) if isinstance(res.get("tools"), list) else []
        self._tool_cache[key] = (time.monotonic(), tools)
        return list(tools)

    async def list_all_mcp_tools(self, *, timeout_s: float = 8.0) -> list[dict[str, Any]]:
        """Enumerate tools across all enabled MCP servers (silently skipping unreachable ones)."""
        out: list[dict[str, Any]] = []
        for name, srv in list(self._mcp_servers.items()):
            if not srv.enabled:
                continue
            try:
                tools = await self.list_mcp_tools(name, timeout_s=timeout_s, use_cache=True)
                for t in tools:
                    if isinstance(t, dict) and t.get("name"):
                        out.append({"server": name, **t})
            except Exception:
                continue
        return out

    def format_mcp_tools_summary(self) -> str:
        """Compact synchronous summary of enabled MCP servers & cached tools for System 2 prompts."""
        enabled = [s for s in self._mcp_servers.values() if s.enabled]
        if not enabled:
            return ""
        lines: list[str] = []
        for s in enabled:
            cached = self._tool_cache.get(s.name)
            tool_names = [str(t.get("name")) for t in (cached[1] if cached else []) if isinstance(t, dict) and t.get("name")]
            desc = f" ({s.description})" if s.description else ""
            if tool_names:
                lines.append(f"- {s.name}{desc}: {', '.join(tool_names[:12])}")
            else:
                lines.append(f"- {s.name}{desc} (run `mcp_list` to discover tools)")
        return (
            "Registered MCP Servers (callable in next_action_plan via `mcp_list` or `mcp_call <server>.<tool> {\"arg\": ...}`):\n"
            + "\n".join(lines)
        )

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
        return await self._mcp_request(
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

    async def aclose(self) -> None:
        """Close all pooled stdio MCP sessions and terminate any active coding runs."""
        for sess in list(self._stdio_sessions.values()):
            await sess.aclose()
        self._stdio_sessions.clear()
        for rid in list(self._active_runs.keys()):
            await self.cancel_coding_run(rid)

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "mcpServers": self.list_mcp_servers(),
            "codingAgents": self.scan_coding_agents(),
            "activeCodingRuns": list(self._active_runs.keys()),
        }
