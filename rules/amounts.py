"""Integer-minor-unit claim amount handling; no floating point arithmetic."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from .classify import non_instruction_sentences
from . import policy


_CURRENCY = r"(?:€\s*|EUR\s*|\b(?:euro|euros)\s*)"
_NUMBER = r"\d{1,9}(?:[.,]\d{1,2})?"


def _cents(raw: str) -> int | None:
    try:
        value = Decimal(raw.replace(",", "."))
    except (InvalidOperation, AttributeError):
        return None
    if value < 0 or value != value.quantize(Decimal("0.01")):
        return None
    return int(value * 100)


def stated_claim_amount(text: Any) -> int | None:
    """Read a stated *item claim* amount, excluding instructions and account totals."""
    for sentence in non_instruction_sentences(text):
        low = sentence.lower()
        if not re.search(r"\b(missing|spoiled|damaged|rotten|off|left out|not included)\b", low):
            continue
        # Prefer an explicit quantity × unit price and multiply using Decimal.
        mult = re.search(r"\b(\d{1,5})\s*[x×]\s*(?:€\s*|EUR\s*)?(\d{1,9}(?:[.,]\d{1,2})?)", sentence, re.I)
        if mult:
            unit = _cents(mult.group(2))
            if unit is not None:
                return unit * int(mult.group(1))
        # Avoid treating unrelated order/payment totals as a meal amount: the
        # currency value must be close to the claim wording.
        matches = list(re.finditer(r"(?:€\s*|\bEUR\s*|\b(?:euro|euros)\s*)?(\d{1,9}(?:[.,]\d{1,2})?)\s*(?:€|\bEUR\b|\beuros?\b)?", sentence, re.I))
        claim_positions = [m.start() for m in re.finditer(r"\b(missing|spoiled|damaged|rotten|off|left out|not included)\b", low)]
        candidates = []
        for match in matches:
            token = match.group(1)
            # Raw integers without decimals or currency are too ambiguous to use.
            raw = token.replace(",", ".")
            has_currency = bool(re.search(_CURRENCY, sentence[max(0, match.start()-5):match.end()+7], re.I) or
                                re.search(r"(?:€|\bEUR\b|\beuros?\b)", sentence[max(0, match.start()-5):match.end()+7], re.I))
            if "." not in raw and not has_currency:
                continue
            cents = _cents(raw)
            if cents is None:
                continue
            distance = min(abs(match.start() - pos) for pos in claim_positions)
            if distance <= 80:
                candidates.append((distance, match.start(), cents))
        if candidates:
            candidates.sort()
            return candidates[0][2]
    return None


def whole_order_not_arrived(text: Any) -> bool:
    clean = " ".join(non_instruction_sentences(text)).lower()
    return bool(re.search(r"\b(order|box|delivery|parcel)\b.{0,60}\b(never arrived|did(?: not|n't) arrive|not arrived|never came)\b|"
                          r"\b(never arrived|did(?: not|n't) arrive|not arrived|never came)\b.{0,60}\b(order|box|delivery|parcel)\b", clean))


def item_amount_from_record(record: Any, item_name: str | None = None) -> int | None:
    """Return an item-linked integer amount only when a returned record states it."""
    if not isinstance(record, (dict, list)):
        return None
    wanted = (item_name or "").strip().lower()
    if not wanted:
        return None
    amount_keys = {"amount", "price", "unit_price", "item_amount", "item_price", "price_cents", "amount_cents"}

    def walk(node):
        if isinstance(node, list):
            for entry in node:
                found = walk(entry)
                if found is not None:
                    return found
        elif isinstance(node, dict):
            label = " ".join(str(node.get(k, "")) for k in ("item", "meal", "name", "title")).lower()
            matches_item = bool(label and (wanted in label or label in wanted))
            if matches_item:
                for key, val in node.items():
                    if str(key).lower() in amount_keys and isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                        # Explicit *_cents fields are already in minor units.
                        if str(key).lower().endswith("_cents"):
                            return val
                        # Price/amount fields returned with an order are money in minor units.
                        return val
            for val in node.values():
                found = walk(val)
                if found is not None:
                    return found
        return None
    return walk(record)


def close_to_whole_order(amount: int, order_total: int) -> bool:
    if order_total <= 0:
        return True
    return amount * 100 >= order_total * policy.PART_CLAIM_NEAR_TOTAL_PERCENT


def format_money(cents: int, currency: str = "EUR") -> str:
    symbol = "€" if currency.upper() in ("EUR", "EURO") else currency + " "
    return "%s%d.%02d" % (symbol, cents // 100, cents % 100)
