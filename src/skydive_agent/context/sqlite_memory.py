"""SQLite-backed structured foreground memory & session handoff store.

Provides:
  - Durable timeline of foreground voice/text turns (`turns`).
  - L1 compact profile key/values (`profile`) & L2 searchable task/session summaries (`summaries`).
  - Recent action receipts (`receipts`) filtered for sensitive text/credentials.
  - Zero-dependency hybrid keyword + character-ngram cosine search (`search`).
  - Compact session rotation / handoff context builder (`build_handoff_payload`) that preserves
    L1 profile, recent conversation summaries, and outstanding background task states across
    foreground voice connection handoffs.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")
_SECRET_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9_-]{12,}|api[_-]?key\s*[:=]\s*\S+|password\s*[:=]\s*\S+|bearer\s+[a-zA-Z0-9._-]{12,})",
    re.IGNORECASE,
)
_BROWSER_PREF_RE = re.compile(
    r"(?:常用|平时用|默认(?:用|浏览器(?:是|用))?|喜欢用|prefer(?:red)?\s+browser(?:\s+is)?|use)\s*"
    r"(Chrome|Edge|Firefox|Safari|Arc|Brave|Chromium)\b",
    re.IGNORECASE,
)
_EDITOR_PREF_RE = re.compile(
    r"(?:常用|平时用|默认(?:用|编辑器(?:是|用))?|喜欢用|prefer(?:red)?\s+editor(?:\s+is)?)\s*"
    r"(VS\s*Code|VSCode|Cursor|PyCharm|IntelliJ|WebStorm|Neovim|Vim|Zed|Sublime)",
    re.IGNORECASE,
)
_WORKSPACE_PREF_RE = re.compile(
    r"(?:项目目录|工作目录|代码目录|workspace|repo\s*dir)\s*(?:是|在|为|:|：|=|\bis\b)\s*([A-Za-z]:\\[^\s，。,;；\"']+|(?:~/|/)[^\s，。,;；\"']+)",
    re.IGNORECASE,
)


def extract_profile_facts(text: str) -> dict[str, str]:
    """Extract explicit, non-sensitive user preferences from a user utterance for L1 profile memory."""
    clean = _sanitize_memory_text(text, 600)
    if not clean or "[REDACTED]" in clean:
        return {}
    facts: dict[str, str] = {}
    if m := _BROWSER_PREF_RE.search(clean):
        facts["preferred_browser"] = m.group(1).strip()
    if m := _EDITOR_PREF_RE.search(clean):
        ed = m.group(1).strip()
        facts["preferred_editor"] = "VS Code" if ed.lower().replace(" ", "") == "vscode" else ed
    if m := _WORKSPACE_PREF_RE.search(clean):
        facts["workspace_dir"] = m.group(1).strip().rstrip("\\/")
    low = clean.lower()
    if any(k in clean for k in ("回复尽量简短", "简洁一点", "简短回复")) or "be concise" in low:
        facts["reply_style"] = "concise"
    elif any(k in clean for k in ("用英文回复", "英文回答")) or "reply in english" in low:
        facts["reply_language"] = "en"
    elif any(k in clean for k in ("用中文回复", "中文回答")) or "reply in chinese" in low:
        facts["reply_language"] = "zh"
    return facts


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sanitize_memory_text(text: str, max_len: int = 600) -> str:
    cleaned = _SECRET_RE.sub("[REDACTED]", (text or "").strip())
    return cleaned[:max_len]


def _tokenize_for_hybrid(text: str) -> Counter[str]:
    low = (text or "").lower()
    toks = _TOKEN_RE.findall(low)
    grams: list[str] = list(toks)
    # Add character bigrams for CJK & compound matching without external embeddings
    for i in range(len(toks) - 1):
        if len(toks[i]) == 1 and len(toks[i + 1]) == 1:
            grams.append(toks[i] + toks[i + 1])
    return Counter(grams)


def _cosine_similarity(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


class ForegroundMemoryStore:
    """Thread-safe SQLite store for foreground memory, receipts, hybrid search, and session handoff."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS profile (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'speech',
                task_id TEXT,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_turns_session_ts ON turns(session_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                source_turn_ids TEXT NOT NULL DEFAULT '[]',
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_summaries_ts ON summaries(created_at DESC);

            CREATE TABLE IF NOT EXISTS receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                goal TEXT NOT NULL,
                outcome TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_receipts_ts ON receipts(created_at DESC);
            """
        )
        self._conn.commit()

    def set_profile(self, key: str, value: str) -> None:
        k = (key or "").strip()[:64]
        v = _sanitize_memory_text(value, 300)
        if not k:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO profile(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (k, v, _now_ms()),
            )
            self._conn.commit()

    def get_profile(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM profile ORDER BY key ASC").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def record_turn(
        self,
        session_id: str,
        role: str,
        text: str,
        *,
        kind: str = "speech",
        task_id: str | None = None,
    ) -> int:
        clean_text = _sanitize_memory_text(text, 1000)
        if not clean_text:
            return 0
        now = _now_ms()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO turns(session_id, role, text, kind, task_id, created_at) VALUES(?, ?, ?, ?, ?, ?)",
                (session_id or "default", role or "user", clean_text, kind or "speech", task_id, now),
            )
            row_id = int(cur.lastrowid or 0)
            # Auto-distill an L2 summary block every 10 committed turns in a session
            count_row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM turns WHERE session_id = ?",
                (session_id or "default",),
            ).fetchone()
            total = int(count_row["c"]) if count_row else 0
            if total > 0 and total % 10 == 0:
                recent = self._conn.execute(
                    "SELECT id, role, text FROM turns WHERE session_id = ? ORDER BY id DESC LIMIT 10",
                    (session_id or "default",),
                ).fetchall()
                recent = list(reversed(recent))
                tids = [int(r["id"]) for r in recent]
                first_user = next((str(r["text"]) for r in recent if r["role"] == "user"), "对话片段")
                title = first_user[:48]
                lines = [f"{r['role']}: {str(r['text'])[:100]}" for r in recent]
                self._conn.execute(
                    "INSERT INTO summaries(session_id, title, content, source_turn_ids, created_at) VALUES(?, ?, ?, ?, ?)",
                    (session_id or "default", title, "\n".join(lines)[:1200], json.dumps(tids), now),
                )
            if (role or "user") == "user":
                for pk, pv in extract_profile_facts(clean_text).items():
                    self._conn.execute(
                        "INSERT INTO profile(key, value, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (pk[:64], _sanitize_memory_text(pv, 300), now),
                    )
            self._conn.commit()
            return row_id

    def record_receipt(
        self,
        session_id: str,
        task_id: str,
        goal: str,
        outcome: str,
        summary: str,
    ) -> int:
        now = _now_ms()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO receipts(session_id, task_id, goal, outcome, summary, created_at) VALUES(?, ?, ?, ?, ?, ?)",
                (
                    session_id or "default",
                    task_id,
                    _sanitize_memory_text(goal, 240),
                    (outcome or "completed")[:32],
                    _sanitize_memory_text(summary, 360),
                    now,
                ),
            )
            # Keep receipts bounded to most recent 200 entries
            self._conn.execute(
                "DELETE FROM receipts WHERE id NOT IN (SELECT id FROM receipts ORDER BY id DESC LIMIT 200)"
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def recent_receipts(self, *, limit: int = 8, max_age_s: float = 6 * 3600.0) -> list[dict[str, Any]]:
        cutoff = _now_ms() - int(max(60.0, max_age_s) * 1000)
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, goal, outcome, summary, created_at FROM receipts "
                "WHERE created_at >= ? ORDER BY id DESC LIMIT ?",
                (cutoff, max(1, int(limit))),
            ).fetchall()
        return [
            {
                "taskId": str(r["task_id"]),
                "goal": str(r["goal"]),
                "outcome": str(r["outcome"]),
                "summary": str(r["summary"]),
                "createdAt": int(r["created_at"]),
            }
            for r in reversed(rows)
        ]

    def recent_turns(self, session_id: str | None = None, *, limit: int = 12) -> list[dict[str, Any]]:
        cap = max(1, min(100, int(limit)))
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    "SELECT id, session_id, role, text, kind, task_id, created_at FROM turns "
                    "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, cap),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, session_id, role, text, kind, task_id, created_at FROM turns "
                    "ORDER BY id DESC LIMIT ?",
                    (cap,),
                ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "sessionId": str(r["session_id"]),
                "role": str(r["role"]),
                "text": str(r["text"]),
                "kind": str(r["kind"]),
                "taskId": r["task_id"],
                "createdAt": int(r["created_at"]),
            }
            for r in reversed(rows)
        ]

    def search(self, query: str, *, limit: int = 6) -> list[dict[str, Any]]:
        """Hybrid keyword + character-ngram vector similarity search across summaries, receipts, and turns."""
        q = (query or "").strip()
        if not q:
            return []
        q_low = q.lower()
        q_vec = _tokenize_for_hybrid(q)

        candidates: list[dict[str, Any]] = []
        with self._lock:
            for r in self._conn.execute(
                "SELECT id, session_id, title, content, created_at FROM summaries ORDER BY id DESC LIMIT 120"
            ).fetchall():
                candidates.append(
                    {
                        "source": "summary",
                        "id": int(r["id"]),
                        "title": str(r["title"]),
                        "text": str(r["content"]),
                        "createdAt": int(r["created_at"]),
                    }
                )
            for r in self._conn.execute(
                "SELECT id, task_id, goal, outcome, summary, created_at FROM receipts ORDER BY id DESC LIMIT 120"
            ).fetchall():
                candidates.append(
                    {
                        "source": "receipt",
                        "id": int(r["id"]),
                        "title": f"[{r['outcome']}] {r['goal']}",
                        "text": f"{r['goal']} -> {r['summary']}",
                        "taskId": str(r["task_id"]),
                        "createdAt": int(r["created_at"]),
                    }
                )
            for r in self._conn.execute(
                "SELECT id, role, text, task_id, created_at FROM turns ORDER BY id DESC LIMIT 200"
            ).fetchall():
                candidates.append(
                    {
                        "source": "turn",
                        "id": int(r["id"]),
                        "title": str(r["role"]),
                        "text": str(r["text"]),
                        "taskId": r["task_id"],
                        "createdAt": int(r["created_at"]),
                    }
                )

        scored: list[tuple[float, dict[str, Any]]] = []
        for item in candidates:
            hay = f"{item['title']} {item['text']}".lower()
            kw_bonus = 0.55 if q_low in hay else 0.0
            vec_score = _cosine_similarity(q_vec, _tokenize_for_hybrid(hay))
            score = kw_bonus + vec_score
            if score > 0.05:
                scored.append((score, {**item, "score": round(score, 4)}))
        scored.sort(key=lambda pair: (pair[0], pair[1]["createdAt"]), reverse=True)
        return [item for _, item in scored[: max(1, min(30, int(limit)))]]

    def build_planner_memory_context(
        self,
        query: str = "",
        *,
        limit: int = 6,
        max_chars: int = 1200,
    ) -> str:
        """Build a compact SQLite profile + search + recent-receipt context block for System 2 planner recall."""
        profile = self.get_profile()
        hits = self.search(query, limit=limit) if (query or "").strip() else []
        receipts = self.recent_receipts(limit=4)
        if not profile and not hits and not receipts:
            return ""
        parts: list[str] = []
        if profile:
            prof_str = "; ".join(f"{k}={v}" for k, v in list(profile.items())[:10])
            parts.append(f"User Profile: {prof_str}")
        if hits:
            parts.append(
                "Matched Persistent Memory:\n"
                + "\n".join(f"- [{h['source']}] {h['title']}: {h['text'][:160]}" for h in hits[:limit])
            )
        if receipts:
            parts.append(
                "Recent Task Receipts:\n"
                + "\n".join(f"- [{r['outcome']}] {r['goal']} -> {r['summary'][:120]}" for r in receipts)
            )
        return "\n".join(parts)[: max(240, int(max_chars))]

    def build_handoff_payload(
        self,
        *,
        session_id: str | None = None,
        active_tasks: list[dict[str, Any]] | None = None,
        max_chars: int = 1800,
    ) -> dict[str, Any]:
        """Build a bounded context handoff snapshot for seamless foreground voice session rotation."""
        profile = self.get_profile()
        receipts = self.recent_receipts(limit=6)
        turns = self.recent_turns(session_id=session_id, limit=8)
        with self._lock:
            sum_rows = self._conn.execute(
                "SELECT title, content, created_at FROM summaries ORDER BY id DESC LIMIT 3"
            ).fetchall()
        summaries = [
            {"title": str(r["title"]), "content": str(r["content"]), "createdAt": int(r["created_at"])}
            for r in reversed(sum_rows)
        ]

        sections: list[str] = ["[SESSION HANDOFF CONTEXT — Seamless continuation]"]
        if profile:
            prof_str = "; ".join(f"{k}={v}" for k, v in list(profile.items())[:8])
            sections.append(f"User Profile: {prof_str}")
        if active_tasks:
            task_lines = [
                f"- taskId={t.get('taskId')} ({t.get('status')}): {t.get('goal')} | {t.get('summary')}"
                for t in active_tasks[:4]
            ]
            sections.append("Active Background Tasks (keep taskId stable):\n" + "\n".join(task_lines))
        if receipts:
            rec_lines = [f"- [{r['outcome']}] {r['goal']}: {r['summary'][:90]}" for r in receipts[-4:]]
            sections.append("Recent Completed Receipts:\n" + "\n".join(rec_lines))
        if summaries:
            sum_lines = [f"- {s['title']}: {s['content'].splitlines()[0][:100]}" for s in summaries[-2:]]
            sections.append("Recent L2 Summaries:\n" + "\n".join(sum_lines))
        if turns:
            turn_lines = [f"- {t['role']}: {t['text'][:100]}" for t in turns[-6:]]
            sections.append("Recent Conversation Tail:\n" + "\n".join(turn_lines))

        prompt_block = "\n".join(sections)[: max(400, int(max_chars))]
        return {
            "sessionId": session_id or "default",
            "profile": profile,
            "activeTasks": active_tasks or [],
            "receipts": receipts,
            "summaries": summaries,
            "recentTurns": turns,
            "handoffPrompt": prompt_block,
            "generatedAt": _now_ms(),
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            turns_n = int(self._conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
            sums_n = int(self._conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0])
            recs_n = int(self._conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
            prof_n = int(self._conn.execute("SELECT COUNT(*) FROM profile").fetchone()[0])
        return {
            "dbPath": str(self.db_path),
            "turns": turns_n,
            "summaries": sums_n,
            "receipts": recs_n,
            "profileKeys": prof_n,
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
