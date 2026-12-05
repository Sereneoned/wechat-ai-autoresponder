"""Thread-safe SQLite persistence for rate-limit history, drafts, mutes, cursors, and audit logs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


def text_fingerprint(chat_id: str, text: str) -> str:
    norm = " ".join((text or "").strip().split())
    return hashlib.sha256(f"{chat_id}::{norm}".encode("utf-8")).hexdigest()[:24]


class StateStore:
    """Persistent state store so restarts preserve rate limits, mutes, drafts, and cursors."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS sent_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    chat_title TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    reply_preview TEXT NOT NULL,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    sent_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sent_events_time ON sent_events(sent_at);
                CREATE INDEX IF NOT EXISTS idx_sent_events_chat ON sent_events(chat_id, sent_at);
                CREATE INDEX IF NOT EXISTS idx_sent_events_hash ON sent_events(text_hash, sent_at);

                CREATE TABLE IF NOT EXISTS bot_echo_hashes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    matched_local_id INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_bot_echo_lookup ON bot_echo_hashes(chat_id, text_hash, sent_at);

                CREATE TABLE IF NOT EXISTS chat_mutes (
                    chat_id TEXT PRIMARY KEY,
                    chat_title TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    muted_until REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    chat_title TEXT NOT NULL,
                    is_group INTEGER NOT NULL DEFAULT 0,
                    incoming_text TEXT NOT NULL,
                    reply_text TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    delay_plan_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status, created_at DESC);

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    chat_id TEXT NOT NULL DEFAULT '',
                    chat_title TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_logs(created_at DESC);

                CREATE TABLE IF NOT EXISTS chat_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_turns_chat ON chat_turns(chat_id, id DESC);

                CREATE TABLE IF NOT EXISTS kv_state (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()
            # Backward-compatible schema migration for existing state.db files
            cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(bot_echo_hashes)").fetchall()
            }
            if "consumed" not in cols:
                self._conn.execute(
                    "ALTER TABLE bot_echo_hashes ADD COLUMN consumed INTEGER NOT NULL DEFAULT 0"
                )
            if "matched_local_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE bot_echo_hashes ADD COLUMN matched_local_id INTEGER NOT NULL DEFAULT 0"
                )
            if "expires_at" not in cols:
                self._conn.execute(
                    "ALTER TABLE bot_echo_hashes ADD COLUMN expires_at REAL NOT NULL DEFAULT 0"
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- KV & Cursors ----

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT v FROM kv_state WHERE k=?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["v"])
            except json.JSONDecodeError:
                return row["v"]

    def set_kv(self, key: str, value: Any) -> None:
        now = time.time()
        raw = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (k, v, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at
                """,
                (key, raw, now),
            )
            self._conn.commit()

    # ---- Sent Events (Rate-limit & Self-Message Fingerprint) ----

    def preregister_bot_echo(
        self,
        chat_id: str,
        reply_text: str,
        *,
        segments: list[str] | None = None,
        sent_at: float | None = None,
        ttl_sec: float = 45.0,
    ) -> list[tuple[int, str]]:
        """Pre-register single-use bot echo tokens BEFORE desktop send starts (one token per expected bubble)."""
        ts = sent_at if sent_at is not None else time.time()
        expires = ts + max(5.0, ttl_sec)
        if segments:
            echo_candidates = [seg for seg in segments if seg and seg.strip()]
        else:
            echo_candidates = [reply_text] if (reply_text and reply_text.strip()) else []
        inserted: list[tuple[int, str]] = []
        with self._lock:
            for txt in echo_candidates:
                eh = text_fingerprint(chat_id, txt)
                cur = self._conn.execute(
                    """
                    INSERT INTO bot_echo_hashes (chat_id, text_hash, sent_at, consumed, matched_local_id, expires_at)
                    VALUES (?, ?, ?, 0, 0, ?)
                    """,
                    (chat_id, eh, ts, expires),
                )
                inserted.append((int(cur.lastrowid), eh))
            self._conn.execute(
                "DELETE FROM bot_echo_hashes WHERE sent_at < ?",
                (ts - 86400.0,),
            )
            self._conn.commit()
        return inserted

    def refresh_bot_echo_ids(
        self, row_ids: list[int], *, sent_at: float | None = None, ttl_sec: float = 35.0
    ) -> None:
        if not row_ids:
            return
        ts = sent_at if sent_at is not None else time.time()
        expires = ts + max(5.0, ttl_sec)
        placeholders = ",".join("?" for _ in row_ids)
        with self._lock:
            self._conn.execute(
                f"UPDATE bot_echo_hashes SET sent_at = ?, expires_at = ? WHERE id IN ({placeholders})",
                [ts, expires, *row_ids],
            )
            self._conn.commit()

    def bind_bot_echo_local_id(
        self,
        chat_id: str,
        text: str,
        local_id: int,
        *,
        row_id: int | None = None,
        sent_at: float | None = None,
    ) -> bool:
        """Bind a post-send DB-confirmed WeChat local_id directly to a bot echo token (exact identity matching)."""
        if local_id <= 0:
            return False
        ts = sent_at if sent_at is not None else time.time()
        h = text_fingerprint(chat_id, text)
        with self._lock:
            target_id = row_id
            if target_id is None:
                row = self._conn.execute(
                    """
                    SELECT id FROM bot_echo_hashes
                    WHERE chat_id=? AND text_hash=? AND consumed=0
                    ORDER BY id DESC LIMIT 1
                    """,
                    (chat_id, h),
                ).fetchone()
                target_id = int(row["id"]) if row is not None else None
            if target_id is not None:
                self._conn.execute(
                    "UPDATE bot_echo_hashes SET consumed=1, matched_local_id=?, sent_at=? WHERE id=?",
                    (int(local_id), ts, int(target_id)),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO bot_echo_hashes (chat_id, text_hash, sent_at, consumed, matched_local_id, expires_at)
                    VALUES (?, ?, ?, 1, ?, ?)
                    """,
                    (chat_id, h, ts, int(local_id), ts + 180.0),
                )
            self._conn.commit()
            return True

    def clear_unconsumed_bot_echo(self, chat_id: str, text: str) -> int:
        """Remove unconsumed echo tokens for a message verified NOT sent (prevents swallowing future human text)."""
        h = text_fingerprint(chat_id, text)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM bot_echo_hashes WHERE chat_id=? AND text_hash=? AND consumed=0",
                (chat_id, h),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def remove_bot_echo_ids(self, row_ids: list[int]) -> None:
        if not row_ids:
            return
        placeholders = ",".join("?" for _ in row_ids)
        with self._lock:
            self._conn.execute(
                f"DELETE FROM bot_echo_hashes WHERE id IN ({placeholders})",
                row_ids,
            )
            self._conn.commit()

    def record_sent(
        self,
        chat_id: str,
        chat_title: str,
        reply_text: str,
        *,
        dry_run: bool = False,
        sent_at: float | None = None,
        segments: list[str] | None = None,
        record_echo: bool = True,
    ) -> None:
        ts = sent_at if sent_at is not None else time.time()
        h = text_fingerprint(chat_id, reply_text)
        if segments:
            echo_candidates = [seg for seg in segments if seg and seg.strip()]
        else:
            echo_candidates = [reply_text] if (reply_text and reply_text.strip()) else []
        echo_hashes = [text_fingerprint(chat_id, txt) for txt in echo_candidates]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sent_events (chat_id, chat_title, text_hash, reply_preview, dry_run, sent_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (chat_id, chat_title, h, reply_text[:160], 1 if dry_run else 0, ts),
            )
            if not dry_run and record_echo:
                self._conn.executemany(
                    """
                    INSERT INTO bot_echo_hashes (chat_id, text_hash, sent_at, consumed, matched_local_id, expires_at)
                    VALUES (?, ?, ?, 0, 0, ?)
                    """,
                    [(chat_id, eh, ts, ts + 35.0) for eh in echo_hashes],
                )
                self._conn.execute(
                    "DELETE FROM bot_echo_hashes WHERE sent_at < ?",
                    (ts - 86400.0,),
                )
            self._conn.commit()

    def consume_bot_echo(
        self,
        chat_id: str,
        text: str,
        *,
        local_id: int = 0,
        within_sec: float = 35.0,
        now: float | None = None,
    ) -> bool:
        """Strictly match & consume ONE bot echo (by confirmed local_id first, else single-use short-TTL token)."""
        t = now if now is not None else time.time()
        h = text_fingerprint(chat_id, text)
        cutoff = t - within_sec
        with self._lock:
            if local_id > 0:
                bound = self._conn.execute(
                    """
                    SELECT id FROM bot_echo_hashes
                    WHERE chat_id=? AND matched_local_id=?
                    LIMIT 1
                    """,
                    (chat_id, int(local_id)),
                ).fetchone()
                if bound is not None:
                    return True

            row = self._conn.execute(
                """
                SELECT id FROM bot_echo_hashes
                WHERE chat_id=? AND text_hash=? AND consumed=0
                  AND sent_at >= ? AND (expires_at = 0 OR expires_at >= ?)
                ORDER BY id ASC LIMIT 1
                """,
                (chat_id, h, cutoff, t),
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    "UPDATE bot_echo_hashes SET consumed=1, matched_local_id=? WHERE id=?",
                    (int(local_id) if local_id > 0 else 0, int(row["id"])),
                )
                self._conn.commit()
                return True
            return False

    def is_recent_bot_message(
        self, chat_id: str, text: str, *, within_sec: float = 35.0, now: float | None = None
    ) -> bool:
        """Non-consuming read-only check whether text matches a recent bot echo record."""
        t = now if now is not None else time.time()
        h = text_fingerprint(chat_id, text)
        cutoff = t - within_sec
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM bot_echo_hashes
                WHERE chat_id=? AND text_hash=? AND sent_at >= ?
                  AND (expires_at = 0 OR expires_at >= ?)
                LIMIT 1
                """,
                (chat_id, h, cutoff, t),
            ).fetchone()
            return row is not None

    def count_sent_since(
        self,
        since_ts: float,
        *,
        chat_id: str | None = None,
        include_dry_run: bool = True,
        dry_run_only: bool = False,
    ) -> int:
        clauses = ["sent_at >= ?"]
        params: list[Any] = [since_ts]
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if dry_run_only:
            clauses.append("dry_run = 1")
        elif not include_dry_run:
            clauses.append("dry_run = 0")
        sql = f"SELECT COUNT(*) AS c FROM sent_events WHERE {' AND '.join(clauses)}"
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return int(row["c"]) if row else 0

    def last_sent_at(
        self,
        chat_id: str | None = None,
        *,
        include_dry_run: bool = True,
        dry_run_only: bool = False,
    ) -> float | None:
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if dry_run_only:
            clauses.append("dry_run = 1")
        elif not include_dry_run:
            clauses.append("dry_run = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT MAX(sent_at) AS mx FROM sent_events {where}"
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return float(row["mx"]) if row and row["mx"] is not None else None

    def recent_sent_events(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, chat_id, chat_title, reply_preview, dry_run, sent_at
                FROM sent_events ORDER BY sent_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---- Mutes (Human Takeover / Ping-Pong / Cooldown Lock) ----

    def set_mute(
        self,
        chat_id: str,
        chat_title: str,
        reason: str,
        duration_sec: float,
        *,
        now: float | None = None,
    ) -> float:
        t = now if now is not None else time.time()
        until = t + max(1.0, duration_sec)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO chat_mutes (chat_id, chat_title, reason, muted_until, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_title=excluded.chat_title,
                    reason=excluded.reason,
                    muted_until=MAX(chat_mutes.muted_until, excluded.muted_until),
                    updated_at=excluded.updated_at
                """,
                (chat_id, chat_title, reason, until, t),
            )
            self._conn.commit()
        return until

    def clear_mute(self, chat_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM chat_mutes WHERE chat_id=?", (chat_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def get_active_mute(self, chat_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        t = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id, chat_title, reason, muted_until, updated_at FROM chat_mutes WHERE chat_id=? AND muted_until > ?",
                (chat_id, t),
            ).fetchone()
            return dict(row) if row else None

    def list_active_mutes(self, *, now: float | None = None) -> list[dict[str, Any]]:
        t = now if now is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT chat_id, chat_title, reason, muted_until, updated_at
                FROM chat_mutes WHERE muted_until > ? ORDER BY muted_until DESC
                """,
                (t,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---- Drafts ----

    def create_draft(
        self,
        chat_id: str,
        chat_title: str,
        is_group: bool,
        incoming_text: str,
        reply_text: str,
        reason: str,
        delay_plan: dict[str, Any],
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO drafts (
                    chat_id, chat_title, is_group, incoming_text, reply_text,
                    reason, status, delay_plan_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    chat_id,
                    chat_title,
                    1 if is_group else 0,
                    incoming_text,
                    reply_text,
                    reason,
                    json.dumps(delay_plan, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            draft_id = int(cur.lastrowid)
        return self.get_draft(draft_id)  # type: ignore[return-value]

    def get_draft(self, draft_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if not row:
                return None
            return self._row_to_draft(row)

    def list_drafts(self, status: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM drafts WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM drafts ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_draft(r) for r in rows]

    def update_draft(
        self,
        draft_id: int,
        *,
        status: str | None = None,
        reply_text: str | None = None,
        reason: str | None = None,
        delay_plan: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if reply_text is not None:
            sets.append("reply_text = ?")
            params.append(reply_text)
        if reason is not None:
            sets.append("reason = ?")
            params.append(reason)
        if delay_plan is not None:
            sets.append("delay_plan_json = ?")
            params.append(json.dumps(delay_plan, ensure_ascii=False))
        params.append(draft_id)
        with self._lock:
            self._conn.execute(f"UPDATE drafts SET {', '.join(sets)} WHERE id=?", params)
            self._conn.commit()
        return self.get_draft(draft_id)

    def requeue_stale_approved_drafts(self, reason: str = "上次运行中断未发出，已自动退回待审箱") -> int:
        """Roll any orphaned 'approved' drafts back to 'pending' (e.g. after restart)."""
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE drafts SET status = 'pending', reason = ?, updated_at = ? WHERE status = 'approved'",
                (reason, now),
            )
            self._conn.commit()
            return int(cur.rowcount)

    @staticmethod
    def _row_to_draft(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_group"] = bool(d["is_group"])
        try:
            d["delay_plan"] = json.loads(d.pop("delay_plan_json", "{}") or "{}")
        except json.JSONDecodeError:
            d["delay_plan"] = {}
        return d

    # ---- Conversation History ----

    def append_turn(self, chat_id: str, role: str, content: str, sender: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO chat_turns (chat_id, role, sender, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (chat_id, role, sender, content, time.time()),
            )
            # Keep last 60 turns per chat
            self._conn.execute(
                """
                DELETE FROM chat_turns WHERE chat_id=? AND id NOT IN (
                    SELECT id FROM chat_turns WHERE chat_id=? ORDER BY id DESC LIMIT 60
                )
                """,
                (chat_id, chat_id),
            )
            self._conn.commit()

    def get_recent_turns(self, chat_id: str, limit: int = 10) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, sender, content FROM chat_turns
                WHERE chat_id=? ORDER BY id DESC LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
        turns = [dict(r) for r in reversed(rows)]
        return turns

    # ---- Audit Logs ----

    def log(
        self,
        level: str,
        category: str,
        message: str,
        *,
        chat_id: str = "",
        chat_title: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        meta_obj = meta or {}
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO audit_logs (level, category, chat_id, chat_title, message, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (level, category, chat_id, chat_title, message, json.dumps(meta_obj, ensure_ascii=False), now),
            )
            self._conn.commit()
            lid = int(cur.lastrowid)
            if lid % 200 == 0:
                self._conn.execute(
                    "DELETE FROM audit_logs WHERE id <= ?",
                    (max(0, lid - 5000),),
                )
                self._conn.commit()
        return {
            "id": lid,
            "level": level,
            "category": category,
            "chat_id": chat_id,
            "chat_title": chat_title,
            "message": message,
            "meta": meta_obj,
            "created_at": now,
        }

    def list_logs(self, limit: int = 80, category: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if category:
                rows = self._conn.execute(
                    "SELECT * FROM audit_logs WHERE category=? ORDER BY id DESC LIMIT ?",
                    (category, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            except json.JSONDecodeError:
                d["meta"] = {}
            out.append(d)
        return out
