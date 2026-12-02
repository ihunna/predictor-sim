"""Rolling dual-occurrence rate for dual-related strategies.

A window is a **dual** when both sides printed cheap (lowest ask ≤ limit cents) —
the market regime where both Up and Down were fillable at the dual limit.

``count`` = duals in the lookback. ``intensity`` = dual rate (0–1) over known
windows in that lookback; UI labels HIGH / MED / LOW from that rate.
"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass


# Live-matched: 5m L=12 best (~1h); 15m L=8 (~2h); 60m L=4 floor (~4h).
DEFAULT_LOOKBACK = 12
LOOKBACK_BY_DURATION = {5: 12, 15: 8, 60: 4}
HIGH_RATE = 0.40
MED_RATE = 0.20


def lookback_for_duration(duration_minutes: int) -> int:
    """Rolling dual-regime window length in bars for this duration."""
    d = int(duration_minutes)
    if d in LOOKBACK_BY_DURATION:
        return LOOKBACK_BY_DURATION[d]
    # ~1h of bars, floored like 60m.
    return max(4, int(round(60 / max(1, d))))


def _cents(value):
    """Parse ask price to cents. ``1¢`` → 1; ``0.30`` / 0.30 → 30; bare ``30`` → 30."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw.upper() in ("N/A", "NA", "NONE", "INF", "INFINITY"):
        return None
    had_cent = "¢" in raw
    s = raw.replace("¢", "").replace("$", "").replace(",", "").strip()
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    if had_cent:
        return v
    # Live state / trades sometimes store 0–1 fractions (0.30 = 30¢). Do not treat
    # integer "1" from "1¢" (already handled) or bare cents like 30 as fractions.
    if 0 < v <= 1.0:
        return v * 100
    return v


@dataclass
class DualStats:
    count: int = 0
    known: int = 0
    lookback: int = DEFAULT_LOOKBACK
    rate: float = 0.0
    run: int = 0  # consecutive duals ending at the newest known window
    label: str = "—"

    def summary(self) -> str:
        if self.known <= 0:
            return f"(warming 0/{self.lookback})"
        return (f"{self.count}/{self.known}  {100 * self.rate:.0f}%  {self.label}"
                + (f"  run {self.run}" if self.run > 0 else ""))


def _label(rate: float, known: int) -> str:
    if known <= 0:
        return "—"
    if rate >= HIGH_RATE:
        return "HIGH"
    if rate >= MED_RATE:
        return "MED"
    if rate > 0:
        return "LOW"
    return "NONE"


class DualOccurrence:
    """Tracks per-window dual flags; thread-safe snapshots for UI ticks."""

    def __init__(self, limit_cents: int = 30, lookback: int = DEFAULT_LOOKBACK,
                 duration_minutes: int | None = None):
        self.limit_cents = int(limit_cents)
        if duration_minutes is not None:
            lookback = lookback_for_duration(duration_minutes)
        self.lookback = max(1, int(lookback))
        self.flags: dict[int, bool] = {}  # window_start -> was dual
        self.last: DualStats | None = None

    def set_limit(self, limit_cents: int):
        self.limit_cents = int(limit_cents)

    def set_duration(self, duration_minutes: int):
        self.lookback = lookback_for_duration(duration_minutes)

    def record(self, window_start: int, lowest_up, lowest_down):
        """Record whether both sides ≤ limit (None lows → skip / unknown)."""
        up = _cents(lowest_up)
        dn = _cents(lowest_down)
        if up is None or dn is None:
            return
        self.flags[int(window_start)] = (up <= self.limit_cents + 1e-9
                                         and dn <= self.limit_cents + 1e-9)

    def record_bool(self, window_start: int, is_dual: bool):
        self.flags[int(window_start)] = bool(is_dual)

    def load_updown(self, path: str) -> int:
        """Seed from updown CSV (``Time stamp``, ``lowest_up``, ``lowest_down``)."""
        if not path or not os.path.isfile(path):
            return 0
        n = 0
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    start = int(float(row.get("Time stamp") or row.get("window_start")))
                except (KeyError, TypeError, ValueError):
                    continue
                before = len(self.flags)
                self.record(start, row.get("lowest_up"), row.get("lowest_down"))
                if len(self.flags) > before:
                    n += 1
        self.refresh()
        return n

    def load_trades(self, path: str) -> int:
        """Optional seed from a trades CSV (lowest_up / lowest_down columns)."""
        if not path or not os.path.isfile(path):
            return 0
        n = 0
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    start = int(float(row["window_start"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if start in self.flags:
                    continue
                before = len(self.flags)
                self.record(start, row.get("lowest_up"), row.get("lowest_down"))
                if len(self.flags) > before:
                    n += 1
        self.refresh()
        return n

    def refresh(self, now_ts: int | None = None, live_dual: bool | None = None) -> DualStats:
        """Recompute rolling count/intensity. Optional live tip for the open window."""
        keys = sorted(self.flags)
        if now_ts is not None:
            keys = [k for k in keys if k <= int(now_ts)]
        recent = keys[-self.lookback:]
        flags = [self.flags[k] for k in recent]
        if live_dual is not None:
            # Provisional current window (not yet settled).
            flags = (flags + [bool(live_dual)])[-self.lookback:]
        known = len(flags)
        count = sum(1 for d in flags if d)
        rate = count / known if known else 0.0
        run = 0
        for d in reversed(flags):
            if not d:
                break
            run += 1
        stats = DualStats(
            count=count, known=known, lookback=self.lookback, rate=rate,
            run=run, label=_label(rate, known),
        )
        self.last = stats
        return stats
