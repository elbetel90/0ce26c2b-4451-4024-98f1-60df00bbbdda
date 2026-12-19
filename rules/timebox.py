"""Europe/Dublin cutoff calculation and the sole ISO-week formatter."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any

from . import policy


@dataclass(frozen=True)
class TargetBox:
    delivery_day: str
    delivery_date: date
    cutoff_at: datetime
    applies_to_following_week: bool
    timezone: str


class DublinTimezone(tzinfo):
    """Dependency-free Europe/Dublin timezone (EU last-Sunday DST rules)."""

    @staticmethod
    def _last_sunday(year: int, month: int) -> date:
        last = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
        return last - timedelta(days=(last.weekday() + 1) % 7)

    def utcoffset(self, dt):
        return timedelta(hours=1) if self.dst(dt) else timedelta(0)

    def dst(self, dt):
        if dt is None:
            return timedelta(0)
        start = datetime.combine(self._last_sunday(dt.year, 3), time(2, 0))
        end = datetime.combine(self._last_sunday(dt.year, 10), time(2, 0))
        local = dt.replace(tzinfo=None)
        active = start <= local < end
        if local.date() == end.date() and local.hour == 1 and getattr(dt, "fold", 0):
            active = False
        return timedelta(hours=1) if active else timedelta(0)

    def tzname(self, dt):
        return "IST" if self.dst(dt) else "GMT"

    def fromutc(self, dt):
        if dt.tzinfo is not self:
            raise ValueError("fromutc requires this timezone")
        utc = dt.replace(tzinfo=None)
        start = datetime.combine(self._last_sunday(utc.year, 3), time(1, 0))
        end = datetime.combine(self._last_sunday(utc.year, 10), time(1, 0))
        daylight = start <= utc < end
        local = utc + (timedelta(hours=1) if daylight else timedelta(0))
        fold = int(not daylight and utc.date() == end.date() and utc.hour == 1)
        return local.replace(tzinfo=self, fold=fold)


_DUBLIN = DublinTimezone()


def get_timezone(name: str):
    if name == "Europe/Dublin":
        return _DUBLIN
    if name in ("UTC", "GMT", "Etc/UTC"):
        return timezone.utc
    raise ValueError("unsupported timezone: " + str(name))


def iso_week(value: date | datetime) -> str:
    """O9: all service week values use this one ISO-8601 formatter."""
    day = value.date() if isinstance(value, datetime) else value
    year, week, _weekday = day.isocalendar()
    return "%04d-W%02d" % (year, week)


def parse_virtual_now(value: str, timezone: str = policy.KITCHEN_TIME_ZONE) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("virtual_now is required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    zone = get_timezone(timezone)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _local_datetime(value: Any, timezone: str) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed_date = date.fromisoformat(value[:10])
            parsed = datetime.combine(parsed_date, time.min)
        except ValueError:
            return None
    zone = get_timezone(timezone)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _day_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    day = value.strip().lower()[:3]
    return day if day in policy.DELIVERY_WEEKDAYS else None


def resolve_target_box(order: dict[str, Any], virtual_now: str,
                       cutoffs: dict[str, Any] | None = None) -> TargetBox | None:
    """Resolve the next eligible delivery and its kitchen cutoff from returned records."""
    if not isinstance(order, dict):
        return None
    timezone = policy.KITCHEN_TIME_ZONE
    if isinstance(cutoffs, dict) and isinstance(cutoffs.get("tz"), str):
        timezone = cutoffs["tz"]
    elif isinstance(order.get("tz"), str):
        timezone = order["tz"]
    try:
        zone = get_timezone(timezone)
        now = parse_virtual_now(virtual_now, timezone)
    except ValueError:
        return None
    day_key = _day_key(order.get("delivery_day"))
    delivered = _local_datetime(order.get("delivered_at"), timezone)
    if day_key is None and delivered is not None:
        day_num = delivered.weekday()
        day_key = next((key for key, value in policy.DELIVERY_WEEKDAYS.items() if value == day_num), None)
    if day_key is None:
        return None
    if not isinstance(cutoffs, dict):
        cutoffs = policy.SAMPLE_CUTOFFS
    cutoff_spec = cutoffs.get(day_key)
    if not isinstance(cutoff_spec, str):
        return None
    match = re.fullmatch(r"(sun|mon|tue|wed|thu|fri|sat)\s+(\d{1,2}:\d{2})", cutoff_spec.strip().lower())
    if not match:
        return None
    cutoff_weekday = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}[match.group(1)]
    try:
        cutoff_time = time.fromisoformat(match.group(2))
    except ValueError:
        return None

    delivery_weekday = policy.DELIVERY_WEEKDAYS[day_key]
    days_ahead = (delivery_weekday - now.weekday()) % 7
    target_date = now.date() + timedelta(days=days_ahead)
    # If the delivery day is today but already delivered according to the record,
    # the linked order describes the previous box; select the next matching day.
    delivered_raw = order.get("delivered_at")
    delivered_has_time = isinstance(delivered_raw, str) and len(delivered_raw.strip()) > 10
    if delivered is not None and delivered_has_time and delivered <= now and target_date <= now.date():
        target_date += timedelta(days=7)
    days_back = (target_date.weekday() - cutoff_weekday) % 7
    cutoff_date = target_date - timedelta(days=days_back)
    cutoff_at = datetime.combine(cutoff_date, cutoff_time, tzinfo=zone)
    late = now >= cutoff_at if policy.CUTOFF_EQUALITY_IS_CLOSED else now > cutoff_at
    if late:
        target_date += timedelta(days=7)
        cutoff_date += timedelta(days=7)
        cutoff_at = datetime.combine(cutoff_date, cutoff_time, tzinfo=zone)
    return TargetBox(day_key, target_date, cutoff_at, late, timezone)


def parse_customer_week(text: str) -> str | None:
    if not isinstance(text, str):
        return None
    match = re.search(r"\b(\d{4}-W\d{2})\b", text, re.I)
    if match:
        value = match.group(1).upper()
        try:
            year, week = int(value[:4]), int(value[-2:])
            date.fromisocalendar(year, week, 1)
            return value
        except ValueError:
            return None
    match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if match:
        try:
            return iso_week(date.fromisoformat(match.group(1)))
        except ValueError:
            return None
    return None


def last_completed_week(virtual_now: str) -> str:
    now = parse_virtual_now(virtual_now)
    return iso_week(now.date() - timedelta(days=7))
