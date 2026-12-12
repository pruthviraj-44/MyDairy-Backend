"""Bill cycle: how a dairy splits time into farmer bill periods.

The owner chooses it in the app; every phone of the dairy uses it to suggest the next period to bill. Bills themselves
store their own start and end dates, so changing the cycle never changes a bill that was already made, and a one-off
period with any dates can still be billed.

Two kinds:
- {"kind": "days", "starts": [1, 11, 21]}  periods start on these days of every month; each runs to the day before the
  next start (the last one into the next month when the first start is not the 1st). Days 1–28 so every month has them.
  [1, 11, 21] = 10-day cycle (the default), [1, 16] = 15-day, [1] = monthly.
- {"kind": "weekly", "weekday": 0}         7-day periods starting on this weekday (0 = Monday … 6 = Sunday).
"""
from __future__ import annotations

import json

from .errors import DomainError

DEFAULT: dict = {"kind": "days", "starts": [1, 11, 21]}
MAX_STARTS = 10


def _bad(message: str) -> DomainError:
    return DomainError("invalid_bill_cycle", message, 422)


def parse(v) -> dict:
    """Validated, normalised cycle from a request; raises invalid_bill_cycle."""
    if not isinstance(v, dict):
        raise _bad("Choose a bill cycle")
    kind = v.get("kind")
    if kind == "days":
        starts = v.get("starts")
        if not isinstance(starts, list) or not starts or len(starts) > MAX_STARTS:
            raise _bad(f"Choose 1 to {MAX_STARTS} start days")
        if not all(isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 28 for d in starts):
            raise _bad("Start days must be between 1 and 28")
        if len(set(starts)) != len(starts):
            raise _bad("Each start day can be used once")
        return {"kind": "days", "starts": sorted(starts)}
    if kind == "weekly":
        wd = v.get("weekday")
        if not isinstance(wd, int) or isinstance(wd, bool) or not 0 <= wd <= 6:
            raise _bad("Choose the weekday the bill week starts on")
        return {"kind": "weekly", "weekday": wd}
    raise _bad("Bill cycle must be by days of the month or weekly")


def load(text: str | None) -> dict:
    """The stored cycle, or the default when none was set (or the stored value is unreadable)."""
    if not text:
        return dict(DEFAULT)
    try:
        return parse(json.loads(text))
    except (ValueError, DomainError):
        return dict(DEFAULT)
