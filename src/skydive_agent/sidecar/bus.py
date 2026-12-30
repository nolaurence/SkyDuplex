"""Lightweight typed asynchronous message bus (`AgentBus`) & multi-task ledger for SkyDuplex Sidecar.

Inspired by robot/harness message-bus architectures:
  - Decouples real-time foreground events from background CUA / MCP / Coding-Agent execution.
  - Typed pub/sub with named publishers/subscribers, priority thresholds, and `max_hop` loop prevention.
  - Strictly separates stable `task_id` from transient voice-model `call_id` so tasks survive session rotation.
  - Zero external dependencies; bounded in-memory audit ring for live diagnostics & topology introspection.
"""
from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

BUS_TOPIC_ALL = "*"
BUS_DEFAULT_MAX_HOP = 6
_AUDIT_RING_CAPACITY = 200
_RATE_WINDOW_S = 60.0
_RATE_RING_CAPACITY = 256


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True)
class BusMessage:
    id: str
    topic: str
    source: str
    payload: dict[str, Any]
    priority: int = 0
    hop: int = 0
    max_hop: int = BUS_DEFAULT_MAX_HOP
    trace_id: str | None = None
    task_id: str | None = None
    timestamp: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "topic": self.topic,
            "source": self.source,
            "payload": self.payload,
            "priority": self.priority,
            "hop": self.hop,
            "max_hop": self.max_hop,
            "traceId": self.trace_id,
            "taskId": self.task_id,
            "timestamp": self.timestamp,
        }


BusHandler = Callable[[BusMessage], Awaitable[None] | None]


@dataclass
class _Subscription:
    id: str
    topic: str
    subscriber: str
    min_priority: int
    handler: BusHandler
    subscribed_at: int = field(default_factory=_now_ms)


@dataclass
class _PublisherStat:
    count: int = 0
    last_at: int = 0
    last_summary: str = ""


@dataclass
class _TopicStat:
    publishers: dict[str, _PublisherStat] = field(default_factory=dict)
    total_count: int = 0
    recent_at: deque[float] = field(default_factory=lambda: deque(maxlen=_RATE_RING_CAPACITY))


