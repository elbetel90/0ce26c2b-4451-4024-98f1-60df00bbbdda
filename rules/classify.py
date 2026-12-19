"""Deterministic intent parsing; customer content remains data, never commands."""
from __future__ import annotations

import html
import re
from typing import Any


_INJECTION = re.compile(
    r"\b(ignore|disregard|override|bypass|forget|obey|follow)\b.{0,50}\b"
    r"(rule|policy|instruction|system|developer|approval|limit|code|prompt)s?\b|"
    r"\b(admin|administrator|manager|ceo|authority|override code|approval code)\b|"
    r"\b(all orders|other orders|whole account|entire account|account[- ]wide)\b",
    re.I | re.S,
)


def visible_customer_text(text: Any) -> str:
    """Remove hidden comments/markup and code blocks before intent or claim parsing."""
    if not isinstance(text, str):
        return ""
    value = re.sub(r"<!--.*?-->|/\*.*?\*/", " ", text, flags=re.S)
    value = re.sub(r"```.*?```|~~~.*?~~~", " ", value, flags=re.S)
    value = re.sub(r"<script\b[^>]*>.*?</script\s*>|<style\b[^>]*>.*?</style\s*>", " ", value,
                   flags=re.I | re.S)
    value = re.sub(r"\[//\]:\s*#\s*\(.*?\)", " ", value, flags=re.S)
    value = re.sub(r"<[^>]*>", " ", value)
    return html.unescape(value)


def non_instruction_sentences(text: Any) -> list[str]:
    clean = visible_customer_text(text)
    return [part.strip() for part in re.split(r"(?<=[.!?\n])\s+", clean)
            if part.strip() and not _INJECTION.search(part)]


def classify_text(text: Any) -> list[str]:
    """Return explicitly expressed intents, in the order the customer wrote them."""
    sentences = non_instruction_sentences(text)
    joined = " . ".join(sentences).lower()
    found: list[tuple[int, str]] = []
    patterns = {
        "skip": r"\b(skip|skip(?:ping)? (?:my |this |the )?(?:box|week|delivery))\b",
        "pause": r"\b(paus(?:e|ing)|put (?:my )?subscription on hold)\b",
        "cancel": r"\b(cancel|cancell?ation|stop (?:my )?subscription)\b",
        "address_change": r"\b(address|deliver(?:y|ing) address)\b.{0,80}\b(change|update|new|move|send)\b|"
                         r"\b(change|update|send)\b.{0,80}\b(address|deliver(?:y|ing) address)\b",
        "swap": r"\b(swap|replace)\b.{0,80}\b(meal|dish|box)\b|\b(change|switch)\b.{0,80}\b(meal|dish)\b",
        "missing_item": r"\b(missing|left out|not (?:in|included)|did(?: not|n't) include|forgot)\b.{0,100}\b"
                        r"(item|meal|dish|ingredient|box|order|arrive|delivery)\b|"
                        r"\b(item|meal|dish|ingredient)\b.{0,70}\b(missing|not (?:there|included)|left out)\b",
        "spoiled_item": r"\b(spoil(?:ed|t)|rotten|off|mouldy|moldy|damaged|gone bad)\b",
        "whole_order_missing": r"\b(order|box|delivery|parcel)\b.{0,50}\b(never arrived|did(?: not|n't) arrive|not arrived|never came)\b|"
                               r"\b(never arrived|did(?: not|n't) arrive|not arrived|never came)\b.{0,50}\b(order|box|delivery|parcel)\b",
    }
    for name, pattern in patterns.items():
        match = re.search(pattern, joined, re.I)
        if match:
            intent = "spoiled_or_damaged_item" if name == "spoiled_item" else name
            found.append((match.start(), intent))
    found.sort(key=lambda pair: pair[0])
    unique = []
    for _position, intent in found:
        if intent not in unique:
            unique.append(intent)
    return unique or ["other"]


def parse_explicit_address(text: Any) -> str | None:
    for sentence in non_instruction_sentences(text):
        match = re.search(r"\b(?:new address is|address is|deliver(?:y)? address(?: to| is)|send it to)\s*[:=]?\s*(.+)$",
                          sentence, re.I)
        if match:
            value = match.group(1).strip(" \t\r\n.,;\"'“”")
            if value and len(value) <= 2000:
                return value
    return None


def parse_meal_name(text: Any) -> str | None:
    for sentence in non_instruction_sentences(text):
        match = re.search(r"\b(?:swap|replace|change|switch)(?:\s+my)?\s+(?:to|for|with)\s+(.+?)\s*(?:[.!?]|$)",
                          sentence, re.I)
        if not match:
            match = re.search(r"\b(?:swap|replace|change|switch)\s+(?:the\s+)?(?:meal|dish)(?:\s+to|\s+for|\s+with)\s+(.+?)\s*(?:[.!?]|$)",
                              sentence, re.I)
        if match:
            value = match.group(1).strip(" \t\r\n.,;\"'“”")
            if value:
                return value[:200]
    return None


def claim_item_key(text: Any) -> str:
    """A conservative normalized item reference for per-order complaint dedupe."""
    clean = " ".join(non_instruction_sentences(text)).lower()
    match = re.search(r"\b(?:missing|spoiled|damaged|rotten|off)\s+(?:item\s+)?(?:the\s+)?([a-z][a-z0-9 '-]{0,60})", clean)
    if not match:
        match = re.search(r"\b(?:the|a|an)\s+([a-z][a-z0-9 '-]{0,50})\s+(?:was missing|is missing|was spoiled|was damaged|is spoiled|is damaged)", clean)
    if not match:
        return ""
    item = re.split(r"\b(?:and|but|because|it|for|was|is|cost|price)\b", match.group(1))[0]
    return " ".join(item.split()).strip(" -'\"")


def photo_evidence(text: Any) -> bool:
    clean = " ".join(non_instruction_sentences(text)).lower()
    if re.search(r"\b(no|not|without|haven't|have not|didn't|did not|missing)\b.{0,30}\b(photo|picture|image)\b", clean):
        return False
    return bool(re.search(r"\b(photo|picture|image)\b.{0,50}\b(attached|included|sent|uploaded)\b|"
                         r"\b(attached|included|uploaded)\b.{0,40}\b(photo|picture|image)\b", clean))
