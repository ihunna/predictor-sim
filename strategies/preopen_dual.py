"""Preopen dual: rest both sides on the *next* market while the current window runs.

Correct flow:
1. During window N, rest both @limit on market N+1 (from N's open).
2. UI shows N+1 orders as sub-info (filled / still open).
3. When one side fills at P, cancel the other and rest it at (1−P) so the pair sums to $1
   (e.g. Up@49 → Down@51). Applies preopen and after handoff.
4. When N+1 becomes current, keep those orders (incl. any reprice) and probe N+2.
"""

from sim import BaseSim, Order


class PreopenDualSim(BaseSim):
    """Both @limit on next market; hand off into that window; always probe one ahead."""

    strategy = "preopen_dual"
    start_mode = "dual"

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("cancel_left_pct", 0.0)
        kwargs.setdefault("stop_loss_seconds", 0)
        kwargs.setdefault("savior_left_pct", 0.0)
        kwargs.setdefault("max_prev_move_pct", 0.0)
        super().__init__(*args, **kwargs)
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
        return (
            f"Preopen dual: rest both @{self.limit_cents}¢ x{self.contracts} on next market; "
            f"on one fill reprice other @ (1−fill) for $1 pair{rebate}; "
            f"keep resting till end; no cancel "
            f"| capital ${self.capital:.2f} ({self.capital_source})"
        )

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
        reason = self._fill_reason({o.side for o in state.orders if o.filled})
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

    def start_window(self, window_start, window_end, slug, market_id, now=None, skip_reason=None,
                     decision_pending=False):
        state = super().start_window(
            window_start, window_end, slug, market_id, now=now,
            skip_reason=skip_reason, decision_pending=decision_pending,
        )
        duration = window_end - window_start
        matched = self._probe_start == int(window_start) and self._probe_placed

        if matched and state.trading:
            reason = self._apply_probe_to_state(state, duration)
        elif matched and not state.trading:
            # Probe existed but window is skipped (no PTB / late join) — drop, don't trade it.
            reason = self._fill_reason({o.side for o in self._probe_orders if o.filled})
            state.notes.append("preopen_probe_dropped_not_trading")
            state.notes.append(reason)
        else:
            reason = "preopen_none"
            if self._probe_start is None:
                state.notes.append("no_preopen_probe")
            elif self._probe_start != int(window_start):
                state.notes.append(
                    f"preopen_probe_mismatch_{self._probe_start}_need_{int(window_start)}"
                )
            elif not self._probe_placed:
                state.notes.append("preopen_probe_not_placed")

        state.action = "preopen_dual"
        state.action_reason = reason
        state.notes.append(reason)

        # Clear probe so run.py can begin the *new* next window immediately after.
        self._reset_probe()
        return state

    def _trade_tick(self, state, now, remaining, up_ask, down_ask):
        """Continue filling any still-open preopen legs; reprice other to (1−fill) after one fill.

        Even while ``decision_pending`` (structure/UI refresh), resting legs can still fill.
        """
        if not state.trading or state.cancelled_time_left is not None or state.stop_time_left is not None:
            return
        if state.orders:
            asks = {"Up": up_ask, "Down": down_ask}
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._maybe_complete_pair(state.orders, remaining, asks, state=state)
            self._sync_reason(state)
        if state.decision_pending:
            return
        super()._trade_tick(state, now, remaining, up_ask, down_ask)

    def _first_orders(self, state, remaining, up_ask, down_ask):
        """Never place a fresh pair after open — only the preopen resting orders."""
        return []
