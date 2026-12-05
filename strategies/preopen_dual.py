"""Preopen dual: rest both on the *next* market; ladder the open leg.

Correct flow:
1. During window N, rest both @limit (default 40¢) on market N+1 (ahead — preopen).
2. UI shows N+1 orders as sub-info (filled / still open).
3. **No** early 1−P reprice. One-sided → ladder open leg 45→50→55→60:
   first rung after **one full** ``ladder_step_seconds``, then every full step.
4. Cancel both if **neither** side filled by ``cancel_left_pct`` (default **67%** left).
5. **No** late cover / sized buy.
6. When N+1 becomes current, keep those orders and probe N+2.

With ``executor`` set (--mode live): places/cancels real post-only Predict.fun orders;
fills come from the executor, not ask-touch.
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
                 ladder_step_seconds=10.0, ladder_top_cents=60,
                 executor=None, **kwargs):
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
        self.executor = executor
        self.live_mode = executor is not None
        self._reset_probe()

    def _reset_probe(self):
        self._probe_start = None
        self._probe_end = None
        self._probe_market_id = None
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
        if self.live_mode:
            rebate = ", maker rebate from exchange (else 0)"
        else:
            rebate = (
                f", maker rebate {self.maker_rebate_pct:.0%}"
                if self.maker_rebate_pct > 0 else ""
            )
        rungs = [f"{int(r * 100)}" for r in self.ladder_rungs()]
        step_s = self.ladder_step_seconds
        ladder = (
            f"; one-sided: ladder open {'→'.join(rungs)}¢ first at {step_s:.0f}s then every "
            f"{step_s:.0f}s; no cover"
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
        mode = "LIVE" if self.live_mode else "sim"
        return (
            f"Preopen dual [{mode}]: rest both @{self.limit_cents}¢ x{self.contracts} on next market"
            f"{rebate}{ladder}{cancel}{dual_gate}; no early 1−P reprice "
            f"| capital ${self.capital:.2f} ({self.capital_source})"
        )

    def begin_next_probe(self, next_window_start, next_window_end, market_id=None):
        """Start (or keep) probing the market that opens at ``next_window_start``."""
        next_window_start = int(next_window_start)
        next_window_end = int(next_window_end)
        if self._probe_start == next_window_start:
            self._probe_end = next_window_end
            if market_id:
                self._probe_market_id = str(market_id)
            return
        self._reset_probe()
        self._probe_start = next_window_start
        self._probe_end = next_window_end
        if market_id:
            self._probe_market_id = str(market_id)

    def _new_maker_order(self, side, price, contracts, remaining):
        return Order(side, "main", price, contracts, remaining, fresh=False, live=self.live_mode)

    def _submit_live(self, order, market_id):
        if not self.live_mode or not market_id or order.exchange_order_id:
            return
        result = self.executor.place_buy(market_id, order.side, order.price, order.contracts)
        order.exchange_order_id = result.order_id
        order.order_hash = result.order_hash
        order.live = True

    def _submit_pair(self, orders, market_id):
        """Place both legs; if either fails, cancel any leg that did place (no one-sided live)."""
        if not self.live_mode or not market_id:
            return
        errors = []
        placed = []
        for order in orders:
            try:
                self._submit_live(order, market_id)
                if order.exchange_order_id or order.order_hash:
                    placed.append(order)
            except Exception as e:
                errors.append(f"{order.side}:{e}")
        if errors:
            if placed:
                self._cancel_live(placed)
                for o in placed:
                    o.exchange_order_id = None
                    o.order_hash = None
                    o.live = self.live_mode
            raise RuntimeError("live place failed: " + "; ".join(errors))

    def _sync_live(self, orders, remaining):
        if self.live_mode and orders:
            self.executor.sync_fills(orders, remaining)

    def _cancel_live(self, orders):
        if not self.live_mode or not orders:
            return
        open_live = [o for o in orders if o.live and not o.filled and (o.exchange_order_id or o.order_hash)]
        if open_live:
            try:
                self.executor.remove_orders(open_live)
            except Exception:
                pass

    def on_next_tick(self, up_ask, down_ask, seconds_to_open, market_id=None):
        """Place/fill on the next market while ``seconds_to_open`` > 0. No 1−P reprice."""
        if self._probe_start is None or seconds_to_open <= 0:
            return
        if market_id:
            self._probe_market_id = str(market_id)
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
            if self.live_mode and not self._probe_market_id:
                return  # wait until next book/market id is known
            self._probe_orders = [
                self._new_maker_order("Up", self.limit, self.contracts, seconds_to_open),
                self._new_maker_order("Down", self.limit, self.contracts, seconds_to_open),
            ]
            try:
                self._submit_pair(self._probe_orders, self._probe_market_id)
            except Exception:
                self._probe_orders = []
                return
            self._probe_placed = True
            self._probe_up_at_place = up_ask
            self._probe_down_at_place = down_ask

        asks = {"Up": up_ask, "Down": down_ask}
        self._sync_live(self._probe_orders, seconds_to_open)
        for order in self._probe_orders:
            order.check(seconds_to_open, asks[order.side])
        self._maybe_ladder_orders(
            self._probe_orders, seconds_to_open, asks, note_fn=None,
            market_id=self._probe_market_id,
        )
        self._sync_live(self._probe_orders, seconds_to_open)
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
                               "fill_cents": None, "taker": False,
                               "exchange_order_id": None}
            elif order.filled:
                sides[side] = {
                    "status": "filled",
                    "price_cents": int(round(order.price * 100)),
                    "fill_cents": int(round(order.fill_price * 100)),
                    "taker": bool(order.taker),
                    "fill_time_left": order.fill_time_left,
                    "exchange_order_id": order.exchange_order_id,
                }
            else:
                sides[side] = {"status": "open", "price_cents": int(round(order.price * 100)),
                               "fill_cents": None, "taker": False,
                               "exchange_order_id": order.exchange_order_id}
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
            "live": self.live_mode,
            "market_id": self._probe_market_id,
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
            self._new_maker_order("Up", self.limit, self.contracts, remaining),
            self._new_maker_order("Down", self.limit, self.contracts, remaining),
        ]
        state.placed_time_left = remaining
        state.note("preopen_open_fallback")
        try:
            self._submit_pair(state.orders, state.market_id)
        except Exception as e:
            state.note(f"live_place_failed_{e}")
            state.orders = []
            state.placed_time_left = None

    def start_window(self, window_start, window_end, slug, market_id, now=None, skip_reason=None,
                     decision_pending=False):
        state = super().start_window(
            window_start, window_end, slug, market_id, now=now,
            skip_reason=skip_reason, decision_pending=decision_pending,
        )
        if self.live_mode:
            state.note("live_api")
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
            self._cancel_live(self._probe_orders)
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

    def _maybe_ladder_orders(self, orders, remaining, asks, note_fn=None, market_id=None):
        """Step the open main up the ladder while one-sided.

        First rung after one full ``ladder_step_seconds``, then every full step.
        Live: cancel+replace the exchange order.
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
        # Elapsed since fill: works for preopen (sto stamps) and after handoff
        # (fill_left rewritten to duration+sto, remaining counts down the window).
        elapsed = max(0.0, float(held.fill_time_left) - float(remaining))
        if elapsed + 1e-9 < interval:
            return None  # wait one full interval before first rung
        # step 0 at interval, step 1 at 2*interval, …
        step = int((elapsed - interval) / interval)
        step = min(len(rungs) - 1, step)
        target = rungs[step]
        if open_main.price + 1e-9 >= target:
            return None
        old_c = int(round(open_main.price * 100))
        new_c = int(round(target * 100))
        replacement = self._new_maker_order(
            open_main.side, target, open_main.contracts, remaining,
        )
        if self.live_mode and market_id:
            try:
                result = self.executor.replace_buy(market_id, open_main, target)
                replacement.exchange_order_id = result.order_id
                replacement.order_hash = result.order_hash
                replacement.live = True
            except Exception:
                return None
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

        self._maybe_ladder_orders(
            state.orders, remaining, asks, note_fn=note_fn, market_id=state.market_id,
        )

    def _trade_tick(self, state, now, remaining, up_ask, down_ask):
        """Fill resting legs; ladder open side. No cover. No early 1−P."""
        if not state.trading or state.cancelled_time_left is not None or state.stop_time_left is not None:
            return
        if state.orders:
            self._sync_live(state.orders, remaining)
        # No-fill cancel: remove exchange orders then mark cancelled.
        cancel_left = self.cancel_left_seconds()
        if (self.cancel_left_pct > 0 and state.fill_type == "none" and state.placed_time_left is not None
                and state.placed_time_left > cancel_left and remaining <= cancel_left):
            self._cancel_live(state.orders)
            state.cancelled_time_left = remaining
            state.notes.append(f"cancelled_no_fill_at_{format_time(remaining)}_left")
            return
        if state.orders:
            asks = {"Up": up_ask, "Down": down_ask}
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._maybe_ladder(state, remaining, asks)
            self._sync_live(state.orders, remaining)
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._sync_reason(state)
        if state.decision_pending:
            return
        # Skip BaseSim cancel (we handled it); still allow hedge/stop hooks (off for preopen).
        if (not state.trading or state.decision_pending or state.cancelled_time_left is not None
                or state.stop_time_left is not None):
            return
        if not self._hours_ok(state):
            return
        if state.placed_time_left is None:
            return
        asks = {"Up": up_ask, "Down": down_ask}
        self._track_other_side(state, remaining, asks)
        self._maybe_hedge(state, remaining, asks)
        self._check_stop_points(state, remaining, asks)
        self._maybe_stop(state, remaining, asks)
        if state.stop_time_left is None and (state.tp_side is None or state.tp_sales):
            self._position_exits(state, now, remaining, up_ask, down_ask)

    def _first_orders(self, state, remaining, up_ask, down_ask):
        """Never place a fresh pair after open — only the preopen resting orders."""
        return []
