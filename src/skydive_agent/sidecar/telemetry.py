"""Segmented end-to-end latency telemetry & diagnostics tracker for SkyDuplex.

Tracks foreground and background stages separately (rather than a single opaque E2E number):
  - Foreground (reported by Electron): `uplink_rms`, `outbox_ms`, `first_tool_call_ms`, `ttfa_ms`,
    `context_usage_ratio`, `provider`, `quiet_skipped`.
  - Background (measured by Python Sidecar): `queue_wait_ms`, `screenshot_ms`, `ui_tree_ms`,
    `vlm_first_token_ms`, `vlm_total_ms`, `action_exec_ms`, `reflect_ms`, `e2e_ms`.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any


def _now_ms() -> int:
    return int(time.time() * 1000)


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = int(round((len(ordered) - 1) * max(0.0, min(1.0, p))))
    return round(ordered[idx], 1)


@dataclass
class TraceRecord:
    trace_id: str
    task_id: str | None = None
    intent: str = ""
    route: str = "vlm"  # "fast_path" | "vlm" | "mcp" | "coding" | "foreground"
    started_at: int = field(default_factory=_now_ms)
    finished_at: int | None = None
    status: str = "running"
    metrics: dict[str, float] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "traceId": self.trace_id,
            "taskId": self.task_id,
            "intent": self.intent,
            "route": self.route,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "status": self.status,
            "metrics": {k: round(v, 2) for k, v in self.metrics.items()},
            "meta": dict(self.meta),
        }


class LatencyTracker:
    """Thread-safe bounded trace store with live foreground metrics and percentile summaries."""

    def __init__(self, *, max_traces: int = 120) -> None:
        self._lock = threading.Lock()
        self._traces: dict[str, TraceRecord] = {}
        self._order: deque[str] = deque()
        self._max_traces = max(20, int(max_traces))
        self._foreground_live: dict[str, Any] = {
            "provider": "",
            "uplinkRms": 0.0,
            "outboxMs": None,
            "ttfaMs": None,
            "firstToolCallMs": None,
            "contextUsageRatio": 0.0,
            "quietSkipped": 0,
            "rotations": 0,
            "preconnectReady": False,
            "updatedAt": 0,
        }

    def start_trace(
        self,
        *,
        trace_id: str | None = None,
        task_id: str | None = None,
        intent: str = "",
        route: str = "vlm",
        meta: dict[str, Any] | None = None,
    ) -> str:
        tid = (trace_id or "").strip() or f"tr_{uuid.uuid4().hex[:12]}"
        rec = TraceRecord(
            trace_id=tid,
            task_id=task_id,
            intent=(intent or "")[:160],
            route=route,
            meta=dict(meta or {}),
        )
        with self._lock:
            self._traces[tid] = rec
            self._order.append(tid)
            while len(self._order) > self._max_traces:
                old = self._order.popleft()
                if old != tid:
                    self._traces.pop(old, None)
        return tid

    def record_stage(
        self,
        trace_id: str | None,
        stage: str,
        value_ms: float,
        *,
        meta: dict[str, Any] | None = None,
    ) -> None:
        if not trace_id:
            return
        with self._lock:
            rec = self._traces.get(trace_id)
            if rec is None:
                return
            rec.metrics[stage] = float(value_ms)
            if meta:
                rec.meta.update(meta)

    def finish_trace(
        self,
        trace_id: str | None,
        *,
        status: str = "completed",
        route: str | None = None,
    ) -> None:
        if not trace_id:
            return
        now = _now_ms()
        with self._lock:
            rec = self._traces.get(trace_id)
            if rec is None:
                return
            rec.status = status
            if route:
                rec.route = route
            rec.finished_at = now
            if "e2e_ms" not in rec.metrics:
                rec.metrics["e2e_ms"] = max(0.0, float(now - rec.started_at))

    def ingest_foreground_report(self, report: dict[str, Any]) -> None:
        if not isinstance(report, dict):
            return
        now = _now_ms()
        with self._lock:
            if isinstance(report.get("provider"), str):
                self._foreground_live["provider"] = report["provider"]
            if isinstance(report.get("uplinkRms"), (int, float)):
                self._foreground_live["uplinkRms"] = round(float(report["uplinkRms"]), 4)
            if isinstance(report.get("outboxMs"), (int, float)):
                self._foreground_live["outboxMs"] = round(float(report["outboxMs"]), 1)
            if isinstance(report.get("ttfaMs"), (int, float)):
                self._foreground_live["ttfaMs"] = round(float(report["ttfaMs"]), 1)
            if isinstance(report.get("firstToolCallMs"), (int, float)):
                self._foreground_live["firstToolCallMs"] = round(float(report["firstToolCallMs"]), 1)
            if isinstance(report.get("contextUsageRatio"), (int, float)):
                self._foreground_live["contextUsageRatio"] = round(
                    max(0.0, min(1.0, float(report["contextUsageRatio"]))), 4
                )
            if isinstance(report.get("quietSkipped"), (int, float)):
                self._foreground_live["quietSkipped"] = int(report["quietSkipped"])
            if isinstance(report.get("rotations"), (int, float)):
                self._foreground_live["rotations"] = int(report["rotations"])
            if isinstance(report.get("preconnectReady"), bool):
                self._foreground_live["preconnectReady"] = report["preconnectReady"]
            self._foreground_live["updatedAt"] = now

            trace_id = report.get("traceId")
            if isinstance(trace_id, str) and trace_id in self._traces:
                rec = self._traces[trace_id]
                for src_k, dst_k in (
                    ("outboxMs", "outbox_ms"),
                    ("ttfaMs", "ttfa_ms"),
                    ("firstToolCallMs", "first_tool_call_ms"),
                ):
                    if isinstance(report.get(src_k), (int, float)):
                        rec.metrics[dst_k] = float(report[src_k])

    def snapshot(self, *, limit: int = 30) -> dict[str, Any]:
        with self._lock:
            recent = [
                self._traces[tid]
                for tid in list(self._order)[-max(1, min(100, int(limit))) :]
                if tid in self._traces
            ]
            fg = dict(self._foreground_live)

        stage_buckets: dict[str, list[float]] = {}
        for rec in recent:
            for k, v in rec.metrics.items():
                stage_buckets.setdefault(k, []).append(v)

        summary: dict[str, dict[str, Any]] = {}
        for stage, vals in sorted(stage_buckets.items()):
            summary[stage] = {
                "count": len(vals),
                "avg": round(sum(vals) / len(vals), 1),
                "p50": _percentile(vals, 0.50),
                "p95": _percentile(vals, 0.95),
            }

        return {
            "foreground": fg,
            "summary": summary,
            "recentTraces": [r.to_dict() for r in reversed(recent)],
            "totalTracked": len(self._order),
        }
