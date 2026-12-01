"""Preopen dual: rest both on the *next* market; ladder the open leg; sized cover.

Correct flow:
1. During window N, rest both @limit (default 40¢) on market N+1 (ahead — preopen).
2. UI shows N+1 orders as sub-info (filled / still open).
3. **No** early 1−P reprice. One fill leaves the other at limit until the ladder.
4. If still one-sided with ≤80% of the window left (5m → ≤240s left): step the
   open leg up the ladder (45→50→55→60) on a fixed interval.
5. Sized cover (``Q = ceil(cost / (1−ask))``, cap ``--cover-cap``) fires while in
   that same window when the winner ask is **above** the ladder top (maker fill
   unlikely) — or in the last ``--face-cover-pct`` (default 10%) even if ask is
   still ≤ ladder top. Too dear → skip. No sell.
6. When N+1 becomes current, keep those orders and probe N+2.
"""

import math
import time

from sim import BaseSim, Order


class PreopenDualSim(BaseSim):
    """Both @limit on next market; hand off; ladder open leg; sized winner cover."""

    strategy = "preopen_dual"
    start_mode = "dual"

    def __init__(self, *args, defend=True,
                 ladder_start_pct=80.0, face_cover_pct=10.0, ladder_top_cents=60,
                 defend_delta_pct=0.0, cover_cap=200, **kwargs):
        kwargs.setdefault("cancel_left_pct", 0.0)
        kwargs.setdefault("stop_loss_seconds", 0)
        kwargs.setdefault("savior_left_pct", 0.0)
        kwargs.setdefault("max_prev_move_pct", 0.0)
        super().__init__(*args, **kwargs)
        self.defend = bool(defend)
        # Ladder begins when this % of the window (or less) remains (80% → 240s on 5m).
        self.ladder_start_pct = max(5.0, min(95.0, float(ladder_start_pct)))
        # Urgent cover tail (cover even if ask ≤ ladder top); also ladder rung floor.
        self.face_cover_pct = max(1.0, min(self.ladder_start_pct - 1.0, float(face_cover_pct)))
        self.ladder_top_cents = max(self.limit_cents + 1, min(95, int(ladder_top_cents)))
        self.defend_delta_pct = max(0.0, float(defend_delta_pct))
        self.cover_cap = max(1, int(cover_cap))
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

    def ladder_start_left_seconds(self):
        return self.duration * 60 * self.ladder_start_pct / 100.0

    def face_cover_left_seconds(self):
        return self.duration * 60 * self.face_cover_pct / 100.0

    def ladder_step_interval(self):
        rungs = self.ladder_rungs()
        if not rungs:
            return 30.0
        window = self.ladder_start_left_seconds() - self.face_cover_left_seconds()
        return max(5.0, window / len(rungs))

    def summarize(self):
        rebate = (
            f", maker rebate {self.maker_rebate_pct:.0%}"
            if self.maker_rebate_pct > 0 else ""
        )
        rungs = [f"{int(r * 100)}" for r in self.ladder_rungs()]
        ladder = (
            f"; one-sided ≤{self.ladder_start_pct:.0f}% left: ladder open "
            f"{'→'.join(rungs)}¢ ~{self.ladder_step_interval():.0f}s/step"
            if self.defend and rungs else ""
        )
        face = (
            f"; cover when ask>{self.ladder_top_cents}¢ (or ≤{self.face_cover_pct:.0f}% left), "
            f"cap {self.cover_cap}"
            if self.defend else "; defend off"
        )
        return (
            f"Preopen dual: rest both @{self.limit_cents}¢ x{self.contracts} on next market"
            f"{rebate}{ladder}{face}; no early 1−P reprice; keep resting till end "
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
        if getattr(state, "preopen_defended", False):
            return
        reason_now = state.action_reason or ""
        if reason_now.startswith(("ladder_", "cover_too_dear_", "cover_no_capital_", "cover_")):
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

    @staticmethod
    def _ask_or_complement(ask, other_ask):
        """Tradeable price: real ask, else 1−other when the winner book is empty."""
        if ask > 0:
            return ask
        if other_ask > 0:
            return round(min(0.99, max(0.01, 1.0 - other_ask)), 4)
        return 0.0

    def _clear_winner(self, state, up_ask, down_ask):
        """Winner from BTC Δ when decisive, else higher ask.

        Late books often empty the winner's asks (feed shows 0) while the loser
        still prints 1¢ — use 1−loser as the lift price so cover can evaluate.
        """
        move = state.btc_move_pct
        thr = self.defend_delta_pct
        up_px = self._ask_or_complement(up_ask, down_ask)
        down_px = self._ask_or_complement(down_ask, up_ask)
        if move is not None:
            if move > thr + 1e-12 and up_px > 0:
                return "Up", up_px
            if move < -thr - 1e-12 and down_px > 0:
                return "Down", down_px
        if up_px <= 0 or down_px <= 0:
            return None
        if abs(up_px - down_px) < 1e-9:
            return None
        if up_px > down_px:
            return "Up", up_px
        return "Down", down_px

    def _one_sided(self, state):
        mains = [o for o in state.orders if o.kind == "main"]
        filled = [o for o in mains if o.filled]
        open_mains = [o for o in mains if not o.filled]
        if len(filled) != 1 or len(open_mains) != 1:
            return None
        return filled[0], open_mains[0]

    def _maybe_ladder(self, state, remaining, asks):
        """Step the open main up the ladder while one-sided in the ladder window."""
        if not self.defend or getattr(state, "preopen_defended", False):
            return
        rungs = self.ladder_rungs()
        if not rungs:
            return
        start_left = self.ladder_start_left_seconds()
        face_left = self.face_cover_left_seconds()
        if remaining > start_left + 1e-9 or remaining <= face_left + 1e-9:
            return
        pair = self._one_sided(state)
        if not pair:
            return
        held, open_main = pair
        interval = self.ladder_step_interval()
        # How far into the ladder window (0 at start_left → full at face_left).
        elapsed = start_left - remaining
        step = min(len(rungs) - 1, max(0, int(elapsed / interval)))
        target = rungs[step]
        if open_main.price + 1e-9 >= target:
            return
        old_c = int(round(open_main.price * 100))
        new_c = int(round(target * 100))
        replacement = Order(open_main.side, "main", target, open_main.contracts, remaining, fresh=False)
        state.orders.remove(open_main)
        state.orders.append(replacement)
        replacement.check(remaining, asks.get(open_main.side, 0.0))
        state.ladder_rung_cents = new_c
        note = (
            f"ladder_{open_main.side.lower()}_{old_c}c_to_{new_c}c_"
            f"after_{held.side.lower()}_left{remaining:.0f}"
        )
        state.note(note)
        state.action_reason = note

    def _cover_qty(self, held_cost, win_ask):
        """Contracts of winner at ``win_ask`` so payout covers ``held_cost`` (break-even)."""
        edge = 1.0 - win_ask
        if edge <= 1e-9 or held_cost <= 0:
            return 0
        return int(math.ceil(held_cost / edge - 1e-12))

    def _maybe_face_cover(self, state, remaining, asks):
        """Sized-buy winner when ask is above ladder top (or urgent tail)."""
        if not self.defend or getattr(state, "preopen_defended", False):
            return
        if any(o.kind == "hedge" for o in state.orders):
            state.preopen_defended = True
            return
        # Same window as ladder — do not wait until the last 10% (by then ask is ~99¢).
        if remaining > self.ladder_start_left_seconds() + 1e-9:
            return
        pair = self._one_sided(state)
        if not pair:
            return
        held, open_main = pair
        clear = self._clear_winner(state, asks["Up"], asks["Down"])
        if not clear:
            return
        win_side, win_ask = clear
        if win_ask <= 0:
            return
        if win_side == held.side:
            return  # already holding winner — let it ride
        win_c = int(round(win_ask * 100))
        urgent = remaining <= self.face_cover_left_seconds() + 1e-9
        # While ask is still ≤ ladder top, prefer maker ladder — unless urgent tail.
        if win_c <= self.ladder_top_cents and not urgent:
            return
        held_cost = held.fill_price * held.contracts
        qty = self._cover_qty(held_cost, win_ask)
        if qty <= 0 or qty > self.cover_cap:
            state.action_reason = (
                f"cover_too_dear_{win_side.lower()}_{win_c}c_need{qty}_"
                f"cap{self.cover_cap}_after_{held.side.lower()}_left{remaining:.0f}"
            )
            return
        notional = qty * win_ask
        if notional > self.capital + 1e-9:
            state.action_reason = (
                f"cover_no_capital_{win_side.lower()}_{win_c}c_x{qty}_"
                f"need${notional:.2f}_have${self.capital:.2f}_left{remaining:.0f}"
            )
            return
        # Cancel open rest; lift sized winner at ask.
        state.orders.remove(open_main)
        hedge = Order(win_side, "hedge", win_ask, qty, remaining, fresh=True)
        state.orders.append(hedge)
        hedge.check(remaining, win_ask)
        state.hedge_time_left = remaining
        state.preopen_defended = True
        note = (
            f"cover_{win_side.lower()}_{win_c}c_x{qty}_"
            f"after_{held.side.lower()}_cost{int(round(held_cost * 100))}c_"
            f"left{remaining:.0f}"
        )
        state.note(note)
        state.action_reason = note

    def _trade_tick(self, state, now, remaining, up_ask, down_ask):
        """Fill resting legs; ladder open side; sized winner cover. No early 1−P."""
        if not state.trading or state.cancelled_time_left is not None or state.stop_time_left is not None:
            return
        if state.orders:
            asks = {"Up": up_ask, "Down": down_ask}
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._maybe_ladder(state, remaining, asks)
            self._maybe_face_cover(state, remaining, asks)
            for order in state.orders:
                order.check(remaining, asks[order.side])
            self._sync_reason(state)
        if state.decision_pending:
            return
        super()._trade_tick(state, now, remaining, up_ask, down_ask)

    def _first_orders(self, state, remaining, up_ask, down_ask):
        """Never place a fresh pair after open — only the preopen resting orders."""
        return []
