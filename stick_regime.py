"""UTC-day stick-trend vs return-to-open chop classifier.

HARD_STICK = displacement that sticks (unlock MAIN against).
RETURN_CHOP = moved / whipped but gave it back (lock / pause).
SOFT_STICK / OTHER = in between; latch keeps prior unlock state.

Uses official up/down bars (ptb → final) from the updown CSV, plus an optional
live tip (current BTC) for intraday UI / decide-time refresh.
"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass
from datetime import datetime, timezone


# HARD unlock = real dump/bull, not a mild drift.
# Live-matched MAIN (struct_rsi exact-2, stick latch, flat 55¢): hard_net sweep
#   1.5% n=173 WR62% +$103 · 2.5% n=114 WR66% +$98 · 4% n=55 WR69% +$62 (best EV)
#   5%+ too thin. 1.5% was unlocking chop-grade days.
MIN_BARS = 8
HARD_NET = 4.0
HARD_EFF = 0.10
HARD_GIVEBACK = 0.40
HARD_STICK_MIN = 0.70
HARD_WHIP = 0.5

SOFT_NET = 1.0
SOFT_EFF = 0.08
SOFT_GIVEBACK = 0.50
SOFT_STICK_MIN = 0.60

CHOP_MAX_EXC = 1.0
CHOP_GIVEBACK = 0.50
CHOP_EFF = 0.06
CHOP_WHIP = 0.5
CHOP_NET = 1.0

# Open cross needs ≥0.15% excursion past open before counting a whip.
WHIP_BAND = 0.0015
# Side-stick lookback: ~1h of 5m bars, or 20% of the day so far.
STICK_BARS_FLOOR = 12


def _price(value):
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def utc_day_key(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d")


@dataclass
class StickMetrics:
    net: float = 0.0          # |net %|
    net_s: float = 0.0        # signed net % from day open
    path: float = 0.0
    eff: float = 0.0
    stick: float = 0.0
    giveback: float = 0.0
    whip_h: float = 0.0
    max_exc: float = 0.0
    bars: int = 0
    open_px: float = 0.0
    last_px: float = 0.0
    tag: str = "OTHER"
    unlocked: bool = False

    def values(self) -> str:
        """Measured fields only (no tag/lock) for the Stick UI row."""
        side = "↓" if self.net_s < -1e-9 else "↑" if self.net_s > 1e-9 else "·"
        if self.bars < 8:
            return f"(warming {self.bars}/8 bars)"
        return (f"{side}net={self.net_s:+.2f}% eff={100 * self.eff:.1f}% "
                f"gb={100 * self.giveback:.0f}% stick={100 * self.stick:.0f}% "
                f"whip={self.whip_h:.2f}/h")

    def summary(self) -> str:
        """Compact one-liner: tag + lock + measured values."""
        lock = "UNLOCK" if self.unlocked else "LOCK"
        return f"{self.tag} {lock} {self.values()}"


def day_bars_metrics(bars: list[dict], up_to_ts: int | None = None) -> StickMetrics | None:
    """bars: [{ts, ptb, fp}, ...] for one UTC day, ascending. Optional cut at up_to_ts."""
    xs = bars
    if up_to_ts is not None:
        xs = [x for x in xs if x["ts"] <= up_to_ts]
    if len(xs) < MIN_BARS:
        return None
    o = xs[0]["ptb"]
    if not o:
        return None
    path = sum(abs(x["fp"] - x["ptb"]) / x["ptb"] * 100 for x in xs if x["ptb"])
    last = xs[-1]["fp"]
    net_s = (last - o) / o * 100
    net = abs(net_s)
    eff = net / path if path > 1e-9 else 0.0
    side = 1 if last >= o else -1
    look = max(STICK_BARS_FLOOR, len(xs) // 5)
    last_n = xs[-look:]
    stick = min(1.0, sum(1 for x in last_n if (1 if x["fp"] >= o else -1) == side) / len(last_n))
    max_up = max((x["fp"] - o) / o * 100 for x in xs)
    max_dn = min((x["fp"] - o) / o * 100 for x in xs)
    max_exc = max(abs(max_up), abs(max_dn))
    giveback = 0.0 if max_exc < 1e-9 else 1.0 - net / max_exc
    crosses = 0
    s = 0
    ext = o
    for x in xs:
        px = x["fp"]
        if s == 0:
            if px > o * (1 + WHIP_BAND):
                s, ext = 1, px
            elif px < o * (1 - WHIP_BAND):
                s, ext = -1, px
        elif s == 1:
            ext = max(ext, px)
            if px < o:
                if (ext - o) / o >= WHIP_BAND:
                    crosses += 1
                s = -1 if px < o * (1 - WHIP_BAND) else 0
                ext = px
        else:
            ext = min(ext, px)
            if px > o:
                if (o - ext) / o >= WHIP_BAND:
                    crosses += 1
                s = 1 if px > o * (1 + WHIP_BAND) else 0
                ext = px
    hours = max(0.5, (xs[-1]["ts"] - xs[0]["ts"]) / 3600)
    m = StickMetrics(
        net=net, net_s=net_s, path=path, eff=eff, stick=stick, giveback=giveback,
        whip_h=crosses / hours, max_exc=max_exc, bars=len(xs), open_px=o, last_px=last,
    )
    m.tag = classify_stick(m)
    return m


def classify_stick(m: StickMetrics | None) -> str:
    """HARD_STICK | SOFT_STICK | RETURN_CHOP | OTHER."""
    if m is None:
        return "OTHER"
    if (m.net >= HARD_NET and m.eff >= HARD_EFF and m.giveback <= HARD_GIVEBACK
            and m.stick >= HARD_STICK_MIN and m.whip_h < HARD_WHIP):
        return "HARD_STICK"
    if (m.net >= SOFT_NET and m.eff >= SOFT_EFF and m.giveback <= SOFT_GIVEBACK
            and m.stick >= SOFT_STICK_MIN):
        return "SOFT_STICK"
    if m.max_exc >= CHOP_MAX_EXC and (
            m.giveback >= CHOP_GIVEBACK or m.eff < CHOP_EFF or m.whip_h >= CHOP_WHIP):
        return "RETURN_CHOP"
    if m.net < CHOP_NET and m.eff < SOFT_EFF:
        return "RETURN_CHOP"
    return "OTHER"


class StickRegime:
    """Tracks UTC-day bars + unlock latch for against MAIN."""

    def __init__(self):
        self.bars: dict[int, dict] = {}  # window_start -> {ts, ptb, fp}
        self._day: str | None = None
        self.unlocked = False
        self.last: StickMetrics | None = None

    def load_updown(self, path: str) -> int:
        """Load absolute window prices from an updown CSV. Returns bars added."""
        if not path or not os.path.isfile(path):
            return 0
        n = 0
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    ts = int(float(row["Time stamp"]))
                except (KeyError, TypeError, ValueError):
                    continue
                ptb, fp = _price(row.get("price_to_beat")), _price(row.get("final_price"))
                if ptb and fp:
                    self.record(ts, ptb, fp)
                    n += 1
        self.refresh()
        return n

    def record(self, window_start: int, start_price: float, end_price: float):
        if start_price and end_price:
            self.bars[int(window_start)] = {
                "ts": int(window_start), "ptb": float(start_price), "fp": float(end_price),
            }

    def _bars_for_day(self, day: str) -> list[dict]:
        # Snapshot values: settle thread may record() while the UI tick refreshes.
        out = [b for b in list(self.bars.values()) if utc_day_key(b["ts"]) == day]
        out.sort(key=lambda x: x["ts"])
        return out

    def refresh(self, now_ts: int | None = None, live_price: float | None = None) -> StickMetrics | None:
        """Recompute metrics for the current (or given) UTC day; update unlock latch."""
        if now_ts is None:
            keys = list(self.bars)
            now_ts = max(keys) if keys else int(datetime.now(timezone.utc).timestamp())
        day = utc_day_key(now_ts)
        if self._day != day:
            self._day = day
            self.unlocked = False
        xs = self._bars_for_day(day)
        # Live tip: provisional bar at now using day open as ptb (or last ptb).
        if live_price and live_price > 0 and xs:
            tip = {"ts": int(now_ts), "ptb": xs[-1]["ptb"], "fp": float(live_price)}
            # Don't double-count if last bar is the same window.
            if xs[-1]["ts"] == tip["ts"]:
                xs = xs[:-1] + [tip]
            else:
                xs = xs + [tip]
        elif live_price and live_price > 0 and not xs:
            # Too early for metrics; need day open — skip until first settled bar.
            pass
        m = day_bars_metrics(xs, up_to_ts=None)
        if m is None:
            self.last = StickMetrics(tag="OTHER", unlocked=self.unlocked, bars=len(xs))
            return self.last
        if m.tag == "HARD_STICK":
            self.unlocked = True
        elif m.tag == "RETURN_CHOP":
            self.unlocked = False
        m.unlocked = self.unlocked
        m.tag = m.tag  # already set
        self.last = m
        return m

    def allow_against_main(self) -> bool:
        """True when MAIN (struct_rsi) may trade: HARD_STICK unlock latch.

        Too few bars (< MIN_BARS) → allow (do not invent a lock on thin data).
        """
        m = self.last
        if m is None or m.bars < MIN_BARS:
            return True
        return bool(self.unlocked)
