"""Official Antigravity ACP (`agy acp --stdio`) JSON-RPC 2.0 client & DualModeLLM provider.

Security & compliance design:
  1. Uses ONLY the official Agent Client Protocol (`agy acp --stdio`) — zero SDK scraping
     and zero harvesting of external Antigravity App / IDE / CLI credentials.
  2. Always isolates credentials & state under a dedicated relative `--app-data-dir`
     (`miniskydive-acp` -> `~/.gemini/miniskydive-acp`) so the user explicitly logs in
     via standard ACP `authenticate` (`oauth-personal`) and can cleanly `logout` anytime.
  3. Sends screenshots natively via ACP `promptCapabilities.image` inline base64 blocks
     and supports immediate cancellation via ACP `session/cancel` on abort/steer.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

from ..config import LLMConfig
from .client import DualModeLLM, LLMCallResult, UnifiedDualModeLLM

_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_DATA_URL_RE = re.compile(r"^data:([^;]+);base64,(.+)$", re.DOTALL)

DEFAULT_ACP_APP_DATA_DIR = "miniskydive-acp"

DEFAULT_ANTIGRAVITY_MODELS: tuple[dict[str, str], ...] = (
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon"},
    {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon"},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen"},
    {"id": "orchestrator-neon", "label": "Orchestrator"},
)


def find_agy_cli() -> str | None:
    """Locate the official `agy` CLI executable if installed on this machine."""
    if env_bin := os.environ.get("SKYDIVE_AGY_BIN"):
        p = Path(env_bin).expanduser()
        if p.is_file():
            return str(p)
    if found := shutil.which("agy"):
        return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
        candidates.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    else:
        candidates.extend(
            [
                Path.home() / ".local" / "bin" / "agy",
                Path("/usr/local/bin/agy"),
                Path("/opt/homebrew/bin/agy"),
            ]
        )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _sanitize_relative_app_data_dir(raw: str | None) -> str:
    """`agy acp --app-data-dir` requires a relative directory name under `~/.gemini/`."""
    val = (raw or DEFAULT_ACP_APP_DATA_DIR).strip().replace("\\", "/").strip("/")
    val = re.sub(r"[^A-Za-z0-9._-]+", "-", val)
    if not val or val in (".", "..", "antigravity-cli"):
        return DEFAULT_ACP_APP_DATA_DIR
    return val


def _extract_messages_parts(
    messages: list[dict[str, Any]],
    *,
    max_images: int = 3,
) -> tuple[str, str, list[tuple[bytes, str]]]:
    """Convert OpenAI-style multimodal messages into `(system_prompt, conversation_text, images)`."""
    system_chunks: list[str] = []
    dialogue_lines: list[str] = []
    all_images: list[tuple[bytes, str]] = []

    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        text_parts: list[str] = []
        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text" and isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                elif ptype == "image_url":
                    iu = part.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else None
                    if isinstance(url, str):
                        m = _DATA_URL_RE.match(url)
                        if m:
                            mime = m.group(1).strip() or "image/jpeg"
                            try:
                                all_images.append((base64.b64decode(m.group(2)), mime))
                            except Exception:
                                pass
                            text_parts.append(f"[Attached screenshot #{len(all_images)}]")
        joined = "\n".join(p for p in text_parts if p).strip()
        if not joined:
            continue
        if role == "system":
            system_chunks.append(joined)
        else:
            dialogue_lines.append(f"[{role.upper()}]\n{joined}")

    recent_dialogue = dialogue_lines[-16:]
    kept_images = all_images[-max_images:] if max_images > 0 else []
    return "\n\n".join(system_chunks), "\n\n".join(recent_dialogue), kept_images


def _build_acp_prompt_blocks(
    system_prompt: str,
    prompt_text: str,
    images: list[tuple[bytes, str]],
) -> list[dict[str, Any]]:
    """Build standard ACP `session/prompt` content blocks (inline base64 images + text)."""
    blocks: list[dict[str, Any]] = []
    for data, mime in images:
        blocks.append(
            {
                "type": "image",
                "mimeType": mime or "image/jpeg",
                "data": base64.b64encode(data).decode("ascii"),
            }
        )
    combined = f"{system_prompt}\n\n{prompt_text}".strip() if system_prompt else prompt_text
    blocks.append({"type": "text", "text": combined})
    return blocks


def _extract_acp_update_delta(params: dict[str, Any]) -> tuple[str, str]:
    """Extract `(text_delta, thought_delta)` from an ACP `session/update` notification."""
    update = params.get("update")
    if not isinstance(update, dict):
        return "", ""
    kind = str(update.get("sessionUpdate") or update.get("type") or "").lower()
    content = update.get("content")

    def _content_text(obj: Any) -> str:
        if isinstance(obj, str):
            return obj
        if isinstance(obj, dict) and isinstance(obj.get("text"), str):
            return obj["text"]
        if isinstance(obj, list):
            return "".join(
                str(p.get("text", ""))
                for p in obj
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
        return ""

    if kind in ("agent_message_chunk", "message_chunk", "agent_message"):
        return _content_text(content), ""
    if kind in ("agent_thought_chunk", "thought_chunk", "thinking"):
        return "", _content_text(content)
    return "", ""


def _parse_acp_models(session_result: dict[str, Any]) -> list[dict[str, str]]:
    """Parse available models from ACP `session/new` response (`models.availableModels`)."""
    models_obj = session_result.get("models")
    raw_list: list[Any] = []
    if isinstance(models_obj, dict) and isinstance(models_obj.get("availableModels"), list):
        raw_list = models_obj["availableModels"]
    elif isinstance(models_obj, list):
        raw_list = models_obj

    parsed: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("modelId") or item.get("id") or "").strip()
        name = str(item.get("name") or item.get("displayName") or mid).strip()
        if mid and mid not in seen:
            seen.add(mid)
            parsed.append({"id": mid, "label": name or mid})
    return parsed or [dict(m) for m in DEFAULT_ANTIGRAVITY_MODELS]


class AcpRpcError(RuntimeError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"ACP error {code}: {message}")
        self.code = code
        self.rpc_message = message
        self.data = data


class AgyAcpManager:
    """Manages an isolated `agy acp --stdio --app-data-dir miniskydive-acp` JSON-RPC 2.0 server."""

    def __init__(
        self,
        *,
        cli_path: str | None = None,
        app_data_dir: str | None = None,
    ) -> None:
        self._explicit_cli = cli_path
        self.app_data_dir = _sanitize_relative_app_data_dir(
            app_data_dir or os.environ.get("SKYDIVE_ACP_APP_DATA_DIR")
        )
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[Any] | None = None
        self._stderr_task: asyncio.Task[Any] | None = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._req_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._session_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}

        self._initialized = False
        self._agent_name = ""
        self._agent_version = ""
        self._auth_methods: list[dict[str, Any]] = []
        self._logged_in = False
        self._models: list[dict[str, str]] = [dict(m) for m in DEFAULT_ANTIGRAVITY_MODELS]
        self._current_model_id = ""
        self._login_task: asyncio.Task[Any] | None = None
        self._login_url: str | None = None
        self._last_error: str | None = None
        self._last_checked_at = 0.0

    @property
    def cli_path(self) -> str | None:
        return self._explicit_cli or find_agy_cli()

    def _is_proc_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def ensure_started(self) -> None:
        async with self._start_lock:
            if self._is_proc_alive() and self._initialized:
                return
            await self._stop_process()
            exe = self.cli_path
            if not exe:
                raise RuntimeError("未检测到 agy CLI，请先安装 Google Antigravity CLI。")

            proc = await asyncio.create_subprocess_exec(
                exe,
                "acp",
                "--stdio",
                "--app-data-dir",
                self.app_data_dir,
                "--disable-telemetry",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._proc = proc
            self._reader_task = asyncio.create_task(self._stdout_loop(proc))
            self._stderr_task = asyncio.create_task(self._stderr_loop(proc))

            init_res = await self.rpc_call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "SkyDuplex", "version": "0.0.1"},
                    "clientCapabilities": {},
                },
                timeout_s=12.0,
            )
            agent_info = init_res.get("agentInfo") if isinstance(init_res, dict) else {}
            if isinstance(agent_info, dict):
                self._agent_name = str(agent_info.get("name") or "Antigravity ACP Server")
                self._agent_version = str(agent_info.get("version") or "")
            raw_methods = init_res.get("authMethods") if isinstance(init_res, dict) else None
            if isinstance(raw_methods, list):
                self._auth_methods = [m for m in raw_methods if isinstance(m, dict)]
            self._initialized = True

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise RuntimeError("agy acp 进程未运行")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            proc.stdin.write(line)
            await proc.stdin.drain()

    async def rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 60.0,
    ) -> Any:
        self._req_id += 1
        rid = self._req_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[rid] = fut
        try:
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": method,
                    "params": params or {},
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            self._pending.pop(rid, None)

    async def rpc_notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._send_raw(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params or {},
            }
        )

    async def _stdout_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                line_b = await proc.stdout.readline()
                if not line_b:
                    break
                text = line_b.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if self._login_url is None:
                    if m := _URL_RE.search(text):
                        self._login_url = m.group(0)
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                # Response to our client->server request
                if "id" in msg and "method" not in msg:
                    rid = msg.get("id")
                    fut = self._pending.get(int(rid)) if isinstance(rid, int) else None
                    if fut is not None and not fut.done():
                        if isinstance(msg.get("error"), dict):
                            err = msg["error"]
                            fut.set_exception(
                                AcpRpcError(
                                    int(err.get("code", -32000)),
                                    str(err.get("message") or "ACP error"),
                                    err.get("data"),
                                )
                            )
                        else:
                            fut.set_result(msg.get("result"))
                    continue

                # Server->client request (e.g. session/request_permission)
                if "id" in msg and "method" in msg:
                    await self._handle_server_request(msg)
                    continue

                # Server->client notification (e.g. session/update)
                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if method == "session/update":
                    sid = str(params.get("sessionId") or "")
                    if sid and sid in self._session_queues:
                        self._session_queues[sid].put_nowait(params)
                    elif not sid:
                        for q in self._session_queues.values():
                            q.put_nowait(params)
        except asyncio.CancelledError:
            raise
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("agy acp 进程已断开连接"))
            self._pending.clear()
            self._initialized = False

    async def _stderr_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        try:
            while True:
                line_b = await proc.stderr.readline()
                if not line_b:
                    break
                line = line_b.decode("utf-8", errors="replace").strip()
                if line and self._login_url is None:
                    if m := _URL_RE.search(line):
                        url = m.group(0)
                        if "accounts.google.com" in url or "oauth" in url.lower() or "antigravity" in url.lower():
                            self._login_url = url
        except asyncio.CancelledError:
            raise

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        """Respond cleanly to incoming ACP server requests (reject side-effect tool prompts)."""
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        if method == "session/request_permission":
            # MiniSkydive's Python Sidecar owns OS execution; ACP only reasons/outputs action lines.
            await self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": {"outcome": "cancelled"}},
                }
            )
            return
        await self._send_raw(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Method not supported by MiniSkydive client: {method}"},
            }
        )

    async def check_status(self, *, refresh: bool = False) -> dict[str, Any]:
        exe = self.cli_path
        login_in_progress = self._login_task is not None and not self._login_task.done()

        if exe and not login_in_progress and (refresh or (time.monotonic() - self._last_checked_at) > 20.0):
            try:
                await self.ensure_started()
                try:
                    cwd = str(Path.cwd())
                except OSError:
                    cwd = str(Path.home())
                try:
                    res = await self.rpc_call("session/new", {"cwd": cwd, "mcpServers": []}, timeout_s=10.0)
                    self._logged_in = True
                    self._last_error = None
                    if isinstance(res, dict):
                        self._models = _parse_acp_models(res)
                        models_obj = res.get("models")
                        if isinstance(models_obj, dict) and models_obj.get("currentModelId"):
                            self._current_model_id = str(models_obj["currentModelId"])
                        sid = res.get("sessionId")
                        if isinstance(sid, str) and sid:
                            try:
                                await self.rpc_call("session/close", {"sessionId": sid}, timeout_s=3.0)
                            except Exception:
                                pass
                except AcpRpcError as exc:
                    if exc.code == -32000 or "auth" in exc.rpc_message.lower():
                        self._logged_in = False
                        self._last_error = None
                    else:
                        self._last_error = exc.rpc_message
                self._last_checked_at = time.monotonic()
            except Exception as exc:
                self._last_error = str(exc)[:240]

        return {
            "protocol": "agy-acp",
            "cliInstalled": bool(exe),
            "cliPath": exe or "",
            "agentName": self._agent_name or "Antigravity ACP Server",
            "agentVersion": self._agent_version,
            "appDataDir": self.app_data_dir,
            "isolatedLogin": True,
            "loggedIn": self._logged_in,
            "statusMessage": (
                f"已通过 ACP 独立登录（隔离目录：{self.app_data_dir}）"
                if self._logged_in
                else f"未登录（独立隔离目录：{self.app_data_dir}，不读取外部登录态）"
            ),
            "authMethods": self._auth_methods,
            "models": list(self._models),
            "currentModelId": self._current_model_id,
            "activeAuthMode": "agy_acp_oauth" if self._logged_in else "unauthenticated",
            "loginInProgress": self._login_task is not None and not self._login_task.done(),
            "loginUrl": self._login_url,
            "lastError": self._last_error,
        }

    async def start_login(self, *, method_id: str = "oauth-personal") -> dict[str, Any]:
        """Trigger official ACP `authenticate` login inside MiniSkydive's isolated profile."""
        if not self.cli_path:
            self._last_error = "未检测到 agy CLI，请先安装 Google Antigravity CLI。"
            return {"ok": False, "error": self._last_error, "status": await self.check_status(refresh=False)}

        if self._login_task is not None and not self._login_task.done():
            return {
                "ok": True,
                "loginInProgress": True,
                "loginUrl": self._login_url,
                "status": await self.check_status(refresh=False),
            }

        await self.ensure_started()
        self._login_url = None
        self._last_error = None

        async def _run_auth() -> None:
            try:
                await self.rpc_call("authenticate", {"methodId": method_id}, timeout_s=180.0)
                self._logged_in = True
                self._login_url = None
                self._last_error = None
                self._last_checked_at = 0.0
                await self.check_status(refresh=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logged_in = False
                self._last_error = f"ACP 登录未完成：{str(exc)[:220]}"

        self._login_task = asyncio.create_task(_run_auth())
        # Wait briefly so any immediate error or OAuth URL can be returned to the UI
        await asyncio.sleep(0.8)
        return {
            "ok": True,
            "loginInProgress": not self._login_task.done(),
            "loginUrl": self._login_url,
            "status": await self.check_status(refresh=False),
        }

    async def logout(self) -> dict[str, Any]:
        if self._login_task is not None and not self._login_task.done():
            self._login_task.cancel()
            await asyncio.gather(self._login_task, return_exceptions=True)
        self._login_task = None
        self._login_url = None

        msg = "已退出 ACP 登录"
        ok = True
        if self.cli_path:
            try:
                await self.ensure_started()
                await self.rpc_call("logout", {}, timeout_s=10.0)
            except Exception as exc:
                ok = False
                msg = f"ACP logout 返回提示：{exc}"
        self._logged_in = False
        self._last_error = None if ok else msg
        self._last_checked_at = 0.0
        return {
            "ok": ok,
            "message": msg,
            "status": await self.check_status(refresh=True),
        }

    async def stream_prompt(
        self,
        prompt_blocks: list[dict[str, Any]],
        *,
        model_id: str | None = None,
        cwd: str | None = None,
        timeout_s: float = 90.0,
    ) -> AsyncIterator[tuple[str, str]]:
        """Run one ACP `session/prompt` turn and yield `(kind, text)` chunks (`text` | `thought`)."""
        await self.ensure_started()
        work_dir = cwd or str(Path.cwd())
        try:
            sess = await self.rpc_call("session/new", {"cwd": work_dir, "mcpServers": []}, timeout_s=15.0)
        except AcpRpcError as exc:
            if exc.code == -32000 or "auth" in exc.rpc_message.lower():
                self._logged_in = False
                raise RuntimeError(
                    "Antigravity ACP 尚未登录。请在设置中心点击「通过 ACP 登录 Google 账号」完成独立登录。"
                ) from exc
            raise

        sid = str((sess or {}).get("sessionId") or "")
        if not sid:
            raise RuntimeError("ACP session/new 未返回有效的 sessionId")

        if model_id:
            try:
                await self.rpc_call("session/set_model", {"sessionId": sid, "modelId": model_id}, timeout_s=8.0)
            except Exception:
                # Best-effort: continue with session default model if server uses config options
                pass

        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._session_queues[sid] = q
        prompt_task = asyncio.create_task(
            self.rpc_call("session/prompt", {"sessionId": sid, "prompt": prompt_blocks}, timeout_s=timeout_s)
        )
        try:
            while True:
                if prompt_task.done() and q.empty():
                    break
                get_task = asyncio.create_task(q.get())
                done, _ = await asyncio.wait(
                    {prompt_task, get_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if get_task in done:
                    upd = get_task.result()
                    txt, th = _extract_acp_update_delta(upd)
                    if txt:
                        yield ("text", txt)
                    if th:
                        yield ("thought", th)
                else:
                    get_task.cancel()
                    await asyncio.gather(get_task, return_exceptions=True)
                    while not q.empty():
                        upd = q.get_nowait()
                        txt, th = _extract_acp_update_delta(upd)
                        if txt:
                            yield ("text", txt)
                        if th:
                            yield ("thought", th)
                    break
            await prompt_task
        except asyncio.CancelledError:
            try:
                await self.rpc_notify("session/cancel", {"sessionId": sid})
            except Exception:
                pass
            prompt_task.cancel()
            await asyncio.gather(prompt_task, return_exceptions=True)
            raise
        finally:
            self._session_queues.pop(sid, None)
            try:
                await self.rpc_call("session/close", {"sessionId": sid}, timeout_s=3.0)
            except Exception:
                pass

    async def _stop_process(self) -> None:
        self._initialized = False
        for t in (self._reader_task, self._stderr_task):
            if t is not None and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
        self._reader_task = None
        self._stderr_task = None
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                proc.kill()
                await proc.wait()

    async def aclose(self) -> None:
        if self._login_task is not None and not self._login_task.done():
            self._login_task.cancel()
            await asyncio.gather(self._login_task, return_exceptions=True)
        self._login_task = None
        await self._stop_process()


# Backward-compatible export alias
AntigravityAuthManager = AgyAcpManager


class AgyAcpDualModeLLM:
    """DualModeLLM implementation speaking pure Antigravity ACP (`agy acp --stdio`)."""

    def __init__(
        self,
        cfg: LLMConfig,
        *,
        acp_manager: AgyAcpManager | None = None,
        session_id: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.auth = acp_manager or AgyAcpManager()
        self.session_id = session_id or f"acp_{uuid.uuid4().hex[:12]}"
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = None

    def for_session(self, session_id: str) -> "AgyAcpDualModeLLM":
        return AgyAcpDualModeLLM(self.cfg, acp_manager=self.auth, session_id=session_id)

    def _effective_model(self) -> str:
        return (self.cfg.antigravity_model or self.cfg.model or "gemini-4-neon").strip()

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.last_usage = {}
        self.last_ttft_ms = None
        t0 = time.perf_counter()
        system_prompt, prompt_text, images = _extract_messages_parts(messages, max_images=3)
        blocks = _build_acp_prompt_blocks(system_prompt, prompt_text, images)
        async for kind, chunk in self.auth.stream_prompt(blocks, model_id=self._effective_model()):
            if kind == "text" and chunk:
                if self.last_ttft_ms is None:
                    self.last_ttft_ms = (time.perf_counter() - t0) * 1000.0
                yield chunk

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        t0 = time.perf_counter()
        self.last_usage = {}
        self.last_ttft_ms = None
        system_prompt, prompt_text, images = _extract_messages_parts(messages, max_images=3)
        blocks = _build_acp_prompt_blocks(system_prompt, prompt_text, images)
        text_chunks: list[str] = []
        thought_chunks: list[str] = []
        async for kind, chunk in self.auth.stream_prompt(blocks, model_id=self._effective_model()):
            if kind == "text":
                if self.last_ttft_ms is None:
                    self.last_ttft_ms = (time.perf_counter() - t0) * 1000.0
                text_chunks.append(chunk)
            elif kind == "thought":
                thought_chunks.append(chunk)
        return LLMCallResult(
            content="".join(text_chunks).strip(),
            reasoning_content="".join(thought_chunks).strip(),
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            ttft_ms=self.last_ttft_ms,
            usage=dict(self.last_usage),
        )

    async def aclose(self) -> None:
        return None


# Backward-compatible export alias
AntigravityDualModeLLM = AgyAcpDualModeLLM


class SwitchableDualModeLLM:
    """Dynamic proxy switching seamlessly between `UnifiedDualModeLLM` and `AgyAcpDualModeLLM`."""

    def __init__(
        self,
        cfg: LLMConfig,
        *,
        openai_client: UnifiedDualModeLLM | None = None,
        acp_client: AgyAcpDualModeLLM | None = None,
        auth_manager: AgyAcpManager | None = None,
        session_id: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.session_id = session_id or f"sw_{uuid.uuid4().hex[:12]}"
        self.auth = auth_manager or AgyAcpManager()
        self.openai_llm = openai_client or UnifiedDualModeLLM(cfg, session_id=self.session_id)
        self.acp_llm = acp_client or AgyAcpDualModeLLM(
            cfg, acp_manager=self.auth, session_id=self.session_id
        )

    def _active(self) -> DualModeLLM:
        prov = (self.cfg.provider or "openai_compat").strip().lower()
        if prov in ("agy_acp", "antigravity", "antigravity_acp", "antigravity_cli", "antigravity_sdk"):
            return self.acp_llm
        return self.openai_llm

    @property
    def last_usage(self) -> dict[str, Any]:
        return self._active().last_usage

    @property
    def last_ttft_ms(self) -> float | None:
        return self._active().last_ttft_ms

    @property
    def _dedup_checked(self) -> bool:
        return self.openai_llm._dedup_checked

    @_dedup_checked.setter
    def _dedup_checked(self, val: bool) -> None:
        self.openai_llm._dedup_checked = val

    @property
    def _dedup_enabled(self) -> bool:
        return self.openai_llm._dedup_enabled

    @_dedup_enabled.setter
    def _dedup_enabled(self, val: bool) -> None:
        self.openai_llm._dedup_enabled = val

    @property
    def _uploaded_img_keys(self) -> set[str]:
        return self.openai_llm._uploaded_img_keys

    def for_session(self, session_id: str) -> "SwitchableDualModeLLM":
        return SwitchableDualModeLLM(
            self.cfg,
            openai_client=self.openai_llm.for_session(session_id),
            acp_client=self.acp_llm.for_session(session_id),
            auth_manager=self.auth,
            session_id=session_id,
        )

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        async for chunk in self._active().stream_fast_action(messages):
            yield chunk

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return await self._active().reflect_low_thinking(messages)

    async def prefill_cache(self, messages: list[dict[str, Any]]) -> float:
        active = self._active()
        if hasattr(active, "prefill_cache"):
            return await active.prefill_cache(messages)  # type: ignore[attr-defined]
        return 0.0

    async def prewarm_planner(self, system_prompt: str) -> float:
        active = self._active()
        if hasattr(active, "prewarm_planner"):
            return await active.prewarm_planner(system_prompt)  # type: ignore[attr-defined]
        return 0.0

    async def detect_max_model_len(self) -> int | None:
        active = self._active()
        if hasattr(active, "detect_max_model_len"):
            return await active.detect_max_model_len()  # type: ignore[attr-defined]
        return None

    async def release_remote_session(self) -> None:
        await self.openai_llm.release_remote_session()

    async def aclose(self) -> None:
        await self.openai_llm.aclose()
        await self.acp_llm.aclose()
