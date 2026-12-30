"""Unified OpenAI-compatible Vision LLM client supporting fast chat & low-thinking modes.

Supports two execution modes against the SAME deployed model & shared KV-cache prefix:
1. `stream_fast_action(messages)`:
   - Disables CoT/thinking (`enable_thinking=False`) for sub-second token streaming.
   - Streams content deltas immediately so actions execute line-by-line without waiting for full generation.
2. `reflect_low_thinking(messages)`:
   - Enables thinking at `low` effort (`enable_thinking=True`, `reasoning_effort="low"`).
   - Requests JSON output (`response_format={"type": "json_object"}`) to decide whether to continue and plan the next step.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol
from urllib.parse import urlparse

import httpx

from ..config import LLMConfig, sanitize_api_token, sanitize_ascii_field


def _is_temperature_rejection(status_code: int, body: str) -> bool:
    if status_code != 400 or "temperature" not in body.lower():
        return False
    low = body.lower()
    return any(
        k in low
        for k in ("invalid temperature", "only 1 is allowed", "unsupported", "not supported", "does not support")
    )


def _valid_temperature(value: float | None) -> bool:
    return value is not None and value >= 0


def _with_rescue_instruction(messages: list[dict[str, Any]], instruction: str) -> list[dict[str, Any]]:
    """Append a rescue instruction without creating two consecutive `user` messages.

    Strict chat templates (e.g. Qwen) reject user/user alternation violations with HTTP 400.
    """
    msgs = list(messages)
    if msgs and msgs[-1].get("role") == "user":
        last = dict(msgs[-1])
        content = last.get("content")
        if isinstance(content, list):
            last["content"] = [*content, {"type": "text", "text": instruction}]
        elif isinstance(content, str) and content:
            last["content"] = f"{content}\n\n{instruction}"
        else:
            last["content"] = instruction
        msgs[-1] = last
        return msgs
    msgs.append({"role": "user", "content": instruction})
    return msgs


def _ensure_loopback_no_proxy() -> None:
    """Prevent macOS system proxies (e.g. ClashX/Surge) from intercepting local 127.0.0.1/localhost LLM tunnels."""
    for key in ("NO_PROXY", "no_proxy"):
        cur = os.environ.get(key, "")
        items = [x.strip() for x in cur.split(",") if x.strip()]
        changed = False
        for host in ("127.0.0.1", "localhost", "::1"):
            if host not in items:
                items.append(host)
                changed = True
        if changed:
            os.environ[key] = ",".join(items)


@dataclass
class LLMCallResult:
    content: str
    reasoning_content: str = ""
    elapsed_ms: float = 0.0
    ttft_ms: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)


def extract_reasoning_tokens(usage: dict[str, Any] | None) -> int | None:
    """Extract reasoning/thinking token count from OpenAI/DeepSeek/vLLM usage dicts."""
    if not isinstance(usage, dict) or not usage:
        return None
    for container_key in ("completion_tokens_details", "output_tokens_details"):
        details = usage.get(container_key)
        if isinstance(details, dict):
            val = details.get("reasoning_tokens")
            if isinstance(val, (int, float)):
                return int(val)
    for top_key in ("reasoning_tokens", "thinking_tokens"):
        val = usage.get(top_key)
        if isinstance(val, (int, float)):
            return int(val)
    return None


class DualModeLLM(Protocol):
    last_usage: dict[str, Any]
    last_ttft_ms: float | None

    def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]: ...
    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult: ...
    async def aclose(self) -> None: ...


class UnifiedDualModeLLM:
    def __init__(
        self,
        cfg: LLMConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        session_id: str | None = None,
    ):
        self.cfg = cfg
        self.session_id: str = session_id or f"s_{uuid.uuid4().hex[:16]}"
        _ensure_loopback_no_proxy()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.timeout_s, connect=10.0),
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=32, keepalive_expiry=120.0),
        )
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = None
        self.last_decode_ms: float | None = None
        self._dedup_checked: bool = False
        self._dedup_enabled: bool = False
        self._dedup_probe_task: Any | None = None
        self._uploaded_img_keys: set[str] = set()
        self._fallback_active: bool = False
        self._omit_temperature: bool = False

    def for_session(self, session_id: str) -> "UnifiedDualModeLLM":
        """Create a lightweight session-isolated client sharing the underlying HTTP pool."""
        child = UnifiedDualModeLLM(self.cfg, http_client=self._client, session_id=session_id)
        child._dedup_checked = self._dedup_checked
        child._dedup_enabled = self._dedup_enabled
        child._fallback_active = self._fallback_active
        child._omit_temperature = self._omit_temperature
        return child

    def _can_fallback(self) -> bool:
        fb_url = (self.cfg.fallback_base_url or "").strip().rstrip("/")
        return bool(fb_url) and not self._fallback_active and fb_url != self.cfg.base_url.rstrip("/")

    def _activate_fallback(self, reason: str) -> bool:
        if not self._can_fallback():
            return False
        fb_url = self.cfg.fallback_base_url.strip().rstrip("/")
        if not fb_url.endswith("/v1"):
            fb_url = f"{fb_url}/v1"
        self.cfg.base_url = fb_url
        if self.cfg.fallback_model:
            self.cfg.model = self.cfg.fallback_model.strip()
        if self.cfg.fallback_api_key_value:
            self.cfg.api_key_value = self.cfg.fallback_api_key_value.strip()
            self.cfg.api_key_cleared = False
        self._fallback_active = True
        self._dedup_checked = True
        self._dedup_enabled = False
        self._uploaded_img_keys.clear()
        print(
            f"[LLM FALLBACK] Primary unreachable ({reason}) -> switched to {self.cfg.base_url} ({self.cfg.model})",
            flush=True,
        )
        return True

    def _base_root(self) -> str:
        b = self.cfg.base_url.rstrip("/")
        return b[:-3] if b.endswith("/v1") else b

    async def _run_dedup_probe(self) -> bool:
        try:
            resp = await self._client.get(f"{self._base_root()}/_dedup_health", timeout=0.45)
            if resp.status_code == 200 and resp.json().get("image_dedup") is True:
                self._dedup_enabled = True
                print(f"[LLM] Image-dedup proxy detected at {self._base_root()} (1x upload per frame)", flush=True)
        except Exception:
            self._dedup_enabled = False
        return self._dedup_enabled

    async def _ensure_dedup_probe(self, *, non_blocking: bool = True) -> bool:
        """Probe optional image-dedup proxy without stalling the first fast-action TTFT."""
        if self._dedup_checked:
            return self._dedup_enabled
        self._dedup_checked = True
        if non_blocking:
            import asyncio

            try:
                loop = asyncio.get_running_loop()
                self._dedup_probe_task = loop.create_task(self._run_dedup_probe())
            except RuntimeError:
                pass
            return self._dedup_enabled
        return await self._run_dedup_probe()

    def _compress_images(self, messages: list[dict[str, Any]], *, force_upload_keys: set[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
        """Replace previously uploaded base64 screenshots with `cache://<sha256>` references."""
        if not self._dedup_enabled:
            return messages, []
        force = force_upload_keys or set()
        newly_sent: list[str] = []
        out_msgs: list[dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                out_msgs.append(msg)
                continue
            new_parts: list[Any] = []
            changed = False
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    iu = part.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else None
                    if isinstance(url, str) and url.startswith("data:image/"):
                        key = hashlib.sha256(url.encode("ascii")).hexdigest()[:24]
                        changed = True
                        if key in self._uploaded_img_keys and key not in force:
                            new_parts.append({"type": "image_url", "image_url": {"url": f"cache://{key}"}})
                        else:
                            new_parts.append({"type": "image_url", "image_url": {"url": url, "cache_key": key}})
                            newly_sent.append(key)
                        continue
                new_parts.append(part)
            out_msgs.append({**msg, "content": new_parts} if changed else msg)
        return out_msgs, newly_sent

    def _is_opencode_endpoint(self) -> bool:
        u = (self.cfg.base_url or "").strip().lower()
        key = sanitize_api_token(self.cfg.api_key())
        return ("opencode.ai" in u) or key.startswith("oc_sk_")

    def _headers(self) -> dict[str, str]:
        safe_sid = sanitize_ascii_field(self.session_id) or "default"
        headers = {
            "Content-Type": "application/json",
            "X-SkyDive-Session-Id": safe_sid,
        }
        if key := sanitize_api_token(self.cfg.api_key()):
            headers["Authorization"] = f"Bearer {key}"
        if self._is_opencode_endpoint():
            headers["x-opencode-session"] = safe_sid if safe_sid.startswith("ses_") else f"ses_{safe_sid}"
        return headers

    def _endpoint(self) -> str:
        base = sanitize_ascii_field(self.cfg.base_url).rstrip("/")
        return f"{base}/chat/completions"

    def _is_official_deepseek_endpoint(self) -> bool:
        try:
            return urlparse((self.cfg.base_url or "").strip()).hostname == "api.deepseek.com"
        except ValueError:
            return False

    def _is_kimi_endpoint(self) -> bool:
        if (self.cfg.dialect or "").strip().lower() == "kimi":
            return True
        u = (self.cfg.base_url or "").strip().lower()
        return any(h in u for h in ("api.kimi.com", "api.kimi.ai", "api.moonshot.cn", "api.moonshot.ai"))

    def _supports_template_kwargs(self) -> bool:
        d = (self.cfg.dialect or "").strip().lower()
        u = (self.cfg.base_url or "").strip().lower()
        if d in ("openai", "gemini", "openai_realtime", "gemini_live", "kimi"):
            return False
        if (
            "api.openai.com" in u
            or "generativelanguage.googleapis.com" in u
            or self._is_opencode_endpoint()
            or self._is_official_deepseek_endpoint()
            or self._is_kimi_endpoint()
        ):
            return False
        return True

    def build_fast_action_payload(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": self.cfg.action_max_tokens,
        }
        if self._is_kimi_endpoint():
            payload["reasoning_effort"] = getattr(self.cfg, "fast_reasoning_effort", "none")
            return payload
        action_temp = getattr(self.cfg, "action_temperature", 0.1)
        if _valid_temperature(action_temp) and not self._omit_temperature:
            payload["temperature"] = action_temp
        if self._is_official_deepseek_endpoint():
            # Official DeepSeek V4.1+ API uses top-level `thinking` object and ignores `chat_template_kwargs`.
            payload["thinking"] = {"type": "disabled"}
        elif self._supports_template_kwargs():
            template_kwargs: dict[str, Any] = {"enable_thinking": False}
            if self.cfg.dialect.lower() == "deepseek":
                template_kwargs["thinking_mode"] = "chat"
            payload["chat_template_kwargs"] = template_kwargs
        return payload

    def build_low_reflect_payload(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": False,
            "max_tokens": self.cfg.reflect_max_tokens,
            "response_format": {"type": "json_object"},
        }
        if self._is_kimi_endpoint():
            payload["reasoning_effort"] = self.cfg.reflect_reasoning_effort
            return payload
        reflect_temp = getattr(self.cfg, "reflect_temperature", 0.2)
        if _valid_temperature(reflect_temp) and not self._omit_temperature:
            payload["temperature"] = reflect_temp
        if self._is_official_deepseek_endpoint():
            # `thinking.type` wins over `reasoning_effort`, and an empty effort is rejected with HTTP 422.
            effort = (self.cfg.reflect_reasoning_effort or "").strip().lower()
            if effort in ("none", "disabled"):
                payload["thinking"] = {"type": "disabled"}
            else:
                payload["thinking"] = {"type": "enabled"}
                if effort:
                    payload["reasoning_effort"] = effort
        elif self._supports_template_kwargs():
            template_kwargs: dict[str, Any] = {
                "enable_thinking": True,
                "reasoning_effort": self.cfg.reflect_reasoning_effort,
            }
            if self.cfg.dialect.lower() == "deepseek":
                template_kwargs["thinking_mode"] = "thinking"
            else:
                payload["reasoning_effort"] = self.cfg.reflect_reasoning_effort
            payload["chat_template_kwargs"] = template_kwargs
        return payload

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        await self._ensure_dedup_probe()
        self.last_usage = {}
        self.last_ttft_ms = None
        self.last_decode_ms = None
        t0 = time.perf_counter()
        t_first_tok: float | None = None

        force_keys: set[str] | None = None
        dedup_retried = False
        for attempt in range(3):
            wire_msgs, newly_sent = self._compress_images(messages, force_upload_keys=force_keys)
            payload = self.build_fast_action_payload(wire_msgs)
            yielded_any = False
            try:
                async with self._client.stream("POST", self._endpoint(), headers=self._headers(), json=payload) as resp:
                    if resp.status_code == 409 and not dedup_retried:
                        dedup_retried = True
                        raw_err = await resp.aread()
                        try:
                            missing = set(json.loads(raw_err).get("missing_keys") or [])
                        except Exception:
                            missing = set(self._uploaded_img_keys)
                        self._uploaded_img_keys.difference_update(missing)
                        force_keys = missing or set(self._uploaded_img_keys)
                        continue
                    if resp.status_code in (502, 503, 504) and self._activate_fallback(f"HTTP {resp.status_code}"):
                        force_keys = None
                        continue
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                        if "temperature" in payload and _is_temperature_rejection(resp.status_code, body):
                            self._omit_temperature = True
                            continue
                        raise RuntimeError(f"Fast action LLM HTTP {resp.status_code}: {body}")
                    self._uploaded_img_keys.update(newly_sent)
                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            ev = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("error") is not None:
                            # Normal stream completion would flush a potentially truncated action.
                            raise RuntimeError("Fast action LLM stream error")
                        if isinstance(ev.get("usage"), dict):
                            self.last_usage = ev["usage"]
                        choices = ev.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            if self.last_ttft_ms is None:
                                t_first_tok = time.perf_counter()
                                self.last_ttft_ms = (t_first_tok - t0) * 1000.0
                            yielded_any = True
                            yield content
                    if t_first_tok is not None:
                        self.last_decode_ms = (time.perf_counter() - t_first_tok) * 1000.0
                    break
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if not yielded_any and self._activate_fallback(type(exc).__name__):
                    force_keys = None
                    continue
                raise

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        await self._ensure_dedup_probe()
        t0 = time.perf_counter()
        force_keys: set[str] | None = None
        resp: httpx.Response | None = None
        dedup_retried = False
        for attempt in range(3):
            wire_msgs, newly_sent = self._compress_images(messages, force_upload_keys=force_keys)
            payload = self.build_low_reflect_payload(wire_msgs)
            try:
                resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if self._activate_fallback(type(exc).__name__):
                    force_keys = None
                    continue
                raise
            if resp.status_code == 409 and not dedup_retried:
                dedup_retried = True
                try:
                    missing = set(resp.json().get("missing_keys") or [])
                except Exception:
                    missing = set(self._uploaded_img_keys)
                self._uploaded_img_keys.difference_update(missing)
                force_keys = missing or set(self._uploaded_img_keys)
                continue
            if resp.status_code in (502, 503, 504) and self._activate_fallback(f"HTTP {resp.status_code}"):
                force_keys = None
                continue
            if "temperature" in payload and _is_temperature_rejection(resp.status_code, resp.text[:300]):
                self._omit_temperature = True
                continue
            if resp.status_code < 400:
                self._uploaded_img_keys.update(newly_sent)
            break
        assert resp is not None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            raise RuntimeError(f"Reflection LLM HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        self.last_usage = usage
        choices = data.get("choices") or []
        msg = choices[0].get("message") if choices else {}
        content = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
        reasoning = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip() if isinstance(msg, dict) else ""
        if not content:
            # Reasoning hit reflect_max_tokens inside <think>; rescue strict JSON immediately with thinking disabled.
            rescue_instruction = (
                f"[Completed reasoning excerpt]\n{reasoning[-2000:]}\n\n"
                "Output ONLY the final valid JSON object with exact keys: "
                "task_completed, should_continue, next_action_plan."
            )
            rescue_msgs = _with_rescue_instruction(wire_msgs, rescue_instruction)
            rescue_payload = self.build_fast_action_payload(rescue_msgs)
            rescue_payload["stream"] = False
            rescue_payload.pop("stream_options", None)
            rescue_payload["max_tokens"] = 512
            rescue_payload["response_format"] = {"type": "json_object"}
            r2 = await self._client.post(self._endpoint(), headers=self._headers(), json=rescue_payload)
            if r2.status_code < 400:
                c2 = r2.json().get("choices") or []
                m2 = c2[0].get("message") if c2 else {}
                content = (m2.get("content") or "").strip() if isinstance(m2, dict) else ""
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LLMCallResult(
            content=content,
            reasoning_content=reasoning,
            elapsed_ms=elapsed_ms,
            usage=usage,
        )

    async def prefill_cache(self, messages: list[dict[str, Any]]) -> float:
        """Warm-up prefill request (max_tokens=1) to populate GPU KV cache after a window rollover.

        For dual-template endpoints where `chat` and `thinking` templates use distinct prefix headers,
        warms BOTH the fast (`chat`) and slow (`thinking/low`) prefix trees so the next fast AND
        slow calls both hit 100% of the rolled-over KV cache immediately.
        """
        import asyncio

        if self._is_official_deepseek_endpoint():
            return 0.0  # official DeepSeek doesn't benefit from dual-template rollover prefill
        await self._ensure_dedup_probe()
        req_msgs = list(messages)
        if not req_msgs or req_msgs[-1].get("role") != "user":
            req_msgs.append({"role": "user", "content": "[PREFILL]"})
        req_msgs, newly_sent = self._compress_images(req_msgs)

        async def _send(payload: dict[str, Any]) -> None:
            resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"Prefill HTTP {resp.status_code}: {resp.text[:200]}")

        fast_payload = self.build_fast_action_payload(req_msgs)
        fast_payload["stream"] = False
        fast_payload.pop("stream_options", None)
        fast_payload["max_tokens"] = 1

        t0 = time.perf_counter()
        if self.cfg.dialect.lower() == "deepseek":
            slow_payload = self.build_low_reflect_payload(req_msgs)
            slow_payload.pop("response_format", None)
            slow_payload["max_tokens"] = 1
            await asyncio.gather(_send(fast_payload), _send(slow_payload))
        else:
            await _send(fast_payload)
        self._uploaded_img_keys.update(newly_sent)
        return (time.perf_counter() - t0) * 1000.0

    async def prewarm_planner(self, system_prompt: str) -> float:
        """Send a minimal 1-token non-streaming warm-up to prime TLS & server system-prompt prefix cache."""
        await self._ensure_dedup_probe()
        payload = self.build_fast_action_payload(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "[WARMUP]"},
            ]
        )
        payload["stream"] = False
        payload.pop("stream_options", None)
        payload["max_tokens"] = 1
        t0 = time.perf_counter()
        resp = await self._client.post(self._endpoint(), headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"Planner prewarm HTTP {resp.status_code}: {resp.text[:160]}")
        return (time.perf_counter() - t0) * 1000.0

    async def detect_max_model_len(self) -> int | None:
        """Query OpenAI-compatible `/v1/models` to read deployed server `max_model_len` (best-effort)."""
        try:
            url = f"{self.cfg.base_url.rstrip('/')}/models"
            resp = await self._client.get(url, headers=self._headers(), timeout=3.0)
            if resp.status_code >= 400:
                return None
            items = resp.json().get("data") or []
            for item in items:
                if isinstance(item, dict) and item.get("id") == self.cfg.model:
                    val = item.get("max_model_len")
                    if isinstance(val, int) and val > 0:
                        return val
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("max_model_len"), int):
                    return int(item["max_model_len"])
        except Exception:
            return None
        return None

    async def release_remote_session(self) -> None:
        """Best-effort cleanup of this session's image-dedup bucket on the remote proxy."""
        if not self._dedup_enabled or not self._uploaded_img_keys:
            return
        try:
            await self._client.delete(
                f"{self._base_root()}/_dedup_session/{self.session_id}",
                headers=self._headers(),
                timeout=2.0,
            )
        except Exception:
            pass
        finally:
            self._uploaded_img_keys.clear()

    async def aclose(self) -> None:
        if self._dedup_probe_task is not None and not self._dedup_probe_task.done():
            self._dedup_probe_task.cancel()
        await self.release_remote_session()
        if self._owns_client:
            await self._client.aclose()
