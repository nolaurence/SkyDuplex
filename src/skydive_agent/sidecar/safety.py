"""High-risk action detection and async suspend/resume confirmation gate for Sidecar execution."""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from ..types import ActionCommand

RiskLevel = Literal["low", "medium", "high", "critical"]

_CRITICAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:付款|支付|结账|转账|汇款|下单购买|确认支付|\b(?:pay|payment|checkout|purchase|transfer\s+money|wire\s+transfer|place\s+order)\b)",
            re.IGNORECASE,
        ),
        "涉及付款、转账或消费下单操作",
    ),
    (
        re.compile(
            r"(?:格式化|清空回收站|永久删除|卸载|关机|重启电脑|修改注册表|"
            r"\b(?:format\s+[a-z]:|rm\s+-rf|remove-item\s+.*-recurse|shutdown|reboot|regedit|uninstall)\b)",
            re.IGNORECASE,
        ),
        "涉及系统级破坏性、格式化或永久删除操作",
    ),
)

_HIGH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:删除|删掉|移除|清空|\b(?:delete|remove|erase|purge|drop\s+table)\b)",
            re.IGNORECASE,
        ),
        "涉及删除文件、数据或内容",
    ),
    (
        re.compile(
            r"(?:发送|发出去|提交|发布|群发|回复消息|发邮件|\b(?:send|submit|publish|post\s+publicly|email)\b)",
            re.IGNORECASE,
        ),
        "涉及对外发送消息、邮件或提交表单",
    ),
    (
        re.compile(
            r"(?:sudo|powershell\s+-enc|cmd\s+/c\s+del|taskkill|kill\s+-9|net\s+user|chmod\s+777)",
            re.IGNORECASE,
        ),
        "涉及敏感终端/系统管理命令",
    ),
)

_DESTRUCTIVE_HOTKEYS: dict[tuple[str, ...], tuple[RiskLevel, str]] = {
    ("shift", "delete"): ("critical", "Shift+Delete 永久删除所选项目"),
    ("shift", "del"): ("critical", "Shift+Delete 永久删除所选项目"),
    ("ctrl", "shift", "delete"): ("high", "清除浏览器或应用数据快捷键"),
    ("alt", "f4"): ("medium", "关闭当前活动窗口"),
}

_SAFE_VERBS = frozenset({"move", "wait", "noop", "done", "say", "scroll", "pen", "marker", "label", "caption", "clear"})


@dataclass(frozen=True)
class RiskAssessment:
    level: RiskLevel
    requires_confirm: bool
    action: str
    description: str
    target: str | None = None


def assess_intent_risk(text: str, *, active_app: str = "") -> RiskAssessment:
    """Assess whether a raw user intent explicitly requests a high-risk/irreversible action."""
    cleaned = (text or "").strip()
    if not cleaned:
        return RiskAssessment("low", False, "intent", "")
    for pat, desc in _CRITICAL_PATTERNS:
        if pat.search(cleaned):
            return RiskAssessment("critical", True, "user_intent", f"{desc}：{cleaned[:100]}", target=active_app or None)
    for pat, desc in _HIGH_PATTERNS:
        if pat.search(cleaned):
            return RiskAssessment("high", True, "user_intent", f"{desc}：{cleaned[:100]}", target=active_app or None)
    return RiskAssessment("low", False, "user_intent", cleaned[:100], target=active_app or None)


