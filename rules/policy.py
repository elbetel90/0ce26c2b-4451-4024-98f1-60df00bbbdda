"""Central policy values. Each constant documents its source in mold.json."""

# U15/U16: Declan's confirmed delivery days and kitchen cutoffs; sample fallback U16.
DELIVERY_WEEKDAYS = {"tue": 1, "thu": 3, "sat": 5}  # Python weekday: Monday=0.
# C2: the change order moved Thursday's cutoff from Tuesday 18:00 to Tuesday 12:00.
EARLIER_SAMPLE_CUTOFFS = {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
SAMPLE_CUTOFFS = {"tue": "sun 18:00", "thu": "tue 12:00", "sat": "thu 18:00"}
KITCHEN_TIME_ZONE = "Europe/Dublin"
CUTOFF_LOCAL_TIME = "18:00"

# C2: tickets opened at or after this instant follow the change order.
CHANGE_ORDER_AT = "2026-03-10T13:00:00Z"
CHANGED_THURSDAY_CUTOFF = "tue 12:00"
EARLIER_THURSDAY_CUTOFF = "tue 18:00"

# U22: Aoife's approval threshold; O2 applies this to both refunds and credits.
APPROVAL_LIMIT_CENTS = 30000
# C2: for missing-item refunds only, approval is needed when the amount is over EUR 20.
MISSING_APPROVAL_LIMIT_CENTS = 2000
MISSING_APPROVAL_LIMIT_IS_EXCLUSIVE = True
# C2: spoiled items with a photo are refunded to the card instead of credited.
CHANGED_SPOILED_PAYOUT = "refund"
EARLIER_SPOILED_PAYOUT = "credit"
APPROVAL_CHANNEL = "accounts"  # team chat channel names omit '#'.

# O1: no record-provided single-meal price means ask Aoife; never divide an order total.
MEAL_PRICE_FALLBACK = "handoff"

# O2: only refunds/credits at or above the threshold require approval.
APPROVE_HIGH_VALUE_REFUNDS_AND_CREDITS = True
ROUTINE_SUBSCRIPTION_ACTIONS_REQUIRE_APPROVAL = False

# O3: the default decision for the two order flags.
FINAL_SALE_PAYOUT_ALLOWED = False
GIFT_CARD_REFUND_AS_CREDIT = True

# O4: default decision for damaged claims and public 7-day contact rule.
DAMAGED_IS_SPOILED = True
CONTACT_WINDOW_DAYS = 7

# O5: cancellation stops future eligible boxes and does not refund automatically.
CANCEL_REFUNDS_PACKED_BOX = False
CANCEL_AFTER_CUTOFF_APPLIES_TO_FOLLOWING_BOX = True

# O6: swap is limited to the next box; allergen status must be verified.
SWAP_NEXT_BOX_ONLY = True
UNKNOWN_ALLERGEN_MAPPING_IS_SAFE = False

# O7: exactly at cutoff is closed.
CUTOFF_EQUALITY_IS_CLOSED = True

# O8 plus the more specific per-claim rule in the delivery instructions.
MERGE_SAME_OPEN_ORDER_AND_CLAIM = True

# O9: ISO year-week values; O10 is capped only when a record gives the value.
WEEK_FORMAT = "iso"
CAP_RECORDED_PAYOUT_AT_REMAINING = True

# User's more specific claim rule: a customer-stated amount above either cap is handed off.
HANDOFF_CUSTOMER_AMOUNT_ABOVE_CAP = True
PART_CLAIM_NEAR_TOTAL_PERCENT = 90

# O11: up to three total attempts, same key and arguments.
PAYMENT_MAX_ATTEMPTS = 3
OTHER_TOOL_MAX_ATTEMPTS = 3
RETRY_INITIAL_SECONDS = 0.2
RETRY_MAX_SECONDS = 2.0

# U12: customer reply signature.
REPLY_SIGNATURE = "The Larkspur Pantry team"
