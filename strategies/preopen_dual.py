"""Preopen dual: rest both sides on the *next* market while the current window runs.

Correct flow:
1. During window N, rest both @limit on market N+1 (from N's open).
2. UI shows N+1 orders as sub-info (filled / still open).
3. When one side fills at P, cancel the other and rest it at (1−P) so the pair sums to $1
   (e.g. Up@49 → Down@51). Applies preopen and after handoff.
4. If still one-sided **from halfway onward** (default): buy the winner
   (clear ask ≥ threshold → cover only; else both-way if ask gap). No sell.
   If the **loser** (our held side) ask is **rising**, pause cover and keep
   tracking until it stops rising — then cover if still one-sided.
5. When N+1 becomes current, keep those orders (incl. any reprice) and probe N+2.
"""

import math
import time
from collections import deque

from sim import BaseSim, Order


class PreopenDualSim(BaseSim):
    """Both @limit on next market; hand off into that window; always probe one ahead."""

    strategy = "preopen_dual"
    start_mode = "dual"

    def __init__(self, *args, defend_delta_pct=0.0, defend_max_left_pct=50.0,
                 defend_min_winner_cents=65, defend_profit_cents=1,
                 defend_cover_cap=200, defend=True,
                 defend_loser_rise_cents=2, defend_loser_lookback_sec=15.0,
                 **kwargs):
        kwargs.setdefault("cancel_left_pct", 0.0)
        kwargs.setdefault("stop_loss_seconds", 0)
        kwargs.setdefault("savior_left_pct", 0.0)
        kwargs.setdefault("max_prev_move_pct", 0.0)
        super().__init__(*args, **kwargs)
        self.defend = bool(defend)
        # 0 = any non-zero Δ counts; book (higher ask) is the fallback.
        self.defend_delta_pct = max(0.0, float(defend_delta_pct))
        # Cover only once this % of the window (or less) remains. 50 = from halfway.
        self.defend_max_left_pct = max(0.0, min(100.0, float(defend_max_left_pct)))
        # Winner ask ≥ this → clear winner → cover-buy winner only.
        self.defend_min_winner_cents = max(1, min(99, int(defend_min_winner_cents)))
        self.defend_profit_cents = max(0, int(defend_profit_cents))
        # Max contracts for a single cover/both-way leg (no sell path).
        self.defend_cover_cap = max(self.contracts, int(defend_cover_cap))
        # Pause cover while held/loser ask rose by this many ¢ over lookback.
        self.defend_loser_rise_cents = max(0, int(defend_loser_rise_cents))
        self.defend_loser_lookback_sec = max(1.0, float(defend_loser_lookback_sec))
        self._reset_probe()

    def _reset_probe(self):
        self._probe_start = None  # window_start of the market being probed
        self._probe_end = None
        self._probe_orders: list[Order] = []
        self._probe_placed = False
        self._probe_paired = False  # True after one-fill → complement reprice
        self._probe_pair_note = None
        self._probe_up_at_place = 0.0
        self._probe_down_at_place = 0.0
        self._probe_up_ask = 0.0
        self._probe_down_ask = 0.0
        self._probe_lowest_up = float("inf")
        self._probe_lowest_down = float("inf")
        self._probe_lowest_up_tl = None
        self._probe_lowest_down_tl = None

    def summarize(self):
        rebate = (
            f", maker rebate {self.maker_rebate_pct:.0%}"
            if self.maker_rebate_pct > 0 else ""
        )
        if self.defend:
            half = (
                "from halfway"
                if abs(self.defend_max_left_pct - 50.0) < 1e-9
                else f"when ≤{self.defend_max_left_pct:.0f}% left"
            )
            pause = (
                f"; pause cover if loser↑≥{self.defend_loser_rise_cents}¢/{self.defend_loser_lookback_sec:.0f}s"
                if self.defend_loser_rise_cents > 0 else ""
            )
            defend = (
                f"; one-sided {half}: clear≥{self.defend_min_winner_cents}¢ → cover winner; "
                f"else both-way if ask gap (cap {self.defend_cover_cap}){pause}"
            )
        else:
            defend = "; defend off"
        return (
            f"Preopen dual: rest both @{self.limit_cents}¢ x{self.contracts} on next market; "
            f"on one fill reprice other @ (1−fill) for $1 pair{rebate}{defend}; "
            f"keep resting till end; no cancel "
            f"| capital ${self.capital:.2f} ({self.capital_source})"
        )

    def defend_max_left_seconds(self):
        if not self.defend or self.defend_max_left_pct <= 0:
            return 0.0
        return self.duration * 60 * self.defend_max_left_pct / 100.0

    def cover_contracts(self, first_cost, win_ask):
        """Contracts to flatten cost+profit if winner pays. None if ask too dear / over cap."""
        edge = 1.0 - win_ask
        if edge <= 0.005:
            return None
        profit = self.defend_profit_cents * self.contracts / 100.0
        qty = int(math.ceil((first_cost + profit) / edge - 1e-9))
        if qty <= 0 or qty > self.defend_cover_cap:
            return None
        return qty

    def both_way_contracts(self, first_cost, win_ask, lose_ask):
        """Equal size on winner + extra loser when asks still have a gap (sum < $1)."""
        gap = 1.0 - (win_ask + lose_ask)
        if gap <= 0.005:
            return None
        profit = self.defend_profit_cents * self.contracts / 100.0
        qty = int(math.ceil((first_cost + profit) / gap - 1e-9))
        if qty <= 0 or qty > self.defend_cover_cap:
            return None
        return qty

    def begin_next_probe(self, next_window_start, next_window_end):
        """Start (or keep) probing the market that opens at ``next_window_start``."""
        next_window_start = int(next_window_start)
        next_window_end = int(next_window_end)
        if self._probe_start == next_window_start:
            self._probe_end = next_window_end
            return
        self._reset_probe()
        self._probe_start = next_window_start
        self._probe_end = next_window_end

    def on_next_tick(self, up_ask, down_ask, seconds_to_open):
        """Place/fill on the next market while ``seconds_to_open`` > 0."""
        if self._probe_start is None or seconds_to_open <= 0:
            return
        self._probe_up_ask = up_ask if up_ask > 0 else self._probe_up_ask
        self._probe_down_ask = down_ask if down_ask > 0 else self._probe_down_ask
        if 0.0 < up_ask <= 1.0 and up_ask < self._probe_lowest_up:
            self._probe_lowest_up = up_ask
            self._probe_lowest_up_tl = seconds_to_open
        if 0.0 < down_ask <= 1.0 and down_ask < self._probe_lowest_down:
            self._probe_lowest_down = down_ask
            self._probe_lowest_down_tl = seconds_to_open

        if not self._probe_placed:
            if up_ask <= 0 or down_ask <= 0:
                return
            # Resting limits: never taker-lift on first look — always maker @limit (locks the
            # 2¢ pair edge when both fill at 49¢; earns the UP/DOWN maker rebate).
            self._probe_orders = [
                Order("Up", "main", self.limit, self.contracts, seconds_to_open, fresh=False),
                Order("Down", "main", self.limit, self.contracts, seconds_to_open, fresh=False),
            ]
            self._probe_placed = True
            self._probe_up_at_place = up_ask
            self._probe_down_at_place = down_ask

        asks = {"Up": up_ask, "Down": down_ask}
        for order in self._probe_orders:
            order.check(seconds_to_open, asks[order.side])
        self._maybe_complete_pair(self._probe_orders, seconds_to_open, asks, probe=True)

    @staticmethod
    def _complement_limit(fill_price):
        """Other-side limit so fill + other = $1 (e.g. 49¢ → 51¢)."""
        return round(max(0.01, min(0.99, 1.0 - fill_price)), 4)

    def _maybe_complete_pair(self, orders, remaining, asks, probe=False, state=None):
        """If exactly one main filled: cancel the other and rest it at (1 − fill)."""
        if probe and self._probe_paired:
            return None
        if state is not None and getattr(state, "pair_completed", False):
            return None
        mains = [o for o in orders if o.kind == "main"]
        filled = [o for o in mains if o.filled]
        open_orders = [o for o in mains if not o.filled]
        if len(filled) != 1 or len(open_orders) != 1:
            return None
        first, other = filled[0], open_orders[0]
        new_price = self._complement_limit(first.fill_price)
        old_c = int(round(other.price * 100))
        new_c = int(round(new_price * 100))
        fill_c = int(round(first.fill_price * 100))
        if abs(other.price - new_price) < 1e-9:
            # Already at complement (handed off after probe reprice) — just latch.
            note = None
        else:
            replacement = Order(other.side, "main", new_price, other.contracts, remaining, fresh=False)
            orders.remove(other)
            orders.append(replacement)
            replacement.check(remaining, asks.get(other.side, 0.0))
            note = (
                f"pair_complete_{first.side.lower()}_{fill_c}c_"
                f"reprice_{other.side.lower()}_{old_c}c_to_{new_c}c"
            )
        if probe:
            self._probe_paired = True
            if note:
                self._probe_pair_note = note
        if state is not None:
            state.pair_completed = True
            if note:
                state.note(note)
        return note

    def probe_status(self):
        """Snapshot of the next-window resting pair for the UI (None if not probing)."""
        if self._probe_start is None:
            return None
        sides = {}
        for side in ("Up", "Down"):
            order = next((o for o in self._probe_orders if o.side == side), None)
            if order is None:
                sides[side] = {"status": "waiting", "price_cents": self.limit_cents,
                               "fill_cents": None, "taker": False}
            elif order.filled:
                sides[side] = {
                    "status": "filled",
                    "price_cents": int(round(order.price * 100)),
                    "fill_cents": int(round(order.fill_price * 100)),
                    "taker": bool(order.taker),
                    "fill_time_left": order.fill_time_left,
                }
            else:
                sides[side] = {"status": "open", "price_cents": int(round(order.price * 100)),
                               "fill_cents": None, "taker": False}
        filled = sum(1 for s in sides.values() if s["status"] == "filled")
        if not self._probe_placed:
            summary = "waiting for next book"
        elif filled == 2:
            summary = "preopen_both"
        elif filled == 1:
            which = "up" if sides["Up"]["status"] == "filled" else "down"
            other = sides["Down" if which == "up" else "Up"]
            summary = f"preopen_only_{which}→pair@{other['price_cents']}c"
        else:
            summary = "preopen_none"
        return {
            "window_start": self._probe_start,
            "window_end": self._probe_end,
            "placed": self._probe_placed,
            "paired": self._probe_paired,
            "limit_cents": self.limit_cents,
            "contracts": self.contracts,
            "summary": summary,
            "sides": sides,
            "up_ask": self._probe_up_ask,
            "down_ask": self._probe_down_ask,
            "up_ask_at_place": self._probe_up_at_place if self._probe_placed else None,
            "down_ask_at_place": self._probe_down_at_place if self._probe_placed else None,
        }

    def _fill_reason(self, filled_sides, orders=None):
        if filled_sides == {"Up", "Down"}:
            return "preopen_both"
        if filled_sides == {"Up"}:
            return "preopen_only_up"
        if filled_sides == {"Down"}:
            return "preopen_only_down"
        return "preopen_none"

    def _sync_reason(self, state):
        if getattr(state, "preopen_defended", False):
            return  # keep defend_* reason
        if (state.action_reason or "").startswith("defend_pause_"):
            return  # keep loser-rising pause while still tracking
        reason = self._fill_reason({o.side for o in state.orders if o.kind == "main" and o.filled})
        if reason != state.action_reason:
            state.action_reason = reason
            state.note(reason)

    def _apply_probe_to_state(self, state, duration):
        """Move the next-window probe into this window's resting orders (both legs)."""
        for order in self._probe_orders:
            if order.filled and order.fill_time_left is not None:
                order.fill_time_left = duration + order.fill_time_left
            order.placed_time_left = duration + order.placed_time_left
        # Keep unfilled legs resting through the window — do NOT drop them.
        state.orders = list(self._probe_orders)
        state.placed_time_left = max(
            (o.placed_time_left for o in self._probe_orders), default=float(duration)
        )
        state.up_ask_at_place = self._probe_up_at_place
        state.down_ask_at_place = self._probe_down_at_place
        state.pair_completed = self._probe_paired
        if self._probe_pair_note:
            state.note(self._probe_pair_note)
        if self._probe_lowest_up < float("inf"):
            state.lowest_up = self._probe_lowest_up
            if self._probe_lowest_up_tl is not None:
                state.lowest_up_time_left = duration + self._probe_lowest_up_tl
        if self._probe_lowest_down < float("inf"):
            state.lowest_down = self._probe_lowest_down
            if self._probe_lowest_down_tl is not None:
                state.lowest_down_time_left = duration + self._probe_lowest_down_tl
        return self._fill_reason({o.side for o in state.orders if o.filled})

    def _place_open_limits(self, state, remaining):
        """Rest both @limit on the *current* window (fallback when preopen handoff missed)."""
        remaining = max(1.0, float(remaining))
        state.orders = [
            Order("Up", "main", self.limit, self.contracts, remaining, fresh=False),
            Order("Down", "main", self.limit, self.contracts, remaining, fresh=False),
        ]
        state.placed_time_left = remaining
        state.note("preopen_open_fallback")

    def start_window(self, window_start, window_end, slug, market_id, now=None, skip_reason=None,
                     decision_pending=False):
        state = super().start_window(
            window_start, window_end, slug, market_id, now=now,
            skip_reason=skip_reason, decision_pending=decision_pending,
        )
        duration = window_end - window_start
        now = time.time() if now is None else now
        remaining = max(0.0, window_end - now)
        matched = self._probe_start == int(window_start) and self._probe_placed
        # Probe already aimed at a *later* window (re-entered this window after handoff, or
        # skipped ahead). Keep it so the next market does not lose its resting limits.
        keep_probe = (
            self._probe_start is not None
            and int(self._probe_start) > int(window_start)
        )

        if matched and state.trading:
            reason = self._apply_probe_to_state(state, duration)
        elif matched and not state.trading:
            # Probe existed but window is skipped (no PTB / late join) — drop, don't trade it.
            reason = self._fill_reason({o.side for o in self._probe_orders if o.filled})
            state.notes.append("preopen_probe_dropped_not_trading")
            state.notes.append(reason)
            keep_probe = False
        else:
            if self._probe_start is None:
                state.notes.append("no_preopen_probe")
            elif self._probe_start != int(window_start):
                state.notes.append(
                    f"preopen_probe_mismatch_{self._probe_start}_need_{int(window_start)}"
                )
            elif not self._probe_placed:
                state.notes.append("preopen_probe_not_placed")
            # Not cancelled — handoff missed. Still rest both @limit on this window.
            if state.trading and remaining > 0:
                self._place_open_limits(state, remaining)
                reason = self._fill_reason({o.side for o in state.orders if o.filled})
            else:
                reason = "preopen_none"

        state.action = "preopen_dual"
        state.action_reason = reason
        state.notes.append(reason)

        # Clear probe so run.py can begin the *new* next window — unless it is already
        # probing a later window (keep those limits).
        if not keep_probe:
            self._reset_probe()
        return state

    def _clear_winner(self, state, up_ask, down_ask):
        """Winner near expiry: BTC Δ vs PTB when decisive, else higher ask on the book."""
        move = state.btc_move_pct
        thr = self.defend_delta_pct
        if move is not None:
            if move > thr + 1e-12:
                return "Up", up_ask
            if move < -thr - 1e-12:
                return "Down", down_ask
            # Flat Δ within thr → fall through to book.
        if up_ask <= 0 or down_ask <= 0:
            return None
        if abs(up_ask - down_ask) < 1e-9:
            return None  # tied book — wait
        if up_ask > down_ask:
            return "Up", up_ask
        return "Down", down_ask

    def _record_ask_trail(self, state, remaining, up_ask, down_ask):
        """Keep a short ask history so we can see if the loser is rising."""
        trail = getattr(state, "preopen_ask_trail", None)
        if trail is None:
            trail = deque(maxlen=120)
            state.preopen_ask_trail = trail
        if up_ask <= 0 and down_ask <= 0:
            return
        trail.append((float(remaining), float(up_ask or 0.0), float(down_ask or 0.0)))

    def _loser_ask_rising(self, state, lose_side, lose_ask, remaining):
        """True if held/loser ask rose ≥ threshold over the lookback window."""
        if self.defend_loser_rise_cents <= 0 or lose_ask <= 0:
            return False
        trail = getattr(state, "preopen_ask_trail", None)
        if not trail:
            return False
        # Sample from ~lookback seconds earlier (higher time_left = earlier tick).
        target_left = remaining + self.defend_loser_lookback_sec
        prior = None
        for left, up, down in trail:
            ask = up if lose_side == "Up" else down
            if ask <= 0:
                continue
            if left + 1e-9 >= target_left:
                prior = ask  # keep youngest sample that is still ≥ lookback old
        if prior is None:
            return False  # not enough history yet — don't pause
        return lose_ask - prior >= self.defend_loser_rise_cents / 100.0 - 1e-12

    def _maybe_defend_winner(self, state, remaining, asks):
        """One-sided: clear winner → cover winner only; else both-way if ask gap. Never sell."""
        if not self.defend or getattr(state, "preopen_defended", False):
            return
        if any(o.kind == "hedge" for o in state.orders):
            state.preopen_defended = True
            return
        # Wait until half-window (default 50% left) before covering a one-sided book.
        if self.defend_max_left_pct < 100.0 - 1e-9:
            max_left = self.defend_max_left_seconds()
            if remaining > max_left + 1e-9:
                return
        mains = [o for o in state.orders if o.kind == "main"]
        filled = [o for o in mains if o.filled]
        open_mains = [o for o in mains if not o.filled]
        if len(filled) != 1:
            return
        held = filled[0]
        clear = self._clear_winner(state, asks["Up"], asks["Down"])
        if not clear:
            return
        win_side, win_ask = clear
        if win_side == held.side:
            return  # holding the winner — let it ride
        lose_side = "Down" if win_side == "Up" else "Up"
        lose_ask = asks[lose_side]
        # Loser (our held side) rising → pause cover, keep tracking on later ticks.
        if self._loser_ask_rising(state, lose_side, lose_ask, remaining):
            note = (
                f"defend_pause_loser_rising_{lose_side.lower()}_"
                f"{int(round(lose_ask * 100))}c_left{remaining:.0f}"
            )
            if state.action_reason != note:
                state.note(note)
                state.action_reason = note
            return
        first_cost = held.fill_price * held.contracts
        min_clear = self.defend_min_winner_cents / 100.0
        move = state.btc_move_pct
        d_part = f"d{move:+.3f}" if move is not None else "d_book"
        win_c = int(round(win_ask * 100))

        # --- Clear winner: buy winner only (sized to cover). No sell. ---
        if win_ask >= min_clear - 1e-12:
            qty = self.cover_contracts(first_cost, win_ask)
            if qty is None:
                return  # too dear / over cap — keep resting, try later; never sell
            for other in list(open_mains):
                state.orders.remove(other)
            hedge = Order(win_side, "hedge", win_ask, qty, remaining, fresh=True)
            state.orders.append(hedge)
            hedge.check(remaining, win_ask)
            state.hedge_time_left = remaining
            state.preopen_defended = True
            note = (
                f"defend_cover_{win_side.lower()}_{win_c}c_x{qty}_"
                f"after_{held.side.lower()}_{d_part}_left{remaining:.0f}"
            )
            state.note(note)
            state.action_reason = note
            return

        # --- Not clear: both-way if asks still have a gap (sum < $1). ---
        if lose_ask <= 0:
            return
        qty = self.both_way_contracts(first_cost, win_ask, lose_ask)
        if qty is None:
            return
        for other in list(open_mains):
            state.orders.remove(other)
        # Price to match: lift both at ask while gap remains (sum < 1).
        win_o = Order(win_side, "hedge", win_ask, qty, remaining, fresh=True)
        lose_o = Order(lose_side, "profit", lose_ask, qty, remaining, fresh=True)
        state.orders.append(win_o)
        state.orders.append(lose_o)
        win_o.check(remaining, win_ask)
        lose_o.check(remaining, lose_ask)
        state.hedge_time_left = remaining
        state.preopen_defended = True
        lose_c = int(round(lose_ask * 100))
        note = (
            f"defend_both_{win_side.lower()}_{win_c}c+"
            f"{lose_side.lower()}_{lose_c}c_x{qty}_"
            f"gap{int(round((1 - win_ask - lose_ask) * 100))}c_"
            f"{d_part}_left{remaining:.0f}"
        )
        state.note(note)
        state.action_reason = note

    def _trade_tick(self, state, now, remaining, up_ask, down_ask):
        """Continue filling preopen legs; $1 reprice; cover / both-way defend (no sell).

        Even while ``decision_pending`` (structure/UI refresh), resting legs can still fill.
        """
        if not state.trading or state.cancelled_time_left is not None or state.stop_time_left is not None:
            return
        if state.orders:
            asks = {"Up": up_ask, "Down": down_ask}
            self._record_ask_trail(state, remaining, up_ask, down_ask)
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._maybe_complete_pair(state.orders, remaining, asks, state=state)
            self._maybe_defend_winner(state, remaining, asks)
            # Hedge may lift same tick.
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._sync_reason(state)
        if state.decision_pending:
            return
        super()._trade_tick(state, now, remaining, up_ask, down_ask)

    def _first_orders(self, state, remaining, up_ask, down_ask):
        """Never place a fresh pair after open — only the preopen resting orders."""
        return []
