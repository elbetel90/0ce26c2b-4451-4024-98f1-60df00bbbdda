"""Delivery-kind normalization shared by the HTTP server and pipeline."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Delivery:
    kind: str
    request_id: str
    virtual_now: str
    payload: dict[str, Any]


def parse_delivery(body: Any) -> Delivery | None:
    if not isinstance(body, dict):
        return None
    kind = body.get("kind")
    request_id = body.get("request_id")
    virtual_now = body.get("virtual_now")
    payload = body.get("payload")
    if not isinstance(kind, str) or not isinstance(request_id, str):
        return None
    if not isinstance(virtual_now, str) or not isinstance(payload, dict):
        return None
    return Delivery(kind, request_id, virtual_now, payload)


def is_known_kind(kind: str) -> bool:
    return kind == "ticket.created" or kind == "webhook" or kind.startswith("schedule.")