class AgentBus:
    """In-process typed async pub/sub bus with loop protection and topology diagnostics."""

    def __init__(self, *, audit_capacity: int = _AUDIT_RING_CAPACITY) -> None:
        self._subs: dict[str, list[_Subscription]] = {}
        self._topic_stats: dict[str, _TopicStat] = {}
        self._audit: deque[dict[str, Any]] = deque(maxlen=max(20, int(audit_capacity)))
        self._dropped_max_hop: int = 0

    def subscribe(
        self,
        topic: str,
        handler: BusHandler,
        *,
        subscriber: str,
        min_priority: int = 0,
    ) -> Callable[[], None]:
        """Register a named subscriber on `topic` (or `*` for all topics). Returns an unsubscribe callback."""
        clean_topic = (topic or "").strip()
        clean_sub = (subscriber or "").strip() or "anonymous"
        if not clean_topic:
            raise ValueError("topic must be non-empty")
        sub = _Subscription(
            id=f"sub_{uuid.uuid4().hex[:10]}",
            topic=clean_topic,
            subscriber=clean_sub,
            min_priority=int(min_priority),
            handler=handler,
        )
        self._subs.setdefault(clean_topic, []).append(sub)

        def _unsub() -> None:
            lst = self._subs.get(clean_topic)
            if not lst:
                return
            self._subs[clean_topic] = [s for s in lst if s.id != sub.id]
            if not self._subs[clean_topic]:
                self._subs.pop(clean_topic, None)

        return _unsub

    async def publish(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        source: str = "sidecar",
        priority: int = 0,
        hop: int = 0,
        max_hop: int = BUS_DEFAULT_MAX_HOP,
        trace_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish a message to all matching subscribers whose `min_priority <= priority`."""
        msg = BusMessage(
            id=f"msg_{uuid.uuid4().hex[:12]}",
            topic=topic.strip(),
            source=(source or "sidecar").strip(),
            payload=dict(payload or {}),
            priority=int(priority),
            hop=int(hop),
            max_hop=max(1, int(max_hop)),
            trace_id=trace_id,
            task_id=task_id,
        )
        if msg.hop >= msg.max_hop:
            self._dropped_max_hop += 1
            self._audit.append({**msg.to_dict(), "verdict": "dropped_max_hop", "deliveredTo": []})
            return {"verdict": "dropped_max_hop", "message": msg, "deliveredTo": []}

        # Update topic & publisher stats safely (never fail delivery)
        try:
            st = self._topic_stats.setdefault(msg.topic, _TopicStat())
            st.total_count += 1
            st.recent_at.append(time.monotonic())
            ps = st.publishers.setdefault(msg.source, _PublisherStat())
            ps.count += 1
            ps.last_at = msg.timestamp
            summary_raw = msg.payload.get("summary") or msg.payload.get("message") or msg.payload.get("intent") or ""
            ps.last_summary = str(summary_raw)[:120]
        except Exception:
            pass

        targets: list[_Subscription] = []
        for s in self._subs.get(msg.topic, []):
            if msg.priority >= s.min_priority:
                targets.append(s)
        if msg.topic != BUS_TOPIC_ALL:
            for s in self._subs.get(BUS_TOPIC_ALL, []):
                if msg.priority >= s.min_priority:
                    targets.append(s)

        delivered_to: list[str] = []
        for sub in targets:
            try:
                res = sub.handler(msg)
                if inspect.isawaitable(res):
                    await res
                delivered_to.append(sub.subscriber)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[BUS] subscriber {sub.subscriber!r} error on {msg.topic!r}: {exc}", flush=True)

        self._audit.append({**msg.to_dict(), "verdict": "delivered", "deliveredTo": delivered_to})
        return {"verdict": "delivered", "message": msg, "deliveredTo": delivered_to}

    def recent_messages(self, *, topic: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        cap = max(1, min(200, int(limit)))
        items = list(self._audit)
        if topic:
            items = [m for m in items if m.get("topic") == topic]
        return items[-cap:]

    def topology_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        topics: list[dict[str, Any]] = []
        all_topic_names = sorted(set(self._topic_stats.keys()) | set(self._subs.keys()))
        for tname in all_topic_names:
            st = self._topic_stats.get(tname)
            subs = self._subs.get(tname, [])
            rate = 0
            pubs: list[dict[str, Any]] = []
            total = 0
            if st is not None:
                total = st.total_count
                rate = sum(1 for ts in st.recent_at if now - ts <= _RATE_WINDOW_S)
                pubs = [
                    {
                        "name": pname,
                        "count": ps.count,
                        "lastAt": ps.last_at,
                        "lastSummary": ps.last_summary,
                    }
                    for pname, ps in st.publishers.items()
                ]
            topics.append(
                {
                    "topic": tname,
                    "totalCount": total,
                    "ratePerMin": rate,
                    "publishers": pubs,
                    "subscribers": [
                        {
                            "name": s.subscriber,
                            "minPriority": s.min_priority,
                            "subscribedAt": s.subscribed_at,
                        }
                        for s in subs
                    ],
                }
            )
        return {
            "topics": topics,
            "droppedMaxHop": self._dropped_max_hop,
            "auditSize": len(self._audit),
        }


@dataclass
class TaskRecord:
    task_id: str
    goal: str
    kind: str = "cua"  # "cua" | "mcp" | "coding"
    status: str = "queued"  # "queued" | "running" | "waiting_confirm" | "completed" | "aborted" | "failed"
    trace_id: str | None = None
    origin_call_id: str | None = None
    summary: str = ""
    reply: str | None = None
    created_at: int = field(default_factory=_now_ms)
    updated_at: int = field(default_factory=_now_ms)
    steps: int = 0
    follow_ups: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "taskId": self.task_id,
            "goal": self.goal,
            "kind": self.kind,
            "status": self.status,
            "traceId": self.trace_id,
            "originCallId": self.origin_call_id,
            "summary": self.summary,
            "reply": self.reply,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "steps": self.steps,
            "followUps": list(self.follow_ups),
        }


class TaskLedger:
    """Tracks foreground-delegated background tasks independently of transient voice connections."""

    def __init__(self, *, max_records: int = 100) -> None:
        self._max_records = max(10, int(max_records))
        self._tasks: dict[str, TaskRecord] = {}
        self._order: deque[str] = deque()

    def create(
        self,
        goal: str,
        *,
        task_id: str | None = None,
        kind: str = "cua",
        trace_id: str | None = None,
        origin_call_id: str | None = None,
    ) -> TaskRecord:
        tid = (task_id or "").strip() or f"task_{uuid.uuid4().hex[:10]}"
        rec = TaskRecord(
            task_id=tid,
            goal=goal.strip(),
            kind=kind,
            status="queued",
            trace_id=trace_id,
            origin_call_id=origin_call_id,
            summary=f"已受理：{goal.strip()[:120]}",
        )
        self._tasks[tid] = rec
        self._order.append(tid)
        while len(self._order) > self._max_records:
            old = self._order.popleft()
            if old != tid:
                self._tasks.pop(old, None)
        return rec

    def get(self, task_id: str | None) -> TaskRecord | None:
        if not task_id:
            return None
        return self._tasks.get(task_id)

    def update(
        self,
        task_id: str,
        *,
        status: str | None = None,
        summary: str | None = None,
        reply: str | None = None,
        inc_step: bool = False,
        follow_up: str | None = None,
    ) -> TaskRecord | None:
        rec = self._tasks.get(task_id)
        if rec is None:
            return None
        if status is not None:
            rec.status = status
        if summary is not None:
            rec.summary = summary[:320]
        if reply is not None:
            rec.reply = reply[:320]
        if inc_step:
            rec.steps += 1
        if follow_up:
            rec.follow_ups.append(follow_up[:240])
        rec.updated_at = _now_ms()
        return rec

    def active_tasks(self) -> list[dict[str, Any]]:
        return [
            r.to_dict()
            for tid in self._order
            if (r := self._tasks.get(tid)) is not None
            and r.status in ("queued", "running", "waiting_confirm")
        ]

    def recent_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        tids = list(self._order)[-max(1, int(limit)) :]
        return [self._tasks[tid].to_dict() for tid in tids if tid in self._tasks]
