"""Dual intensity from consecutive both-cheap windows.

A window is a **dual** when both sides printed cheap (lowest ask ≤ detect cents).

Take the last ``lookback`` windows (default **12**), oldest → newest.
**Strength = tip run**: consecutive duals ending at the newest window.
A dual streak only in the past (then one-sided) does **not** count — tip is 0.

``max_run`` is still tracked for display (longest streak anywhere in the 12).

Labels: NONE=0, LOW=1, MED=2–3, HIGH≥4.
Default gate need = 2 (need tip ≥ 2).
"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field


DEFAULT_LOOKBACK = 12
DEFAULT_RUN_NEED = 2


def lookback_for_duration(duration_minutes: int) -> int:
    """Default dual lookback: always 12 windows (duration ignored)."""
    return DEFAULT_LOOKBACK


def lookback_for_hours(hours: float, duration_minutes: int) -> int:
    """Bars covering the last ``hours`` of this duration (min 1)."""
    d = max(1, int(duration_minutes))
    return max(1, int(round(float(hours) * 60 / d)))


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
    if 0 < v <= 1.0:
        return v * 100
    return v


def _sequences(flags: list[bool]) -> list[int]:
    """Lengths of consecutive dual runs (including lone duals)."""
    seqs: list[int] = []
    cur = 0
    for d in flags:
        if d:
            cur += 1
        elif cur:
            seqs.append(cur)
            cur = 0
    if cur:
        seqs.append(cur)
    return seqs


def _max_run(seqs: list[int]) -> int:
    return max(seqs) if seqs else 0


def _tip_run(flags: list[bool]) -> int:
    """Consecutive duals at the newest end (strength)."""
    run = 0
    for d in reversed(flags):
        if not d:
            break
        run += 1
    return run


def _label(strength: int, known: int) -> str:
    if known <= 0:
        return "—"
    if strength <= 0:
        return "NONE"
    if strength <= 1:
        return "LOW"
    if strength <= 3:
        return "MED"
    return "HIGH"


@dataclass
class DualStats:
    count: int = 0  # duals in lookback
    known: int = 0
    lookback: int = DEFAULT_LOOKBACK
    rate: float = 0.0  # count/known (secondary)
    run: int = 0  # tip streak (ending now) = strength
    max_run: int = 0  # longest streak anywhere in lookback (display)
    seqs: list[int] = field(default_factory=list)
    need: int = DEFAULT_RUN_NEED
    label: str = "—"

    @property
    def strength(self) -> int:
        """Tip run: consecutive duals at the newest end of lookback."""
        return self.run

    def seqs_text(self) -> str:
        """e.g. ``2+2+1`` for display only."""
        if not self.seqs:
            return "—"
        return "+".join(str(n) for n in self.seqs)

    def summary(self) -> str:
        if self.known <= 0:
            return f"(warming 0/{self.lookback})"
        return (
            f"strength {self.strength}/{self.lookback}  tip  "
            f"{self.label}  max {self.max_run}  ({self.count} duals)"
        )


def skip_reason_for_run(stats: DualStats, need: int) -> str | None:
    """Skip unless tip dual streak ≥ ``need`` (0 = gate off)."""
    if need is None or int(need) <= 0:
        return None
    need = int(need)
    if stats.known <= 0:
        return f"dual_strength_warming_0_{stats.lookback}"
    if stats.known < need:
        return f"dual_strength_warming_{stats.known}_{stats.lookback}_need_{need}"
    if stats.strength < need:
        return (
            f"dual_strength_{stats.label.lower()}_{stats.strength}_"
            f"tip_need_{need}_in_{stats.lookback}"
        )
    return None


def skip_reason_for_rate(stats: DualStats, min_rate: float) -> str | None:
    """Deprecated alias → tip-strength gate."""
    if min_rate is None or float(min_rate) <= 0:
        return None
    need = max(1, int(round(float(min_rate) * stats.lookback))) if stats.lookback else 1
    return skip_reason_for_run(stats, need)


class DualOccurrence:
    """Tracks per-window dual flags; strength = tip consecutive dual streak."""

    def __init__(self, limit_cents: int = 30, lookback: int = DEFAULT_LOOKBACK,
                 duration_minutes: int | None = None, need: int = DEFAULT_RUN_NEED):
        self.limit_cents = int(limit_cents)
        if duration_minutes is not None:
            lookback = lookback_for_duration(duration_minutes)
        self.lookback = max(1, int(lookback))
        self.need = max(0, int(need))
        self.flags: dict[int, bool] = {}
        self.last: DualStats | None = None

    def set_limit(self, limit_cents: int):
        self.limit_cents = int(limit_cents)

    def set_duration(self, duration_minutes: int):
        self.lookback = lookback_for_duration(duration_minutes)

    def set_lookback(self, lookback: int):
        self.lookback = max(1, int(lookback))

    def set_need(self, need: int):
        self.need = max(0, int(need))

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
        """Recompute tip strength (+ max streak for display) in last lookback windows."""
        keys = sorted(self.flags)
        if now_ts is not None:
            keys = [k for k in keys if k <= int(now_ts)]
        recent = keys[-self.lookback:]
        flags = [self.flags[k] for k in recent]
        if live_dual is not None:
            flags = (flags + [bool(live_dual)])[-self.lookback:]
        known = len(flags)
        count = sum(1 for d in flags if d)
        rate = count / known if known else 0.0
        seqs = _sequences(flags)
        tip = _tip_run(flags)
        stats = DualStats(
            count=count, known=known, lookback=self.lookback, rate=rate,
            run=tip, max_run=_max_run(seqs), seqs=seqs, need=self.need,
            label=_label(tip, known),
        )
        self.last = stats
        return stats
