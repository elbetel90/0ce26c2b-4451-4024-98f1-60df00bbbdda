"""Delivery parsing, identity locks and dispatch to the client's business desk."""
from __future__ import annotations

import hashlib
import threading
from typing import Any

from .kinds import Delivery, is_known_kind
from .store import Store


class _LockRegistry:
    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def get(self, key: str):
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())


class Pipeline:
    def __init__(self, world, store: Store, desk=None):
        self.world = world
        self.store = store
        if desk is None:
            from rules.desk import Desk
            desk = Desk(world, store)
        self.desk = desk
        self._locks = _LockRegistry()

    @staticmethod
    def _event_identity(delivery: Delivery) -> str:
        if delivery.kind == "ticket.created":
            # Ticket-level dedupe is also performed by Desk; request ids remain
            # separately journaled so new-request redeliveries can resume safely.
            return "request:" + delivery.request_id
        if delivery.kind == "webhook":
            data = delivery.payload.get("data") if isinstance(delivery.payload.get("data"), dict) else {}
            event_type = delivery.payload.get("type")
            ident = data.get("approval_id") if event_type == "approval.decided" else data.get("refund_id")
            if ident:
                return str(event_type) + ":" + str(ident)
        if delivery.kind.startswith("schedule."):
            job = delivery.payload.get("job") or delivery.kind.split(".", 1)[1]
            week = delivery.payload.get("week") or delivery.virtual_now[:10]
            return "schedule:" + str(job) + ":" + str(week)
        return "request:" + delivery.request_id

    def handle(self, delivery: Delivery) -> dict[str, str]:
        if not is_known_kind(delivery.kind):
            return {"status": "rejected", "summary": "unknown kind"}
        event_key = self._event_identity(delivery)
        lock = self._locks.get(event_key)
        with lock:
            already = self.store.seen_event(event_key, delivery.kind, delivery.payload)
            if already:
                state = self.store.event_state(event_key)
                if state == "done":
                    return {"status": "handled", "summary": "already handled"}
            try:
                if delivery.kind == "ticket.created":
                    answer = self.desk.ticket(delivery)
                elif delivery.kind == "webhook":
                    answer = self.desk.webhook(delivery)
                else:
                    answer = self.desk.schedule(delivery)
                status = answer.get("status", "handled")
                summary = answer.get("summary", status)
                if status != "deferred":
                    self.store.update_event(event_key, "done")
                return {"status": status, "summary": str(summary)[:1000]}
            except Exception as exc:
                # The server may return deferred and keep retrying this exact work.
                self.store.update_event(event_key, "deferred")
                return {"status": "deferred", "summary": "work continues after %s" % type(exc).__name__}
