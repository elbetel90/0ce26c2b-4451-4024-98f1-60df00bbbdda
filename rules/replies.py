"""Short customer messages that cite the rule and clearly describe money outcomes."""
from __future__ import annotations

from .amounts import format_money
from .policy import REPLY_SIGNATURE


def signed(text: str) -> str:
    return (text.strip() + "\n" + REPLY_SIGNATURE)[:2000]


def pending(text: str, reason: str) -> str:
    return signed("Thanks for letting us know. " + text.strip() + " " + reason.strip())


def completed_action(intent: str, week: str | None = None, date_text: str | None = None,
                     late: bool = False) -> str:
    target = (" for week " + week) if week else ((" for " + date_text) if date_text else "")
    if late:
        prefix = "The kitchen cutoff had passed, so this applies to the following eligible box"
        target = (" (" + week + ")") if week else ((" (" + date_text + ")") if date_text else "")
    else:
        prefix = "We've updated the requested box"
    if intent == "skip":
        detail = "We've skipped the box" + target + " under the skip rule."
    elif intent == "pause":
        detail = "We've paused the subscription until " + (week or "the recorded resume week") + " under the pause rule."
    elif intent == "cancel":
        detail = "We've cancelled future subscription boxes under the cancellation rule; a box past its packing cutoff still ships and is not automatically refunded."
    elif intent == "swap":
        detail = "We've changed the next box to your requested meal under the next-box and allergen-safety rules."
    elif intent == "address_change":
        detail = "We've updated the address on the linked order only under the address-change rule."
    else:
        detail = "We've completed the requested change."
    if late and intent not in ("cancel", "pause"):
        detail = prefix + target + ". " + detail
    return signed("Thanks — " + detail)


def money_completed(kind: str, amount: int, requested: int, currency: str = "EUR",
                    capped: bool = False, gift_card: bool = False,
                    damaged: bool = False, approval: bool = False,
                    amount_source: str = "recorded item amount",
                    approval_limit: str = "EUR 300.00") -> str:
    money = format_money(amount, currency)
    requested_text = format_money(requested, currency)
    if kind == "credit":
        move = "issued " + money + " as store credit"
        rule = "the spoiled/damaged-item store-credit rule" if damaged else "the missing-item meal-price and gift-card payout rules"
    else:
        move = "refunded " + money + " to your card"
        rule = "the missing-item card-refund-at-meal-price rule"
    text = "Thanks for letting us know. We " + move + " under " + rule + "; the amount follows the " + amount_source + " rule."
    if capped and amount < requested:
        kept = requested - amount
        text += " The remaining " + format_money(kept, currency) + " of the claim was already refunded or credited, so it was not paid again (remaining-balance cap rule)."
    else:
        text += " " + format_money(0, currency) + " was kept or charged for this claim."
    if damaged:
        text += " Damaged is treated as spoiled, store credit requires a photo, and the 7-day contact window applies (damaged-item/photo/window rules)."
    if approval:
        text += " The " + money + " amount was approved before payment under the " + approval_limit + " approval rule."
    return signed(text)


def waiting_for_price(order_id: str) -> str:
    return pending("We couldn't verify a recorded meal price for order " + order_id + ".",
                   "Under the meal-price rule €0.00 was refunded, credited, or charged; we've asked our accounts team to confirm the price.")


def waiting_for_photo() -> str:
    return pending("Could you send a clear photo of the spoiled or damaged item?",
                   "Under the photo rule €0.00 was refunded, credited, or charged while we wait.")


def waiting_for_approval(amount: int, currency: str = "EUR") -> str:
    return pending("Our accounts team is reviewing " + format_money(amount, currency) + ".",
                   "The EUR 300.00 approval rule means no money has been refunded, credited, or charged yet.")


def handoff(message: str, rules: str) -> str:
    return pending(message, rules + " No money was refunded, credited, or charged while this is checked.")


def rejected_final_sale() -> str:
    return signed("Thanks for letting us know. This order is marked final sale, so the final-sale rule allows no refund or store credit; €0.00 was refunded, credited, or charged.")


def rejected_old_claim(days: int) -> str:
    return signed("Thanks for contacting us. The public 7-day contact window has passed for this order, so €0.00 was refunded, credited, or charged under that window rule.")


def approval_rejected(amount: int, currency: str = "EUR") -> str:
    return signed("Our accounts team did not approve " + format_money(amount, currency) + ". No refund, credit, or charge was made under the approval rule; we'll have a person review the claim.")
