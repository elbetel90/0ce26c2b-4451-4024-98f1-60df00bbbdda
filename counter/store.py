"""Small durable SQLite journal for deliveries, cases, approvals and effects."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class Store:
    def __init__(self, path: str | None = None):
        self.path = path or ":memory:"
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS effects (
                    idempotency_key TEXT PRIMARY KEY,
                    amount_cents INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    result TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                    state TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cases (
                    ticket_id TEXT PRIMARY KEY, order_id TEXT, customer_id TEXT,
                    claim_key TEXT, intent TEXT, status TEXT NOT NULL,
                    pending_reason TEXT, merged_into TEXT, reply TEXT, data TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS cases_claim_idx ON cases(claim_key, created_at);
                CREATE TABLE IF NOT EXISTS claims (
                    claim_key TEXT PRIMARY KEY, order_id TEXT NOT NULL, ticket_id TEXT NOT NULL,
                    state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS actions (
                    action_key TEXT PRIMARY KEY, ticket_id TEXT, kind TEXT NOT NULL,
                    tool_name TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    canonical_args TEXT NOT NULL, result TEXT, state TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    ticket_id TEXT PRIMARY KEY, order_id TEXT, ids TEXT NOT NULL,
                    amount INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
                    state TEXT NOT NULL, data TEXT NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reports (
                    week TEXT PRIMARY KEY, state TEXT NOT NULL, result TEXT,
                    updated_at REAL NOT NULL
                );
            """)
            self._db.commit()

    def close(self):
        with self._lock:
            self._db.close()

    def add_effect(self, idempotency_key: str, amount_cents: int, action: str, result: Any):
        now = time.time()
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO effects VALUES (?, ?, ?, ?, ?)",
                (idempotency_key, int(amount_cents), action, _json(result), now),
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            return self._effect_row(row)

    def effect(self, idempotency_key: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            return self._effect_row(row) if row else None

    @staticmethod
    def _effect_row(row):
        if not row:
            return None
        return {"idempotency_key": row["idempotency_key"], "amount_cents": row["amount_cents"],
                "action": row["action"], "result": json.loads(row["result"]), "created_at": row["created_at"]}

    def seen_event(self, event_key: str, kind: str, payload: Any) -> bool:
        """Return True if this identity already exists; otherwise record it."""
        with self._lock:
            cur = self._db.execute("INSERT OR IGNORE INTO events VALUES (?, ?, ?, 'seen', ?)",
                                   (event_key, kind, _json(payload), time.time()))
            self._db.commit()
            return cur.rowcount == 0

    def update_event(self, event_key: str, state: str):
        with self._lock:
            self._db.execute("UPDATE events SET state=? WHERE event_key=?", (state, event_key))
            self._db.commit()

    def event_state(self, event_key: str):
        with self._lock:
            row = self._db.execute("SELECT state FROM events WHERE event_key=?", (event_key,)).fetchone()
            return row["state"] if row else None

    def upsert_case(self, ticket_id: str, **fields):
        allowed = {"order_id", "customer_id", "claim_key", "intent", "status", "pending_reason",
                   "merged_into", "reply", "data"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        now = time.time()
        with self._lock:
            old = self._db.execute("SELECT * FROM cases WHERE ticket_id=?", (ticket_id,)).fetchone()
            values = {k: old[k] for k in allowed} if old else {k: None for k in allowed}
            if old:
                try:
                    values["data"] = json.loads(old["data"] or "{}")
                except (ValueError, TypeError):
                    values["data"] = {}
            values.update(updates)
            values["status"] = values.get("status") or "open"
            values["data"] = _json(values["data"] if isinstance(values["data"], (dict, list)) else {})
            self._db.execute("""INSERT INTO cases(ticket_id,order_id,customer_id,claim_key,intent,status,
                pending_reason,merged_into,reply,data,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ticket_id) DO UPDATE SET order_id=excluded.order_id,
                customer_id=excluded.customer_id,claim_key=excluded.claim_key,intent=excluded.intent,
                status=excluded.status,pending_reason=excluded.pending_reason,merged_into=excluded.merged_into,
                reply=excluded.reply,data=excluded.data,updated_at=excluded.updated_at""",
                (ticket_id, values.get("order_id"), values.get("customer_id"), values.get("claim_key"),
                 values.get("intent"), values.get("status"), values.get("pending_reason"),
                 values.get("merged_into"), values.get("reply"), values.get("data"),
                 old["created_at"] if old else now, now))
            self._db.commit()
            return self.case(ticket_id)

    def case(self, ticket_id: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM cases WHERE ticket_id=?", (ticket_id,)).fetchone()
            return self._case_row(row) if row else None

    def case_by_claim(self, claim_key: str, exclude_ticket: str | None = None):
        with self._lock:
            query = "SELECT * FROM cases WHERE claim_key=? AND status!='closed'"
            args: list[Any] = [claim_key]
            if exclude_ticket:
                query += " AND ticket_id!=?"
                args.append(exclude_ticket)
            query += " ORDER BY created_at LIMIT 1"
            row = self._db.execute(query, args).fetchone()
            return self._case_row(row) if row else None

    def record_claim(self, claim_key: str, order_id: str, ticket_id: str, state: str = "decided"):
        with self._lock:
            self._db.execute("""INSERT INTO claims VALUES(?,?,?,?,?,?) ON CONFLICT(claim_key)
                DO UPDATE SET state=excluded.state,updated_at=excluded.updated_at""",
                (claim_key, order_id, ticket_id, state, time.time(), time.time()))
            self._db.commit()

    def claim(self, claim_key: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM claims WHERE claim_key=?", (claim_key,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _case_row(row):
        value = dict(row)
        value["data"] = json.loads(value["data"] or "{}")
        return value

    def record_action(self, action_key: str, ticket_id: str | None, kind: str, tool_name: str,
                      idempotency_key: str, args: Any, result: Any = None, state: str = "prepared"):
        now = time.time()
        with self._lock:
            self._db.execute("""INSERT INTO actions VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(action_key) DO UPDATE SET result=COALESCE(excluded.result,actions.result),
                state=excluded.state,updated_at=excluded.updated_at""",
                (action_key, ticket_id, kind, tool_name, idempotency_key, _json(args),
                 _json(result) if result is not None else None, state, now, now))
            self._db.commit()
            return self.action(action_key)

    def action(self, action_key: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM actions WHERE action_key=?", (action_key,)).fetchone()
            if not row:
                return None
            value = dict(row)
            value["canonical_args"] = json.loads(value["canonical_args"])
            value["result"] = json.loads(value["result"]) if value["result"] else None
            return value

    def actions_for_week(self, week: str):
        # Business actions carry their week and delivery weekday in canonical_args.
        with self._lock:
            rows = self._db.execute("SELECT * FROM actions WHERE state='done'").fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["canonical_args"] = json.loads(item["canonical_args"])
                item["result"] = json.loads(item["result"]) if item["result"] else None
            except (ValueError, TypeError):
                continue
            if item["canonical_args"].get("week") == week and item["kind"] in ("skip", "pause", "swap"):
                out.append(item)
        return out

    def save_approval(self, ticket_id: str, order_id: str, ids: list[str], amount: int,
                      action: str, reason: str, data: Any = None, state: str = "pending"):
        with self._lock:
            self._db.execute("""INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ticket_id) DO UPDATE SET order_id=excluded.order_id,ids=excluded.ids,
                amount=excluded.amount,action=excluded.action,reason=excluded.reason,state=excluded.state,
                data=excluded.data,updated_at=excluded.updated_at""",
                (ticket_id, order_id, _json(sorted(set(ids))), int(amount), action, reason,
                 state, _json(data or {}), time.time()))
            self._db.commit()
            return self.approval_for_ticket(ticket_id)

    def approval_for_ticket(self, ticket_id: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM approvals WHERE ticket_id=?", (ticket_id,)).fetchone()
            return self._approval_row(row) if row else None

    def find_approval(self, approval_id: str | None = None, text: str = ""):
        with self._lock:
            rows = self._db.execute("SELECT * FROM approvals WHERE state='pending'").fetchall()
        for row in rows:
            item = self._approval_row(row)
            if approval_id and approval_id in item["ids"]:
                return item
            if item["ticket_id"] and item["ticket_id"] in text:
                return item
        return None

    @staticmethod
    def _approval_row(row):
        if not row:
            return None
        value = dict(row)
        value["ids"] = json.loads(value["ids"])
        value["data"] = json.loads(value["data"])
        return value

    def set_approval_state(self, ticket_id: str, state: str):
        with self._lock:
            self._db.execute("UPDATE approvals SET state=?,updated_at=? WHERE ticket_id=?",
                             (state, time.time(), ticket_id))
            self._db.commit()

    def report_state(self, week: str, state: str, result: Any = None):
        with self._lock:
            self._db.execute("""INSERT INTO reports VALUES(?,?,?,?) ON CONFLICT(week)
                DO UPDATE SET state=excluded.state,result=excluded.result,updated_at=excluded.updated_at""",
                (week, state, _json(result) if result is not None else None, time.time()))
            self._db.commit()

    def report(self, week: str):
        with self._lock:
            row = self._db.execute("SELECT * FROM reports WHERE week=?", (week,)).fetchone()
            if not row:
                return None
            value = dict(row)
            value["result"] = json.loads(value["result"]) if value["result"] else None
            return value
