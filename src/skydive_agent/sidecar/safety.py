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
ApprovalDecision = Literal["allow_once", "allow_session", "deny"]

_CRITICAL_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(
            r"(?:付款|支付|结账|转账|汇款|下单购买|确认支付|\b(?:pay|payment|checkout|purchase|transfer\s+money|wire\s+transfer|place\s+order)\b)",
            re.IGNORECASE,
        ),
        "涉及付款、转账或消费下单操作",
        "payment",
    ),
    (
        re.compile(
            r"(?:格式化|清空回收站|永久删除|卸载|关机|重启电脑|修改注册表|"
            r"\b(?:format\s+[a-z]:|rm\s+-rf|remove-item\s+.*-recurse|shutdown|reboot|regedit|uninstall)\b)",
            re.IGNORECASE,
        ),
        "涉及系统级破坏性、格式化或永久删除操作",
        "destructive_system",
    ),
)

_HIGH_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(
            r"(?:删除|删掉|移除|清空|\b(?:delete|remove|erase|purge|drop\s+table)\b)",
            re.IGNORECASE,
        ),
        "涉及删除文件、数据或内容",
        "delete",
    ),
    (
        re.compile(
            r"(?:发送|发出去|提交|发布|群发|回复消息|发邮件|\b(?:send|submit|publish|post\s+publicly|email)\b)",
            re.IGNORECASE,
        ),
        "涉及对外发送消息、邮件或提交表单",
        "send_message",
    ),
    (
        re.compile(
            r"(?:sudo|powershell\s+-enc|cmd\s+/c\s+del|taskkill|kill\s+-9|net\s+user|chmod\s+777)",
            re.IGNORECASE,
        ),
        "涉及敏感终端/系统管理命令",
        "system_cmd",
    ),
)

_DESTRUCTIVE_HOTKEYS: dict[tuple[str, ...], tuple[RiskLevel, str, str]] = {
    ("shift", "delete"): ("critical", "Shift+Delete 永久删除所选项目", "destructive_hotkey"),
    ("shift", "del"): ("critical", "Shift+Delete 永久删除所选项目", "destructive_hotkey"),
    ("ctrl", "shift", "delete"): ("high", "清除浏览器或应用数据快捷键", "delete"),
    ("alt", "f4"): ("medium", "关闭当前活动窗口", "window_close"),
}

_SAFE_VERBS = frozenset({"move", "wait", "noop", "done", "say", "scroll", "pen", "marker", "label", "caption", "clear"})

_SPEECH_QUIET_TEMP_RE = re.compile(
    r"(?:先别说话|暂时别说话|先安静一下|暂时静音|先不要播报|stay\s+quiet\s+for\s+now|quiet\s+for\s+now)",
    re.IGNORECASE,
)
_SPEECH_QUIET_SESSION_RE = re.compile(
    r"(?:保持安静|全程静音|不要语音播报|关掉播报|不要出声|mute\s+voice\s+replies|stay\s+silent)",
    re.IGNORECASE,
)
_SPEECH_ANNOUNCE_FINISH_RE = re.compile(
    r"(?:完成时告诉我|做完告诉我|每个任务完成告诉我|汇报结果|tell\s+me\s+when\s+you\s+finish)",
    re.IGNORECASE,
)
_SPEECH_RESTORE_RE = re.compile(
    r"(?:恢复默认|恢复语音|恢复播报|可以说话了|restore\s+defaults)",
    re.IGNORECASE,
)


@dataclass
class SpeechPreferenceState:
    """Explicit user voice-reply preference (default / announce_on_finish / quiet)."""

    mode: Literal["default", "announce_on_finish", "quiet"] = "default"
    expires_at: float | None = None

    def current_mode(self, now: float | None = None) -> Literal["default", "announce_on_finish", "quiet"]:
        ts = time.monotonic() if now is None else now
        if self.expires_at is not None and ts >= self.expires_at:
            self.mode = "default"
            self.expires_at = None
        return self.mode

    def should_speak(self, *, event_kind: str = "step", now: float | None = None) -> bool:
        m = self.current_mode(now)
        if m == "quiet":
            return False
        if m == "announce_on_finish":
            return event_kind in ("completed", "failed", "question", "confirm")
        return True


def parse_speech_preference(text: str) -> tuple[Literal["default", "announce_on_finish", "quiet"], float | None] | None:
    """Match explicit voice-reply preference commands without an extra LLM call.

    Returns `(mode, duration_seconds_or_None_for_session)` or `None` if no explicit command matched.
    """
    s = (text or "").strip()
    if not s or len(s) > 48:
        return None
    if _SPEECH_RESTORE_RE.search(s):
        return ("default", None)
    if _SPEECH_QUIET_TEMP_RE.search(s):
        return ("quiet", 300.0)
    if _SPEECH_QUIET_SESSION_RE.search(s):
        return ("quiet", None)
    if _SPEECH_ANNOUNCE_FINISH_RE.search(s):
        return ("announce_on_finish", None)
    return None


@dataclass(frozen=True)
class RiskAssessment:
    level: RiskLevel
    requires_confirm: bool
    action: str
    description: str
    target: str | None = None
    category: str = "general"


def assess_intent_risk(text: str, *, active_app: str = "") -> RiskAssessment:
    """Assess whether a raw user intent explicitly requests a high-risk/irreversible action."""
    cleaned = (text or "").strip()
    if not cleaned:
        return RiskAssessment("low", False, "intent", "", category="none")
    for pat, desc, cat in _CRITICAL_PATTERNS:
        if pat.search(cleaned):
            return RiskAssessment(
                "critical", True, "user_intent", f"{desc}：{cleaned[:100]}", target=active_app or None, category=cat
            )
    for pat, desc, cat in _HIGH_PATTERNS:
        if pat.search(cleaned):
            return RiskAssessment(
                "high", True, "user_intent", f"{desc}：{cleaned[:100]}", target=active_app or None, category=cat
            )
    return RiskAssessment("low", False, "user_intent", cleaned[:100], target=active_app or None, category="none")