def assess_action_risk(
    cmd: ActionCommand,
    *,
    goal: str = "",
    active_app: str = "",
) -> RiskAssessment:
    """Inspect a concrete GUI/keyboard command before OS injection."""
    verb = cmd.verb.lower()
    if verb in _SAFE_VERBS:
        return RiskAssessment("low", False, cmd.raw, "", target=active_app or None)

    if verb in ("press", "hotkey"):
        keys = tuple(sorted(str(k).strip().lower() for k in cmd.args.get("keys", []) if str(k).strip()))
        # Check canonical combinations
        raw_keys = tuple(str(k).strip().lower() for k in cmd.args.get("keys", []) if str(k).strip())
        if raw_keys in _DESTRUCTIVE_HOTKEYS:
            lvl, desc = _DESTRUCTIVE_HOTKEYS[raw_keys]
            return RiskAssessment(lvl, lvl in ("high", "critical"), cmd.raw, desc, target=active_app or None)
        if ("shift" in keys and ("delete" in keys or "del" in keys)):
            return RiskAssessment("critical", True, cmd.raw, "永久删除所选文件或条目 (Shift+Delete)", target=active_app or None)
        if raw_keys in (("delete",), ("del",)) and any(
            k in (active_app or "").lower() for k in ("explorer", "files", "finder")
        ):
            return RiskAssessment("high", True, cmd.raw, "在文件管理器中执行删除键 (Delete)", target=active_app or None)
        if raw_keys in (("enter",), ("return",), ("ctrl", "enter")):
            # Sending / confirming a risky goal via Enter
            goal_risk = assess_intent_risk(goal, active_app=active_app)
            if goal_risk.requires_confirm:
                return RiskAssessment(
                    goal_risk.level,
                    True,
                    cmd.raw,
                    f"即将按键确认高危任务：{goal_risk.description}",
                    target=active_app or None,
                )

    if verb == "type":
        typed = str(cmd.args.get("text", ""))
        for pat, desc in (*_CRITICAL_PATTERNS, *_HIGH_PATTERNS):
            if pat.search(typed):
                lvl: RiskLevel = "critical" if (pat, desc) in _CRITICAL_PATTERNS else "high"
                return RiskAssessment(lvl, True, cmd.raw, f"即将输入敏感/高危内容（{desc}）", target=active_app or None)

    if verb in ("click", "double_click"):
        goal_risk = assess_intent_risk(goal, active_app=active_app)
        if goal_risk.requires_confirm:
            x, y = cmd.args.get("x"), cmd.args.get("y")
            return RiskAssessment(
                goal_risk.level,
                True,
                cmd.raw,
                f"即将点击 ({x}, {y}) 执行高危操作：{goal_risk.description}",
                target=active_app or f"({x}, {y})",
            )

    return RiskAssessment("low", False, cmd.raw, "", target=active_app or None)


class ApprovalGate:
    """Async suspend/resume gate for high-risk actions awaiting user `confirm_response`."""

    def __init__(self, *, default_timeout_s: float = 60.0) -> None:
        self.default_timeout_s = default_timeout_s
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._meta: dict[str, dict[str, Any]] = {}

    def pending_ids(self) -> list[str]:
        return list(self._pending.keys())

    async def request_approval(
        self,
        *,
        action: str,
        description: str,
        risk_level: RiskLevel,
        target: str | None = None,
        task_id: str | None = None,
        emit_request: Callable[[dict[str, Any]], Awaitable[None]],
        timeout_s: float | None = None,
    ) -> tuple[bool, str]:
        """Suspend caller until approved, rejected, timed out, or cancelled.

        Returns `(approved, reason)`.
        """
        confirm_id = "cfm_" + uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._pending[confirm_id] = fut
        payload: dict[str, Any] = {
            "type": "confirm_request",
            "confirmId": confirm_id,
            "taskId": task_id,
            "action": action,
            "description": description,
            "riskLevel": risk_level,
            "target": target,
            "timestamp": int(time.time() * 1000),
        }
        self._meta[confirm_id] = payload
        await emit_request(payload)

        eff_timeout = self.default_timeout_s if timeout_s is None else timeout_s
        try:
            approved = await asyncio.wait_for(fut, timeout=max(0.1, float(eff_timeout)))
            return (True, "approved") if approved else (False, "rejected_by_user")
        except TimeoutError:
            return False, "confirm_timeout"
        except asyncio.CancelledError:
            return False, "aborted"
        finally:
            self._pending.pop(confirm_id, None)
            self._meta.pop(confirm_id, None)

    def resolve(self, confirm_id: str, approved: bool) -> bool:
        fut = self._pending.get(confirm_id)
        if fut is None or fut.done():
            return False
        fut.set_result(bool(approved))
        return True

    def cancel_all(self, reason: str = "aborted") -> int:
        cancelled = 0
        for cid, fut in list(self._pending.items()):
            if not fut.done():
                fut.cancel(reason)
                cancelled += 1
            self._pending.pop(cid, None)
            self._meta.pop(cid, None)
        return cancelled
