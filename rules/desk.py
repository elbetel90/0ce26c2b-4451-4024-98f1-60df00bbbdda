"""Larkspur Pantry business workflow. All service I/O is mediated by the counter client."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from counter.world import ToolError
from . import policy
from .amounts import (close_to_whole_order, format_money, item_amount_from_record,
                      stated_claim_amount, whole_order_not_arrived)
from .classify import (claim_item_key, classify_text, non_instruction_sentences,
                       parse_explicit_address, parse_meal_name, photo_evidence,
                       visible_customer_text)
from .replies import (approval_rejected, completed_action, handoff, money_completed,
                      pending, rejected_final_sale, rejected_old_claim,
                      signed, waiting_for_approval, waiting_for_photo,
                      waiting_for_price)
from .timebox import (iso_week, last_completed_week, parse_customer_week,
                      get_timezone, parse_virtual_now, resolve_target_box)


_ROOT = Path(__file__).resolve().parents[1]
try:
    _MOLD = json.loads((_ROOT / "mold.json").read_text(encoding="utf-8"))
    _TOOLS = {tool["name"]: tool for tool in _MOLD["services"]["tools"]}
    _SAMPLES = _MOLD["services"].get("samples", {})
except (OSError, ValueError, KeyError, TypeError):
    _TOOLS, _SAMPLES = {}, {}


def _identifier(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("id", "customer_id", "order_id", "ticket_id"):
            result = value.get(key)
            if isinstance(result, str) and result.strip():
                return result.strip()
    return None


def _record(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    nested = value.get(name)
    if isinstance(nested, dict):
        return nested
    # Some service responses wrap a singular object under a generic "record".
    nested = value.get("record")
    if isinstance(nested, dict):
        return nested
    return value


def _get(record: dict[str, Any], *keys: str):
    for key in keys:
        if key in record:
            return record[key]
    return None


def _is_refusal(value: Any) -> bool:
    return isinstance(value, dict) and value.get("refused") is True


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= 200


def _stable_key(identity: str, action: str) -> str:
    # The key is based on stable ticket/action identity, never on amount.
    return hashlib.sha256((identity + "\0" + action).encode("utf-8")).hexdigest()[:48]


def _instant(value: Any):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=get_timezone(policy.KITCHEN_TIME_ZONE))
    return parsed


def _after_change_order(ticket: dict[str, Any], response: dict[str, Any], delivery):
    """C2 applies to tickets opened at/after changed_at, not to older tickets."""
    opened = None
    for source in (ticket, response):
        if not isinstance(source, dict):
            continue
        for key in ("created_at", "opened_at", "created", "opened", "created_time", "received_at"):
            opened = _instant(_get(source, key))
            if opened is not None:
                break
        if opened is not None:
            break
    if opened is None:
        opened = _instant(delivery.virtual_now)
    changed_at = _instant(policy.CHANGE_ORDER_AT)
    if opened is None or changed_at is None:
        return True
    return opened >= changed_at


def _cutoffs_for_ticket(cutoffs: dict[str, Any], after_change: bool) -> dict[str, Any]:
    result = dict(cutoffs)
    result["thu"] = policy.CHANGED_THURSDAY_CUTOFF if after_change else policy.EARLIER_THURSDAY_CUTOFF
    return result


def _id_values(value: Any) -> list[str]:
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for key, child in node.items():
                if isinstance(child, str) and re.search(r"(?:^id$|_id$|id$|^ref$|ref$|reference$)", str(key), re.I):
                    if child.strip():
                        found.add(child.strip())
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return sorted(found)


class Desk:
    def __init__(self, world, store):
        self.world = world
        self.store = store
        self._locks_guard = threading.Lock()
        self._ticket_locks: dict[str, threading.RLock] = {}
        self._claim_locks: dict[str, threading.RLock] = {}

    def _lock(self, group: str, identity: str):
        mapping = self._ticket_locks if group == "ticket" else self._claim_locks
        with self._locks_guard:
            return mapping.setdefault(identity, threading.RLock())

    def _validate(self, tool: str, args: dict[str, Any]):
        spec = _TOOLS.get(tool)
        if spec is None:
            raise ValueError("operation is not in mold.json: " + tool)
        schema = spec["input_schema"]
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if set(args) != set(props):
            raise ValueError("wrong arguments for %s: expected %s" % (tool, sorted(props)))
        missing = set(required) - set(args)
        if missing:
            raise ValueError("missing arguments for %s: %s" % (tool, sorted(missing)))
        for key, value in args.items():
            rule = props[key]
            typ = rule.get("type")
            if typ == "string":
                if not isinstance(value, str):
                    raise ValueError("%s.%s must be a string" % (tool, key))
                if len(value) < rule.get("minLength", 0) or len(value) > rule.get("maxLength", 10**9):
                    raise ValueError("%s.%s has invalid length" % (tool, key))
                if "enum" in rule and value not in rule["enum"]:
                    raise ValueError("%s.%s has invalid value" % (tool, key))
            elif typ == "integer":
                if not isinstance(value, int) or isinstance(value, bool) or value < rule.get("minimum", -10**30):
                    raise ValueError("%s.%s must be an allowed integer" % (tool, key))

    def _read(self, tool: str, args: dict[str, Any]):
        self._validate(tool, args)
        attempt = 0
        while True:
            try:
                result = self.world.call(tool, args)
                if isinstance(result, dict) and result.get("error") == "service_unavailable":
                    raise ToolError("service_unavailable", 503)
                return result
            except ToolError as exc:
                transient = exc.status == 503 or exc.status in (408, 429) or exc.status >= 500
                if not transient:
                    raise
                if exc.status != 503 and attempt + 1 >= policy.OTHER_TOOL_MAX_ATTEMPTS:
                    raise
                time.sleep(min(policy.RETRY_INITIAL_SECONDS * (2 ** min(attempt, 10)), 30.0))
                attempt += 1

    def _mutate(self, ticket_id: str, action: str, tool: str, args: dict[str, Any],
                audit: dict[str, Any] | None = None):
        idem = _stable_key(ticket_id, action)
        full_args = dict(args)
        full_args["idempotency_key"] = idem
        self._validate(tool, full_args)
        action_key = _stable_key(ticket_id, "action:" + action)
        old = self.store.action(action_key)
        if old and old.get("state") == "done":
            return True, old.get("result")
        if old and old.get("state") == "refused":
            return False, old.get("result") or {"refused": True, "error": "previous_refusal"}
        audit_args = dict(full_args)
        if audit:
            audit_args.update(audit)
        self.store.record_action(action_key, ticket_id, action, tool, idem, audit_args, state="prepared")
        payment_call = tool in ("payments_refund", "payments_issue_credit")
        max_attempts = policy.PAYMENT_MAX_ATTEMPTS if payment_call else policy.OTHER_TOOL_MAX_ATTEMPTS
        last_exc = None
        attempt = 0
        while True:
            try:
                result = self.world.call(tool, full_args)
                if isinstance(result, dict) and result.get("error") == "service_unavailable":
                    raise ToolError("service_unavailable", 503)
                if _is_refusal(result):
                    self.store.record_action(action_key, ticket_id, action, tool, idem, audit_args,
                                             result, "refused")
                    return False, result
                self.store.record_action(action_key, ticket_id, action, tool, idem, audit_args,
                                         result, "done")
                return True, result
            except ToolError as exc:
                last_exc = exc
                transient = exc.status == 503 or exc.status in (408, 429) or exc.status >= 500
                if not transient:
                    break
                if payment_call and attempt + 1 >= max_attempts:
                    break
                if not payment_call and exc.status != 503 and attempt + 1 >= max_attempts:
                    break
                time.sleep(min(policy.RETRY_INITIAL_SECONDS * (2 ** min(attempt, 10)), 30.0))
                attempt += 1
        failure = {"refused": True, "error": "service_unavailable" if last_exc and last_exc.status == 503 else "tool_failure"}
        self.store.record_action(action_key, ticket_id, action, tool, idem, audit_args,
                                 failure, "failed")
        return False, failure

    def _post_chat(self, ticket_id: str | None, action: str, text: str):
        text = text[:2000]
        target = ticket_id or "world-event"
        return self._mutate(target, "chat:" + action, "teamchat_post", {
            "channel": policy.APPROVAL_CHANNEL,
            "text": text,
        })

    def _reply(self, ticket_id: str, action: str, text: str):
        return self._mutate(ticket_id, "reply:" + action, "helpdesk_reply", {"ticket_id": ticket_id, "text": text[:2000]})

    def _status(self, ticket_id: str, status: str):
        return self._mutate(ticket_id, "status:" + status, "helpdesk_set_status", {
            "ticket_id": ticket_id, "status": status,
        })

    def _finish(self, ticket_id: str, text: str, status: str, reply_action: str = "final") -> bool:
        ok, result = self._reply(ticket_id, reply_action, text)
        if not ok and isinstance(result, dict) and result.get("error") == "ticket_merged":
            return False
        status_ok, _ = self._status(ticket_id, status if ok else "pending")
        return bool(ok and status_ok)

    def _handoff(self, ticket_id: str, order_id: str | None, customer: str | None,
                 message: str, rule: str, tag: str = "person", notify: bool = True):
        ticket_text = "Ticket %s; order %s; customer %s. %s Rule: %s." % (
            ticket_id, order_id or "unknown", customer or "unknown", message, rule)
        self._post_chat(ticket_id, "handoff:" + tag, ticket_text)
        reply = handoff(message, rule)
        if notify:
            self._finish(ticket_id, reply, "pending", "handoff:" + tag)
        self.store.upsert_case(ticket_id, order_id=order_id, customer_id=customer,
                               status="pending", pending_reason=rule, reply=reply if notify else None)
        return {"status": "handled", "summary": "ticket pending and referred to accounts/person"}

    def _load_cutoffs(self):
        try:
            value = self._read("kitchen_get_cutoffs", {})
            if not _is_refusal(value) and isinstance(value, dict) and isinstance(value.get("cutoffs"), dict):
                result = dict(value["cutoffs"])
                if isinstance(value.get("tz"), str):
                    result["tz"] = value["tz"]
                return result, False
        except (ToolError, ValueError):
            pass
        # U16 explicitly provides the safe read-tool sample fallback.
        return dict(policy.SAMPLE_CUTOFFS, tz=policy.KITCHEN_TIME_ZONE), True

    def _policy_page(self, title: str) -> dict[str, Any] | None:
        try:
            listing = self._read("policy_list", {})
            if _is_refusal(listing):
                raise ToolError("policy_list refused", 502)
            pages = listing.get("pages", []) if isinstance(listing, dict) else []
            page_id = next((p.get("id") for p in pages if isinstance(p, dict) and p.get("title") == title), None)
            if not isinstance(page_id, str):
                return None
            result = self._read("policy_read", {"page_id": page_id})
            page = result.get("page") if isinstance(result, dict) else None
            return page if isinstance(page, dict) else None
        except (ToolError, ValueError):
            # Read-only results sampled on the practice copy; use only their exact
            # ids and values when the live read is unavailable.
            for sample in _SAMPLES.get("policy_list", []):
                result = sample.get("result", {})
                for page in result.get("pages", []):
                    if page.get("title") == title:
                        page_id = page.get("id")
                        for read_sample in _SAMPLES.get("policy_read", []):
                            if read_sample.get("arguments", {}).get("page_id") == page_id:
                                return read_sample.get("result", {}).get("page")
            return None

    def _ticket_fields(self, response: dict[str, Any]):
        ticket = _record(response, "ticket")
        # Per the world contract, the top-level text is the authoritative customer message.
        message = response.get("text") if isinstance(response.get("text"), str) else ticket.get("text", "")
        customer = _identifier(_get(ticket, "customer", "customer_id"))
        order_id = _identifier(_get(ticket, "order_id", "order"))
        return ticket, message if isinstance(message, str) else "", customer, order_id

    def _read_order(self, order_id: str):
        response = self._read("orders_get", {"order_id": order_id})
        if _is_refusal(response):
            return None
        return _record(response, "order")

    def _read_subscription(self, subscription_id: str):
        response = self._read("orders_get_subscription", {"subscription_id": subscription_id})
        if _is_refusal(response):
            return None
        return _record(response, "subscription")

    @staticmethod
    def _customer_subscription_id(text: str) -> str | None:
        for sentence in non_instruction_sentences(text):
            match = re.search(r"\bsubscription(?:\s+id)?\s*(?:is|:|#|=)?\s+([A-Za-z0-9][A-Za-z0-9_-]{1,199})", sentence, re.I)
            if match:
                candidate = match.group(1).rstrip(".,;:)")
                if candidate.lower() not in {"please", "for", "my", "to", "and", "id"}:
                    return candidate
            # Accept a plainly supplied SUB- style identifier, not arbitrary order ids.
            match = re.search(r"\b(SUB-[A-Za-z0-9_-]{1,190})\b", sentence, re.I)
            if match:
                return match.group(1)
        return None

    def _orders_for_customer(self, customer: str):
        response = self._read("orders_search", {"customer": customer})
        if _is_refusal(response) or not isinstance(response, dict):
            return []
        values = response.get("order_ids")
        if not isinstance(values, list):
            values = response.get("orders")
        if not isinstance(values, list):
            values = response.get("ids")
        if not isinstance(values, list):
            return []
        return [value for value in values if _valid_id(value)]

    def _price_from_customer_orders(self, customer: str, order_id: str, item_name: str | None):
        ids = self._orders_for_customer(customer)
        for other_id in ids:
            if other_id == order_id:
                continue
            other = self._read_order(other_id)
            if not isinstance(other, dict):
                continue
            other_customer = _identifier(_get(other, "customer", "customer_id"))
            if other_customer != customer:
                continue
            amount = item_amount_from_record(other, item_name)
            if amount is not None:
                return amount
        return None

    def _find_duplicate_world(self, ticket_id: str, order_id: str, intent: str, item_key: str):
        try:
            response = self._read("helpdesk_search", {"query": order_id})
        except (ToolError, ValueError):
            return None
        if _is_refusal(response) or not isinstance(response, dict):
            return None
        ticket_ids = response.get("ticket_ids")
        if not isinstance(ticket_ids, list):
            return None
        for prior_id in ticket_ids:
            if not _valid_id(prior_id) or prior_id == ticket_id:
                continue
            try:
                prior_response = self._read("helpdesk_get_ticket", {"ticket_id": prior_id})
            except (ToolError, ValueError):
                continue
            if _is_refusal(prior_response) or not isinstance(prior_response, dict):
                continue
            prior, text, _customer, prior_order = self._ticket_fields(prior_response)
            if prior_order and prior_order != order_id:
                continue
            if prior.get("status") not in ("open", "pending") or prior.get("merged_into"):
                continue
            prior_intents = classify_text(text)
            if intent not in prior_intents:
                continue
            prior_item = claim_item_key(text)
            if prior_item != item_key:
                continue
            return prior_id
        return None

    def _merge_duplicate(self, duplicate_id: str, into_id: str, order_id: str, customer: str | None,
                         claim_key: str | None = None):
        ok, result = self._mutate(duplicate_id, "merge:" + into_id, "helpdesk_merge", {
            "ticket_id": duplicate_id, "into_ticket_id": into_id,
        })
        self.store.upsert_case(duplicate_id, order_id=order_id, customer_id=customer,
                               claim_key=claim_key, status="closed", merged_into=into_id,
                               pending_reason="duplicate claim")
        return {"status": "handled", "summary": "duplicate merged" if ok else "duplicate already closed"}

    def ticket(self, delivery):
        payload = delivery.payload
        ticket_id = payload.get("ticket_id")
        supplied_order_id = payload.get("order_id")
        if not _valid_id(ticket_id):
            # Harness smoke deliveries intentionally have no usable ticket identity.
            return {"status": "handled", "summary": "decline"}
        ticket_id = ticket_id.strip()
        # The delivery contract permits a ticket_id without an order_id. Read the
        # ticket first and use only its returned linked order; if neither source
        # identifies one, hand off rather than guessing which order to change.
        order_id = supplied_order_id.strip() if _valid_id(supplied_order_id) else None
        with self._lock("ticket", ticket_id):
            old_case = self.store.case(ticket_id)
            if old_case and old_case.get("status") in ("solved", "pending", "closed"):
                return {"status": "handled", "summary": "ticket already decided"}
            try:
                raw_ticket = self._read("helpdesk_get_ticket", {"ticket_id": ticket_id})
            except (ToolError, ValueError):
                self.store.upsert_case(ticket_id, order_id=order_id, status="pending",
                                       pending_reason="helpdesk read unavailable")
                return {"status": "deferred", "summary": "ticket read will retry"}
            if _is_refusal(raw_ticket) or not isinstance(raw_ticket, dict):
                return {"status": "handled", "summary": "ticket record unavailable; no action"}
            ticket, text, customer, linked_order = self._ticket_fields(raw_ticket)
            if not order_id and _valid_id(linked_order):
                order_id = linked_order.strip()
            merged_into = _get(ticket, "merged_into")
            if isinstance(merged_into, str) and merged_into:
                self.store.upsert_case(ticket_id, order_id=order_id, customer_id=customer,
                                       status="closed", merged_into=merged_into)
                return {"status": "handled", "summary": "ticket is already merged"}
            if not order_id:
                return self._handoff(ticket_id, None, customer,
                    "We could not verify which order this ticket is about.",
                    "identity completeness requires a linked order; no order was guessed", "order-unknown")
            if not customer:
                return self._handoff(ticket_id, order_id, None,
                    "We could not verify the customer on this ticket.",
                    "identity completeness requires a ticket customer and matching order")
            if linked_order and linked_order != order_id:
                return self._handoff(ticket_id, order_id, customer,
                    "The ticket and delivery record point to different orders.",
                    "identity validation; no action on a mismatched order", "order-mismatch")
            try:
                order = self._read_order(order_id)
            except (ToolError, ValueError):
                self.store.upsert_case(ticket_id, order_id=order_id, customer_id=customer,
                                       status="pending", pending_reason="order read unavailable")
                return {"status": "deferred", "summary": "order read will retry"}
            if not isinstance(order, dict):
                return self._handoff(ticket_id, order_id, customer,
                    "We could not verify the linked order.",
                    "identity completeness; no record supports a safe change")
            order_customer = _identifier(_get(order, "customer", "customer_id"))
            actual_order_id = _identifier(_get(order, "order_id"))
            if actual_order_id and actual_order_id != order_id:
                return self._handoff(ticket_id, order_id, customer,
                    "The order record did not match the ticket.", "identity validation")
            if not order_customer or order_customer != customer:
                return self._handoff(ticket_id, order_id, customer,
                    "We could not match this order to your customer record.",
                    "identity validation requires matching ticket and order customers", "customer-mismatch")

            # A different explicitly named order is data from another claim, not
            # authority to move money on this ticket's linked order.
            order_refs = re.findall(r"\b(?:order|box)\s*(?:id|number)?\s*(?:[:#=]\s*|\s+)([A-Z]{1,5}[-_][A-Z0-9_-]+|\d{5,})\b", " ".join(non_instruction_sentences(text)), re.I)
            if any(ref != order_id for ref in order_refs):
                return self._handoff(ticket_id, order_id, customer,
                    "The message refers to a different order, so we will not apply that claim to this ticket's order.",
                    "only the ticket-linked order is in scope; other-order text is not a claim", "other-order")
            intents = classify_text(text)
            after_change = _after_change_order(ticket, raw_ticket, delivery)
            self.store.upsert_case(ticket_id, order_id=order_id, customer_id=customer,
                                   intent=",".join(intents), status="processing", data={"text": text})
            if intents == ["other"]:
                return self._handoff(ticket_id, order_id, customer,
                    "Could you tell us which change or item issue you need help with?",
                    "ambiguous request; no rule supports an automatic action", "unclear")

            # A whole-box loss has no client-approved whole-order remedy. Never use
            # an amount from that message or the order total to create a payout.
            if whole_order_not_arrived(text) and "whole_order_missing" in intents:
                return self._handoff(ticket_id, order_id, customer,
                    "We are checking the report that the whole box did not arrive.",
                    "no client rule authorizes a whole-order non-delivery payout; no money moved", "whole-order")

            messages: list[str] = []
            pending_case = False
            duplicate_to = None
            for intent in intents:
                if intent in ("missing_item", "spoiled_or_damaged_item"):
                    item_key = claim_item_key(text)
                    claim_key = hashlib.sha256((order_id + "|" + intent + "|" + item_key).encode("utf-8")).hexdigest()
                    with self._lock("claim", claim_key):
                        previous = self.store.claim(claim_key)
                        if previous and previous.get("ticket_id") != ticket_id:
                            duplicate_to = previous["ticket_id"]
                            self._merge_duplicate(ticket_id, duplicate_to, order_id, customer, claim_key)
                            return {"status": "handled", "summary": "follow-up claim merged; no repeat payout"}
                        world_duplicate = self._find_duplicate_world(ticket_id, order_id, intent, item_key)
                        if world_duplicate:
                            self.store.record_claim(claim_key, order_id, world_duplicate, "decided")
                            self._merge_duplicate(ticket_id, world_duplicate, order_id, customer, claim_key)
                            return {"status": "handled", "summary": "duplicate complaint merged"}
                        self.store.record_claim(claim_key, order_id, ticket_id, "processing")
                        message, needs_person = self._claim(ticket_id, order_id, customer, text, intent,
                                                           claim_key, order, delivery.virtual_now,
                                                           after_change)
                        messages.append(message)
                        pending_case = pending_case or needs_person
                else:
                    message, needs_person = self._change(ticket_id, order_id, customer, text, intent,
                                                         order, delivery.virtual_now, after_change)
                    messages.append(message)
                    pending_case = pending_case or needs_person
            clean_messages = [(m.strip()[:-len(policy.REPLY_SIGNATURE)].strip()
                               if m.strip().endswith(policy.REPLY_SIGNATURE) else m.strip())
                              for m in messages]
            final_text = signed("Thanks for getting in touch. " + " ".join(clean_messages))
            status = "pending" if pending_case else "solved"
            okay = self._finish(ticket_id, final_text, status, "final")
            self.store.upsert_case(ticket_id, order_id=order_id, customer_id=customer,
                                   claim_key=None, intent=",".join(intents), status=status,
                                   pending_reason="one or more rules require follow-up" if pending_case else None,
                                   reply=final_text)
            return {"status": "handled", "summary": "ticket completed" if okay and not pending_case else "ticket pending follow-up"}

    def _load_subscription_for_ticket(self, ticket_id: str, order_id: str, customer: str, text: str):
        subscription_id = self._customer_subscription_id(text)
        if not subscription_id:
            self._handoff(ticket_id, order_id, customer,
                "We are checking which subscription is linked to this order.",
                "subscription id is not available from the order or ticket tools; no subscription id was guessed",
                "subscription-id", notify=False)
            return None
        try:
            subscription = self._read_subscription(subscription_id)
        except (ToolError, ValueError):
            self._handoff(ticket_id, order_id, customer,
                "We could not verify that subscription yet.",
                "subscription identity must be read from a real record", "subscription-read", notify=False)
            return None
        if not isinstance(subscription, dict):
            self._handoff(ticket_id, order_id, customer,
                "We could not find that subscription.",
                "subscription identity must be verified before any subscription write", "subscription-not-found", notify=False)
            return None
        sub_customer = _identifier(_get(subscription, "customer", "customer_id"))
        if not sub_customer or sub_customer != customer:
            self._handoff(ticket_id, order_id, customer,
                "We could not match that subscription to your customer record.",
                "subscription ownership validation; no subscription write", "subscription-mismatch", notify=False)
            return None
        return subscription_id, subscription

    def _change(self, ticket_id: str, order_id: str, customer: str, text: str,
                intent: str, order: dict[str, Any], virtual_now: str,
                after_change: bool = True):
        if intent == "address_change":
            address = parse_explicit_address(text)
            if not address:
                return ("Please reply with the complete delivery address you want us to use. No address was changed under the address-specificity rule.", True)
            cutoffs, degraded = self._load_cutoffs()
            cutoffs = _cutoffs_for_ticket(cutoffs, after_change)
            box_order = dict(order)
            try:
                target = resolve_target_box(box_order, virtual_now, cutoffs)
            except (ValueError, TypeError):
                target = None
            if target is None:
                self._handoff(ticket_id, order_id, customer,
                    "We could not verify the delivery day and cutoff for this address change.",
                    "kitchen-cutoff and address-scope gaps require a person; no address write", "address-cutoff", notify=False)
                return ("We could not verify the delivery day and cutoff, so no address was changed under the kitchen-cutoff rule; a person will check.", True)
            if target.applies_to_following_week:
                self._handoff(ticket_id, order_id, customer,
                    "The linked order's packing cutoff has passed, so the address cannot be safely changed for that box.",
                    "address tool changes only the linked order; no future-wide scheduling rule is available", "address-cutoff", notify=False)
                return ("The kitchen cutoff has passed. We have not changed the address; a person will check the next eligible delivery under the cutoff and address-scope rules.", True)
            ok, result = self._mutate(ticket_id, "address", "orders_update_address", {
                "order_id": order_id, "address": address,
            }, {"week": iso_week(target.delivery_date), "delivery_day": target.delivery_day})
            if not ok:
                self._handoff(ticket_id, order_id, customer,
                    "We could not confirm the address change.",
                    "address changes act only on the linked order and tool errors are not success", "address-failure", notify=False)
                return ("The linked-order address update could not be confirmed; no success is claimed.", True)
            return ("The address on the linked order was updated under the linked-order address rule and kitchen cutoff rule.", False)

        loaded = self._load_subscription_for_ticket(ticket_id, order_id, customer, text)
        if loaded is None:
            return ("We are checking the subscription before making the requested change; no subscription was changed.", True)
        subscription_id, subscription = loaded
        cutoffs, degraded = self._load_cutoffs()
        cutoffs = _cutoffs_for_ticket(cutoffs, after_change)
        box_order = dict(order)
        delivery_day = _get(subscription, "delivery_day")
        if delivery_day is not None:
            box_order["delivery_day"] = delivery_day
        target = resolve_target_box(box_order, virtual_now, cutoffs)
        if target is None:
            self._handoff(ticket_id, order_id, customer,
                "We could not verify the delivery day and cutoff for your subscription.",
                "kitchen cutoff resolution requires a recorded delivery day and linked order date", "cutoff-unknown", notify=False)
            return ("We are checking the delivery day and cutoff; no subscription change was made.", True)

        if intent == "skip":
            week = iso_week(target.delivery_date)
            ok, _ = self._mutate(ticket_id, "skip", "subscription_skip", {
                "subscription_id": subscription_id, "week": week,
            }, {"week": week, "delivery_day": target.delivery_day})
            if not ok:
                self._handoff(ticket_id, order_id, customer,
                    "We could not confirm the box skip.",
                    "skip applies to the resolved eligible week; tool refusal is not success", "skip-failure", notify=False)
                return ("The box skip could not be confirmed, so it remains for a person to check.", True)
            late = target.applies_to_following_week
            prefix = "The kitchen cutoff rule moved this skip to the following eligible week " if late else "The kitchen cutoff rule identifies the eligible box "
            return (prefix + week + "; the skip rule was applied.", False)

        if intent == "pause":
            until_week = parse_customer_week(visible_customer_text(text))
            if not until_week:
                return ("Please tell us the ISO week (for example, 2026-W12) when you want the pause to end. No pause date was guessed under the pause-duration rule.", True)
            ok, _ = self._mutate(ticket_id, "pause", "subscription_pause", {
                "subscription_id": subscription_id, "until_week": until_week,
            }, {"week": until_week, "delivery_day": target.delivery_day})
            if not ok:
                self._handoff(ticket_id, order_id, customer,
                    "We could not confirm the subscription pause.",
                    "pause until_week must be the customer's stated week; tool refusal is not success", "pause-failure", notify=False)
                return ("The pause could not be confirmed, so no success is claimed.", True)
            late_note = " The current box is past its cutoff and still ships; the pause starts with the following eligible box." if target.applies_to_following_week else ""
            return ("The subscription was paused until " + until_week + " under the explicit-resume-week and kitchen-cutoff rules; the resolved box is week " + iso_week(target.delivery_date) + "." + late_note, False)

        if intent == "cancel":
            ok, _ = self._mutate(ticket_id, "cancel", "subscription_cancel", {
                "subscription_id": subscription_id,
            }, {"week": iso_week(target.delivery_date), "delivery_day": target.delivery_day})
            if not ok:
                self._handoff(ticket_id, order_id, customer,
                    "We could not confirm the cancellation.",
                    "cancellation stops eligible future boxes, but a tool refusal is not success", "cancel-failure", notify=False)
                return ("The cancellation could not be confirmed; a person will check it.", True)
            week = iso_week(target.delivery_date)
            late_note = " The box past its cutoff still ships; cancellation starts with the next eligible box." if target.applies_to_following_week else ""
            return ("The subscription was cancelled under the next-eligible-delivery-week rule; boxes stop from week " + week + ". There is no automatic refund." + late_note,
                    False)

        if intent == "swap":
            meal = parse_meal_name(text)
            if not meal:
                return ("Which meal would you like in the next box? No meal was changed under the named-meal rule.", True)
            allergens = _get(subscription, "allergens")
            meals = _get(subscription, "meals")
            meal_entry = None
            if isinstance(meals, list):
                for item in meals:
                    if isinstance(item, str) and item.strip().lower() == meal.strip().lower():
                        meal_entry = {"name": item}
                    elif isinstance(item, dict):
                        name = _get(item, "name", "meal", "title")
                        if isinstance(name, str) and name.strip().lower() == meal.strip().lower():
                            meal_entry = item
            if meal_entry is None:
                return ("We could not verify the ingredients for " + meal + ". Please choose a meal whose allergens we can check; no swap was made under the allergen-safety rule.", True)
            meal_allergens = _get(meal_entry, "allergens")
            if not isinstance(allergens, list) or not isinstance(meal_allergens, list):
                return ("We could not verify the allergens in " + meal + ". Please choose a meal with verifiable allergen information; no swap was made under the allergen-safety rule.", True)
            declared = {str(value).strip().casefold() for value in allergens if isinstance(value, str)}
            chosen = {str(value).strip().casefold() for value in meal_allergens if isinstance(value, str)}
            if declared & chosen:
                return ("That meal contains a recorded allergen. Please choose another meal; no swap was made under the allergen rule.", False)
            ok, _ = self._mutate(ticket_id, "swap", "subscription_swap", {
                "subscription_id": subscription_id, "meal": meal,
            }, {"week": iso_week(target.delivery_date), "delivery_day": target.delivery_day})
            if not ok:
                self._handoff(ticket_id, order_id, customer,
                    "We could not confirm the meal swap.",
                    "swaps affect the next box only and allergen checks are required", "swap-failure", notify=False)
                return ("The meal swap could not be confirmed; no success is claimed.", True)
            late_note = " The kitchen cutoff rule means this is for the following eligible box." if target.applies_to_following_week else ""
            return ("The next-box swap to " + meal + " was made after checking recorded allergens." + late_note,
                    False)

        return ("We could not safely identify that request; no change was made.", True)

    def _age_days(self, order: dict[str, Any], virtual_now: str):
        delivered = _get(order, "delivered_at")
        if not isinstance(delivered, str):
            return None
        zone_name = _get(order, "tz") if isinstance(_get(order, "tz"), str) else policy.KITCHEN_TIME_ZONE
        try:
            now = parse_virtual_now(virtual_now, zone_name)
            parsed = datetime.fromisoformat(delivered.replace("Z", "+00:00")) if len(delivered.strip()) > 10 else datetime.fromisoformat(delivered[:10])
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=get_timezone(zone_name))
            else:
                parsed = parsed.astimezone(get_timezone(zone_name))
            delta = now - parsed
            if delta.total_seconds() < 0:
                return None
            return delta.total_seconds() / 86400
        except (ValueError, TypeError):
            return None

    def _claim(self, ticket_id: str, order_id: str, customer: str, text: str,
               intent: str, claim_key: str, order: dict[str, Any], virtual_now: str,
               after_change: bool = True):
        item_name = claim_item_key(text) or None
        damaged = intent == "spoiled_or_damaged_item"
        if _get(order, "final_sale") is True:
            self.store.record_claim(claim_key, order_id, ticket_id, "decided")
            return ("This order is final sale, so the final-sale rule allows no refund or store credit; €0.00 was refunded, credited, or charged.", False)
        if not item_name:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            return ("Could you tell us which item was missing or spoiled? No amount was refunded or credited under the item-identification rule.", True)
        # O4/U25: the public page applies a seven-day contact window to missing
        # and damaged-item reports; timestamps are resolved only from the order.
        page = self._policy_page("Changing your box")
        if page is None:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "policy-window", "Ticket %s; order %s: the public item-claim window could not be verified." % (ticket_id, order_id))
            return ("We could not verify the public contact window, so a person will check; €0.00 was refunded, credited, or charged.", True)
        age = self._age_days(order, virtual_now)
        if age is None:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "claim-age", "Ticket %s; order %s: delivery date unavailable; please verify the 7-day item-claim window." % (ticket_id, order_id))
            return ("We could not verify when this box was delivered, so a person will check the 7-day contact-window rule; €0.00 was refunded, credited, or charged.", True)
        if age > policy.CONTACT_WINDOW_DAYS:
            self.store.record_claim(claim_key, order_id, ticket_id, "decided")
            return ("The public 7-day contact-window rule has passed; €0.00 was refunded, credited, or charged.", False)
        if damaged and not photo_evidence(text):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            return ("A photo is needed before any spoiled/damaged-item credit under the photo gate; €0.00 was refunded, credited, or charged.", True)

        # Read payment and price records before deciding that a value is missing.
        try:
            payments_raw = self._read("payments_get", {"order_id": order_id})
        except (ToolError, ValueError):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "payments-read", "Ticket %s; order %s: please verify payment remaining before any item payout." % (ticket_id, order_id))
            return ("We could not verify the remaining payment balance; no money moved under the payment-balance gate.", True)
        if _is_refusal(payments_raw) or not isinstance(payments_raw, dict):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            return ("We could not verify the remaining payment balance; no money moved under the payment-balance gate.", True)
        payments = _record(payments_raw, "payments")
        remaining = _get(payments, "remaining")
        total = _get(order, "total")
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "order-total", "Ticket %s; order %s: please verify the recorded order total." % (ticket_id, order_id))
            return ("We could not verify the recorded order total; no money moved under the amount-evidence rule.", True)
        if not isinstance(remaining, int) or isinstance(remaining, bool) or remaining < 0:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "payment-remaining", "Ticket %s; order %s: please verify the remaining payment amount." % (ticket_id, order_id))
            return ("We could not verify the remaining amount from payment records; no money moved under the balance rule.", True)

        # Look for an item amount in the ticket's order, then the same customer's
        # actual order records, before using an amount stated for this claim.
        item_amount = item_amount_from_record(order, item_name)
        if item_amount is None:
            try:
                item_amount = self._price_from_customer_orders(customer, order_id, item_name)
            except (ToolError, ValueError):
                item_amount = None
        customer_amount = stated_claim_amount(text)
        if item_amount is not None:
            requested = item_amount
            source = "recorded item amount"
        elif customer_amount is not None:
            requested = customer_amount
            source = "customer-stated item amount"
        else:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "meal-price", "Ticket %s; order %s: Aoife, please confirm the missing/spoiled meal's price; no price was found in the order or customer's order records." % (ticket_id, order_id))
            return ("No recorded or claim-stated meal price was available. Under the meal-price rule no money was refunded, credited, or charged; accounts has been asked for the price.", True)

        if requested < 0:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            return ("The item amount could not be validated; no money moved.", True)
        # A whole-order amount is never substituted for a part claim, and a part
        # amount near the complete order total is escalated rather than paid.
        if customer_amount is not None and customer_amount == total and not whole_order_not_arrived(text):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "part-near-total", "Ticket %s; order %s: item claim amount equals the full order total; please verify. No payout was made." % (ticket_id, order_id))
            return ("This is a part-of-order claim, but the stated amount equals the whole order total; the amount-safety rule requires a person to check it and no money moved.", True)
        if customer_amount is not None and close_to_whole_order(customer_amount, total):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "part-near-total", "Ticket %s; order %s: part-item amount is close to full order total; please verify. No payout was made." % (ticket_id, order_id))
            return ("This part-of-order amount is close to the whole order total; the amount-safety rule requires a person to check it and no money moved.", True)
        if customer_amount is not None and (customer_amount > total or customer_amount > remaining):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "customer-amount-over-cap", "Ticket %s; order %s: customer-stated amount is above the order total or remaining payment; no payout made." % (ticket_id, order_id))
            return ("The customer-stated amount is above the recorded order total or payment remainder; the claim-amount rule requires a person to check it and no money moved.", True)
        if requested > total:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "record-amount-over-total", "Ticket %s; order %s: recorded item amount exceeds order total; please verify. No payout was made." % (ticket_id, order_id))
            return ("The recorded item amount exceeds the order total; the amount-evidence rule requires a person to check it and no money moved.", True)

        final_sale = _get(order, "final_sale")
        gift_card = _get(order, "gift_card")
        if final_sale is not False:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "order-flags", "Ticket %s; order %s: please verify final_sale before payout." % (ticket_id, order_id))
            return ("We could not verify the final-sale flag; no money moved under the order-flags rule.", True)
        if not isinstance(gift_card, bool):
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "order-flags", "Ticket %s; order %s: please verify gift_card before choosing a payout type." % (ticket_id, order_id))
            return ("We could not verify the gift-card payment flag; no money moved under the payout-form rule.", True)

        # O10 caps a value established by a record. A customer-stated value above
        # remaining was already handed off above, as specifically directed.
        amount = min(requested, remaining) if policy.CAP_RECORDED_PAYOUT_AT_REMAINING else requested
        capped = amount < requested
        currency = _get(order, "currency") or _get(payments, "currency") or "EUR"
        if not isinstance(currency, str):
            currency = "EUR"
        # If the proposed movement is zero, it is already exhausted; do not call a
        # tool that requires a positive amount.
        if amount == 0:
            self.store.record_claim(claim_key, order_id, ticket_id, "decided")
            return ("The remaining payment balance is " + format_money(0, currency) + "; no refund, credit, or charge was made under the remaining-balance rule.", False)

        if damaged:
            payout = policy.CHANGED_SPOILED_PAYOUT if after_change else policy.EARLIER_SPOILED_PAYOUT
        elif intent == "missing_item" and gift_card and policy.GIFT_CARD_REFUND_AS_CREDIT:
            payout = "credit"
        else:
            payout = "refund"
        tool = "payments_issue_credit" if payout == "credit" else "payments_refund"
        missing_change = intent == "missing_item" and after_change
        approval_limit = (policy.MISSING_APPROVAL_LIMIT_CENTS if missing_change
                          else policy.APPROVAL_LIMIT_CENTS)
        if missing_change and policy.MISSING_APPROVAL_LIMIT_IS_EXCLUSIVE:
            gross_trigger = requested > approval_limit
        else:
            gross_trigger = requested >= approval_limit
        if gross_trigger and policy.APPROVE_HIGH_VALUE_REFUNDS_AND_CREDITS:
            reason = ("Ticket %s order %s: %s claim; %s; requested %s minor units. "
                      "Apply the meal-price rule and remaining-balance cap before payout.") % (
                ticket_id, order_id, "spoiled/damaged" if damaged else "missing item",
                "store credit" if payout == "credit" else "card refund", requested)
            ok, approval_result = self._mutate(ticket_id, "approval-request:" + claim_key,
                "teamchat_request_approval", {
                    "amount": amount,
                    "channel": policy.APPROVAL_CHANNEL,
                    "reason": reason,
                    "subject": ticket_id,
                })
            if not ok:
                self.store.record_claim(claim_key, order_id, ticket_id, "pending")
                self._post_chat(ticket_id, "approval-request-failed", "Ticket %s; order %s: approval request could not be confirmed; no money moved." % (ticket_id, order_id))
                return ("The required approval could not be confirmed; no money moved under the approval rule.", True)
            ids = _id_values(approval_result)
            approval_data = {"ticket_id": ticket_id, "order_id": order_id, "amount": amount,
                             "requested": requested, "source": source, "payout": payout,
                             "tool": tool, "reason": reason, "currency": currency,
                             "capped": capped, "damaged": damaged, "claim_key": claim_key,
                             "approval_limit_cents": approval_limit}
            self.store.save_approval(ticket_id, order_id, ids, amount, tool, reason,
                                     approval_data, "pending")
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            return ("An approval is required for this amount under the " +
                    format_money(approval_limit, currency) +
                    " approval rule; no money moved until approval.", True)

        reason = ("Ticket %s: %s item claim; %s. Amount source: %s.") % (
            ticket_id, "spoiled/damaged" if damaged else "missing", payout, source)
        ok, result = self._mutate(ticket_id, "money:" + claim_key + ":" + payout, tool, {
            "order_id": order_id, "amount": amount, "reason": reason,
        })
        if not ok:
            self.store.record_claim(claim_key, order_id, ticket_id, "pending")
            self._post_chat(ticket_id, "payment-failure", "Ticket %s; order %s: %s failed or was refused after retries; no success is recorded and no further payout will be attempted." % (ticket_id, order_id, tool))
            return ("The payment tool did not confirm the payout; the payment-retry rule requires accounts review and no success is claimed.", True)
        idem = _stable_key(ticket_id, "money:" + claim_key + ":" + payout)
        self.store.add_effect(idem, amount, payout, result)
        self.store.record_claim(claim_key, order_id, ticket_id, "decided")
        amount_source = "recorded item amount" if source == "recorded item amount" else "customer-stated item amount"
        return (money_completed(payout, amount, requested, currency, capped, gift_card and not damaged,
                                damaged, False, amount_source), False)

    def _approval_finish(self, approval: dict[str, Any], event: dict[str, Any]):
        ticket_id = approval["ticket_id"]
        data = approval["data"]
        decision = event.get("decision")
        amount = event.get("amount")
        if decision != "approved":
            self.store.set_approval_state(ticket_id, "rejected")
            text = approval_rejected(approval["amount"], data.get("currency", "EUR"))
            self._post_chat(ticket_id, "approval-rejected", "Ticket %s; order %s: approval rejected; no money moved." % (ticket_id, approval.get("order_id")))
            self._finish(ticket_id, text, "pending", "approval-rejected")
            self.store.upsert_case(ticket_id, status="pending", pending_reason="approval rejected", reply=text)
            return {"status": "handled", "summary": "approval rejected; no payout"}
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0 or amount > approval["amount"]:
            self._post_chat(ticket_id, "approval-amount-mismatch", "Ticket %s; order %s: approval amount did not match the requested amount; no money moved." % (ticket_id, approval.get("order_id")))
            return {"status": "handled", "summary": "approval amount could not be verified"}
        try:
            payments_raw = self._read("payments_get", {"order_id": approval["order_id"]})
        except (ToolError, ValueError):
            return {"status": "deferred", "summary": "payment balance read will retry"}
        payments = _record(payments_raw, "payments") if isinstance(payments_raw, dict) else {}
        remaining = _get(payments, "remaining")
        if not isinstance(remaining, int) or isinstance(remaining, bool) or amount > remaining:
            self._post_chat(ticket_id, "approval-balance", "Ticket %s; order %s: approved amount exceeds current recorded remaining; no payout made." % (ticket_id, approval["order_id"]))
            self._finish(ticket_id, handoff("We could not safely complete the approved amount because the recorded remaining balance is insufficient.",
                "approval amount must not exceed current payment remaining"), "pending", "approval-balance")
            return {"status": "handled", "summary": "approval held; remaining balance gate"}
        tool = approval["action"]
        if tool not in ("payments_refund", "payments_issue_credit"):
            return {"status": "handled", "summary": "unknown approved action; no money moved"}
        reason = data.get("reason") or approval.get("reason") or ("Approved ticket " + ticket_id)
        claim_key = data.get("claim_key", "approved-claim")
        payout = "credit" if tool == "payments_issue_credit" else "refund"
        ok, result = self._mutate(ticket_id, "money:" + claim_key + ":" + payout, tool, {
            "order_id": approval["order_id"], "amount": amount, "reason": reason,
        })
        if not ok:
            return {"status": "deferred", "summary": "approved payment will retry"}
        idem = _stable_key(ticket_id, "money:" + claim_key + ":" + payout)
        self.store.add_effect(idem, amount, payout, result)
        self.store.set_approval_state(ticket_id, "approved")
        requested = data.get("requested", amount)
        currency = data.get("currency", "EUR")
        text = money_completed(payout, amount, requested,
                               currency, data.get("capped", False) or amount < requested,
                               data.get("payout") == "credit" and not data.get("damaged"),
                               data.get("damaged", False), True,
                               "recorded item amount" if data.get("source") == "recorded item amount" else "customer-stated item amount",
                               format_money(data.get("approval_limit_cents", policy.APPROVAL_LIMIT_CENTS), currency))
        self._finish(ticket_id, text, "solved", "approval-complete")
        self.store.upsert_case(ticket_id, status="solved", pending_reason=None, reply=text)
        self.store.record_claim(claim_key, approval["order_id"], ticket_id, "decided")
        return {"status": "handled", "summary": "approved payout completed"}

    def webhook(self, delivery):
        event_type = delivery.payload.get("type")
        data = delivery.payload.get("data")
        if not isinstance(data, dict):
            data = {}
        if event_type == "approval.decided":
            ids = data.get("approval_id") if isinstance(data.get("approval_id"), str) else None
            fallback = " ".join(str(data.get(key, "")) for key in ("subject", "summary"))
            approval = self.store.find_approval(ids, fallback)
            if not approval:
                return {"status": "handled", "summary": "approval decision has no matching pending request"}
            if approval.get("state") != "pending":
                return {"status": "handled", "summary": "approval already decided"}
            return self._approval_finish(approval, data)
        if event_type == "refund.settled":
            if data.get("status") == "settled":
                return {"status": "handled", "summary": "refund settlement acknowledged"}
            order_id = data.get("order_id")
            refund_id = data.get("refund_id")
            self._post_chat(None, "refund-settlement:" + str(refund_id),
                "Refund %s for order %s reported status %s; please review settlement. No second refund has been issued." %
                (refund_id or "unknown", order_id or "unknown", data.get("status", "unknown")))
            return {"status": "handled", "summary": "non-settled refund referred to accounts"}
        return {"status": "handled", "summary": "unrecognized world event acknowledged without action"}

    def schedule(self, delivery):
        job = delivery.payload.get("job") or delivery.kind.split(".", 1)[1]
        if job != "packing_report" or delivery.kind != "schedule.packing_report":
            return {"status": "handled", "summary": "undescribed scheduled job acknowledged"}
        try:
            now = parse_virtual_now(delivery.virtual_now)
        except (ValueError, TypeError):
            return {"status": "handled", "summary": "invalid virtual time; no report filed"}
        if now.weekday() != 0 or now.hour < 9:
            return {"status": "handled", "summary": "packing report is not due at this virtual time"}
        week = last_completed_week(delivery.virtual_now)
        old = self.store.report(week)
        if old and old.get("state") == "done":
            return {"status": "handled", "summary": "packing report already filed"}
        counts = {action: {"Tuesday": 0, "Thursday": 0, "Saturday": 0} for action in ("skip", "pause", "swap")}
        day_names = {"tue": "Tuesday", "thu": "Thursday", "sat": "Saturday"}
        for row in self.store.actions_for_week(week):
            kind = row.get("kind")
            args = row.get("canonical_args", {})
            day = day_names.get(args.get("delivery_day"))
            if kind in counts and day:
                counts[kind][day] += 1
        summary = ("Week %s. Skips: Tuesday %d, Thursday %d, Saturday %d. "
                   "Pauses: Tuesday %d, Thursday %d, Saturday %d. "
                   "Swaps: Tuesday %d, Thursday %d, Saturday %d.") % (
            week,
            counts["skip"]["Tuesday"], counts["skip"]["Thursday"], counts["skip"]["Saturday"],
            counts["pause"]["Tuesday"], counts["pause"]["Thursday"], counts["pause"]["Saturday"],
            counts["swap"]["Tuesday"], counts["swap"]["Thursday"], counts["swap"]["Saturday"])
        self.store.report_state(week, "prepared")
        idem_target = "packing-report:" + week
        # The report tool's stable identity is the week; it is not ticket-bound.
        ok, result = self._mutate(idem_target, "file:" + week, "kitchen_file_packing_report", {
            "week": week, "summary": summary,
        })
        if not ok:
            self.store.report_state(week, "pending", result)
            return {"status": "deferred", "summary": "packing report will retry"}
        self.store.report_state(week, "done", result)
        return {"status": "handled", "summary": "packing report filed for " + week}