def assess_action_risk(
    cmd: ActionCommand,
    *,
    goal: str = "",
    active_app: str = "",
) -> RiskAssessment:
    """Inspect a concrete GUI/keyboard command before OS injection."""
    verb = cmd.verb.lower()
    if verb in _SAFE_VERBS:
        return RiskAssessment("low", False, cmd.raw, "", target=active_app or None, category="none")

    if verb in ("press", "hotkey"):
        keys = tuple(sorted(str(k).strip().lower() for k in cmd.args.get("keys", []) if str(k).strip()))
        # Check canonical combinations
        raw_keys = tuple(str(k).strip().lower() for k in cmd.args.get("keys", []) if str(k).strip())
        if raw_keys in _DESTRUCTIVE_HOTKEYS:
            lvl, desc, cat = _DESTRUCTIVE_HOTKEYS[raw_keys]
            return RiskAssessment(
                lvl, lvl in ("high", "critical"), cmd.raw, desc, target=active_app or None, category=cat
            )
        if ("shift" in keys and ("delete" in keys or "del" in keys)):
            return RiskAssessment(
                "critical",
                True,
                cmd.raw,
                "永久删除所选文件或条目 (Shift+Delete)",
                target=active_app or None,
                category="destructive_hotkey",
            )
        if raw_keys in (("delete",), ("del",)) and any(
            k in (active_app or "").lower() for k in ("explorer", "files", "finder")
        ):
            return RiskAssessment(
                "high",
                True,
                cmd.raw,
                "在文件管理器中执行删除键 (Delete)",
                target=active_app or None,
                category="delete",
            )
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
                    category=goal_risk.category,
                )

    if verb == "type":
        typed = str(cmd.args.get("text", ""))
        for pat, desc, cat in (*_CRITICAL_PATTERNS, *_HIGH_PATTERNS):
            if pat.search(typed):
                lvl: RiskLevel = "critical" if (pat, desc, cat) in _CRITICAL_PATTERNS else "high"
                return RiskAssessment(
                    lvl, True, cmd.raw, f"即将输入敏感/高危内容（{desc}）", target=active_app or None, category=cat
                )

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
                category=goal_risk.category,
            )

    return RiskAssessment("low", False, cmd.raw, "", target=active_app or None, category="none")


class ApprovalGate:
    """Async suspend/resume gate for high-risk actions awaiting user `confirm_response`.

    Supports tiered approval policies:
      - `allow_once`: approve only this confirmation
      - `allow_session`: approve this confirmation AND auto-approve the same risk category for this session
      - `deny`: reject this action
    """

    def __init__(self, *, default_timeout_s: float = 60.0) -> None:
        self.default_timeout_s = default_timeout_s
        self._pending: dict[str, asyncio.Future[ApprovalDecision]] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self._session_grants: set[str] = set()

    def pending_ids(self) -> list[str]:
        return list(self._pending.keys())

    def is_category_allowed(self, category: str | None) -> bool:
        cat = (category or "").strip().lower()
        return bool(cat and cat != "none" and cat in self._session_grants)

    def list_session_grants(self) -> list[str]:
        return sorted(self._session_grants)

    def reset_session_grants(self) -> None:
        self._session_grants.clear()

    async def request_approval(
        self,
        *,
        action: str,
        description: str,
        risk_level: RiskLevel,
        target: str | None = None,
        task_id: str | None = None,
        category: str = "general",
        emit_request: Callable[[dict[str, Any]], Awaitable[None]],
        timeout_s: float | None = None,
    ) -> tuple[bool, str]:
        """Suspend caller until approved, rejected, timed out, or cancelled.

        Returns `(approved, reason)`.
        """
        cat_norm = (category or "general").strip().lower()
        if self.is_category_allowed(cat_norm):
            return True, "session_allowed"

        confirm_id = "cfm_" + uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[ApprovalDecision] = loop.create_future()
        self._pending[confirm_id] = fut
        payload: dict[str, Any] = {
            "type": "confirm_request",
            "confirmId": confirm_id,
            "taskId": task_id,
            "action": action,
            "description": description,
            "riskLevel": risk_level,
            "category": cat_norm,
            "target": target,
            "timestamp": int(time.time() * 1000),
        }
        self._meta[confirm_id] = payload
        await emit_request(payload)

        eff_timeout = self.default_timeout_s if timeout_s is None else timeout_s
        try:
            decision = await asyncio.wait_for(fut, timeout=max(0.1, float(eff_timeout)))
            if decision == "allow_session":
                if cat_norm and cat_norm != "none":
                    self._session_grants.add(cat_norm)
                return True, "approved_session"
            if decision == "allow_once":
                return True, "approved"
            return False, "rejected_by_user"
        except TimeoutError:
            return False, "confirm_timeout"
        except asyncio.CancelledError:
            return False, "aborted"
        finally:
            self._pending.pop(confirm_id, None)
            self._meta.pop(confirm_id, None)

    def resolve(
        self,
        confirm_id: str,
        approved: bool,
        *,
        decision: ApprovalDecision | str | None = None,
    ) -> bool:
        fut = self._pending.get(confirm_id)
        if fut is None or fut.done():
            return False
        norm_decision: ApprovalDecision
        if isinstance(decision, str) and decision.strip().lower() in ("allow_once", "allow_session", "deny"):
            norm_decision = decision.strip().lower()  # type: ignore[assignment]
        else:
            norm_decision = "allow_once" if approved else "deny"
        fut.set_result(norm_decision)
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
