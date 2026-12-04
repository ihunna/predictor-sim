"""Preopen dual: rest both on the *next* market; ladder the open leg.

Correct flow:
1. During window N, rest both @limit (default 40¢) on market N+1 (ahead — preopen).
2. UI shows N+1 orders as sub-info (filled / still open).
3. **No** early 1−P reprice. One-sided → ladder open leg 45→50→55→60:
   first rung at **half** ``ladder_step_seconds``, then every full step.
4. Cancel both if **neither** side filled by ``cancel_left_pct`` (default **67%** left).
5. **No** late cover / sized buy.
6. When N+1 becomes current, keep those orders and probe N+2.
"""

import time

from logs import format_time
from sim import BaseSim, Order
from strategies.dual import dual_cancel_left_pct


class PreopenDualSim(BaseSim):
    """Both @limit on next market; hand off; ladder open leg. No cover."""

    strategy = "preopen_dual"
    start_mode = "dual"

    def __init__(self, *args, defend=True,
                 ladder_step_seconds=10.0, ladder_top_cents=60, **kwargs):
        if "cancel_left_pct" not in kwargs:
            duration = args[1] if len(args) > 1 else 5
            kwargs["cancel_left_pct"] = dual_cancel_left_pct(duration)
        kwargs.setdefault("stop_loss_seconds", 0)
        kwargs.setdefault("savior_left_pct", 0.0)
        kwargs.setdefault("max_prev_move_pct", 0.0)
        # Drop obsolete kwargs from older CLIs.
        kwargs.pop("face_cover_pct", None)
        kwargs.pop("cover_cap", None)
        kwargs.pop("defend_delta_pct", None)
        kwargs.pop("ladder_start_pct", None)
        super().__init__(*args, **kwargs)
        self.defend = bool(defend)
        self.ladder_step_seconds = max(1.0, float(ladder_step_seconds))
        self.ladder_top_cents = max(self.limit_cents + 1, min(95, int(ladder_top_cents)))
        self._reset_probe()

    def _reset_probe(self):
        self._probe_start = None
        self._probe_end = None
        self._probe_orders: list[Order] = []
        self._probe_placed = False
        self._probe_up_at_place = 0.0
        self._probe_down_at_place = 0.0
        self._probe_up_ask = 0.0
        self._probe_down_ask = 0.0
        self._probe_lowest_up = float("inf")
        self._probe_lowest_down = float("inf")
        self._probe_lowest_up_tl = None
        self._probe_lowest_down_tl = None

    def ladder_rungs(self):
        """Prices (dollars) above limit up through ladder_top (e.g. 40 → 45,50,55,60)."""
        rungs = []
        for cents in range(self.limit_cents + 5, self.ladder_top_cents + 1, 5):
            rungs.append(round(cents / 100.0, 4))
        return rungs

    def ladder_step_interval(self):
        return self.ladder_step_seconds

    def summarize(self):
        rebate = (
            f", maker rebate {self.maker_rebate_pct:.0%}"
            if self.maker_rebate_pct > 0 else ""
        )
        rungs = [f"{int(r * 100)}" for r in self.ladder_rungs()]
        half = self.ladder_step_seconds / 2.0
        ladder = (
            f"; one-sided: ladder open {'→'.join(rungs)}¢ at {half:.0f}s then every "
            f"{self.ladder_step_seconds:.0f}s; no cover"
            if self.defend and rungs else "; ladder off"
        )
        cancel = (
            f"; cancel no-fill @{format_time(self.cancel_left_seconds())} left"
            if self.cancel_left_pct > 0 else "; never cancel"
        )
        dual_gate = (
            f"; dual strength≥{self.dual_run_need} (tip-weighted last "
            f"{self.dual_run_windows} settled)"
            if self.dual_run_need > 0 else ""
        )
        return (
            f"Preopen dual: rest both @{self.limit_cents}¢ x{self.contracts} on next market"
            f"{rebate}{ladder}{cancel}{dual_gate}; no early 1−P reprice "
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
        """Place/fill on the next market while ``seconds_to_open`` > 0. No 1−P reprice."""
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
            # Gate next-window place on tip-weighted strength of last 12 settled
            # (excludes current): now_ts = next start → keys strictly before next.
            if self.dual_rate_skip_reason(now_ts=self._probe_start):
                return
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
        self._maybe_ladder_orders(self._probe_orders, seconds_to_open, asks, note_fn=None)
        for order in self._probe_orders:
            order.check(seconds_to_open, asks[order.side])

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
            summary = f"preopen_only_{which}@{other['price_cents']}c"
        else:
            summary = "preopen_none"
        return {
            "window_start": self._probe_start,
            "window_end": self._probe_end,
            "placed": self._probe_placed,
            "paired": False,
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
        reason_now = state.action_reason or ""
        if reason_now.startswith("ladder_"):
            return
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
        state.orders = list(self._probe_orders)
        state.placed_time_left = max(
            (o.placed_time_left for o in self._probe_orders), default=float(duration)
        )
        state.up_ask_at_place = self._probe_up_at_place
        state.down_ask_at_place = self._probe_down_at_place
        state.pair_completed = False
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
        keep_probe = (
            self._probe_start is not None
            and int(self._probe_start) > int(window_start)
        )

        if matched and state.trading:
            reason = self._apply_probe_to_state(state, duration)
        elif matched and not state.trading:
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
            if state.trading and remaining > 0:
                self._place_open_limits(state, remaining)
                reason = self._fill_reason({o.side for o in state.orders if o.filled})
            else:
                reason = "preopen_none"

        state.action = "preopen_dual"
        state.action_reason = reason
        state.notes.append(reason)
        state.ladder_rung_cents = self.limit_cents

        if not keep_probe:
            self._reset_probe()
        return state

    def _one_sided_orders(self, orders):
        mains = [o for o in orders if o.kind == "main"]
        filled = [o for o in mains if o.filled]
        open_mains = [o for o in mains if not o.filled]
        if len(filled) != 1 or len(open_mains) != 1:
            return None
        return filled[0], open_mains[0]

    def _one_sided(self, state):
        return self._one_sided_orders(state.orders)

    def _maybe_ladder_orders(self, orders, remaining, asks, note_fn=None):
        """Step the open main up the ladder while one-sided.

        First rung at half interval after fill, then every full ``ladder_step_seconds``.
        """
        if not self.defend or remaining <= 0:
            return None
        rungs = self.ladder_rungs()
        if not rungs:
            return None
        pair = self._one_sided_orders(orders)
        if not pair:
            return None
        held, open_main = pair
        if held.fill_time_left is None:
            return None
        interval = self.ladder_step_interval()
        half = interval / 2.0
        # Elapsed since fill: works for preopen (sto stamps) and after handoff
        # (fill_left rewritten to duration+sto, remaining counts down the window).
        elapsed = max(0.0, float(held.fill_time_left) - float(remaining))
        if elapsed + 1e-9 < half:
            return None  # wait half-interval before first rung
        # step 0 at half, step 1 at half+interval, …
        step = int((elapsed - half) / interval)
        step = min(len(rungs) - 1, step)
        target = rungs[step]
        if open_main.price + 1e-9 >= target:
            return None
        old_c = int(round(open_main.price * 100))
        new_c = int(round(target * 100))
        replacement = Order(open_main.side, "main", target, open_main.contracts, remaining, fresh=False)
        orders.remove(open_main)
        orders.append(replacement)
        replacement.check(remaining, asks.get(open_main.side, 0.0))
        note = (
            f"ladder_{open_main.side.lower()}_{old_c}c_to_{new_c}c_"
            f"after_{held.side.lower()}_left{remaining:.0f}"
        )
        if note_fn is not None:
            note_fn(note, new_c)
        return note

    def _maybe_ladder(self, state, remaining, asks):
        def note_fn(note, new_c):
            state.ladder_rung_cents = new_c
            state.note(note)
            state.action_reason = note

        self._maybe_ladder_orders(state.orders, remaining, asks, note_fn=note_fn)

    def _trade_tick(self, state, now, remaining, up_ask, down_ask):
        """Fill resting legs; ladder open side. No cover. No early 1−P."""
        if not state.trading or state.cancelled_time_left is not None or state.stop_time_left is not None:
            return
        if state.orders:
            asks = {"Up": up_ask, "Down": down_ask}
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._maybe_ladder(state, remaining, asks)
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._sync_reason(state)
        if state.decision_pending:
            return
        super()._trade_tick(state, now, remaining, up_ask, down_ask)

    def _first_orders(self, state, remaining, up_ask, down_ask):
        """Never place a fresh pair after open — only the preopen resting orders."""
        return []
