"""Dual intensity from consecutive both-cheap windows.

A window is a **dual** when both sides printed cheap (lowest ask ≤ detect cents).

Lookback = last ``lookback`` **settled** windows only (default **12**), oldest → newest.
The **current** in-progress window is never included.

**Strength** is tip-weighted: each dual at index ``i`` (0=oldest) adds ``(i+1)²``,
then ``round(sum / n²)``. Duals near the newest end raise strength more than the
same duals at the bottom. Used to decide whether to trade / place preopen on the
**next** window.

Also tracks tip run (consecutive duals at newest end) and max streak for display.

Labels: NONE=0, LOW=1, MED=2–3, HIGH≥4.
Default gate need = 2.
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
    """Consecutive duals at the newest end."""
    run = 0
    for d in reversed(flags):
        if not d:
            break
        run += 1
    return run


def _tip_weighted_strength(flags: list[bool]) -> int:
    """Tip-heavy dual score over settled lookback (excludes current by construction).

    Oldest dual weight 1² … newest weight n²; strength = round(sum / n²).
    Examples (n=12): tip pair → ~2; bottom pair → 0; tip-heavy beats bottom-heavy.
    """
    n = len(flags)
    if n <= 0:
        return 0
    total = sum((i + 1) ** 2 for i, d in enumerate(flags) if d)
    return int(round(total / (n * n)))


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
    rate: float = 0.0
    run: int = 0  # tip streak (display)
    max_run: int = 0  # longest streak anywhere (display)
    strength_value: int = 0  # tip-weighted strength (gate)
    seqs: list[int] = field(default_factory=list)
    need: int = DEFAULT_RUN_NEED
    label: str = "—"

    @property
    def strength(self) -> int:
        """Tip-weighted dual strength (settled lookback only)."""
        return self.strength_value

    def seqs_text(self) -> str:
        if not self.seqs:
            return "—"
        return "+".join(str(n) for n in self.seqs)

    def summary(self) -> str:
        if self.known <= 0:
            return f"(warming 0/{self.lookback})"
        return (
            f"strength {self.strength}/{self.lookback}  "
            f"{self.label}  tip {self.run}  max {self.max_run}  "
            f"({self.count} duals)"
        )


def skip_reason_for_run(stats: DualStats, need: int) -> str | None:
    """Skip unless tip-weighted strength ≥ ``need`` (0 = gate off)."""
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
            f"need_{need}_in_{stats.lookback}"
        )
    return None


def skip_reason_for_rate(stats: DualStats, min_rate: float) -> str | None:
    """Deprecated alias → tip-weighted strength gate."""
    if min_rate is None or float(min_rate) <= 0:
        return None
    need = max(1, int(round(float(min_rate) * stats.lookback))) if stats.lookback else 1
    return skip_reason_for_run(stats, need)


class DualOccurrence:
    """Settled-window dual flags; strength tip-weighted over last lookback (no current)."""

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
        """Strength from last lookback **settled** windows only (never the current).

        ``live_dual`` is ignored — current window must not affect placement strength.
        When ``now_ts`` is the current window start, only windows **strictly before**
        it are used (last 12 − current).
        """
        keys = sorted(self.flags)
        if now_ts is not None:
            # Exclude current window start and anything newer.
            keys = [k for k in keys if k < int(now_ts)]
        recent = keys[-self.lookback:]
        flags = [self.flags[k] for k in recent]
        known = len(flags)
        count = sum(1 for d in flags if d)
        rate = count / known if known else 0.0
        seqs = _sequences(flags)
        tip = _tip_run(flags)
        strength = _tip_weighted_strength(flags)
        stats = DualStats(
            count=count, known=known, lookback=self.lookback, rate=rate,
            run=tip, max_run=_max_run(seqs), strength_value=strength,
            seqs=seqs, need=self.need, label=_label(strength, known),
        )
        self.last = stats
        return stats
