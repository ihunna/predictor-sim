"""Farm dual: current-window LP farm with a locked 1¢ pair after the market decides.

Wait until the book is clearly decided (loser ask ≤ ``lose_max_cents``, winner ask ≥
``win_min_cents``), e.g. Up 93 / Down 7. Then:
1. Rest the loser @ ask − ``below_cents`` (maker).
2. When that fills at P, rest the winner @ (0.99 − P) so the pair sums to **99¢**.

No preopen. Cancel off by default — orders sit for PP; settle edge is +1¢/contract when
both fill, else a cheap one-sided lottery on the loser.
"""

from logs import format_time
from sim import BaseSim, Order


class FarmDualSim(BaseSim):
    """Decided-window sequential dual: cheap leg first, then complement for a 1¢ gap."""

    strategy = "farm_dual"
    start_mode = "dual"

    def __init__(self, *args, lose_max_cents=10, win_min_cents=90, **kwargs):
        kwargs.setdefault("cancel_left_pct", 0.0)
        kwargs.setdefault("stop_loss_seconds", 0)
        kwargs.setdefault("savior_left_pct", 0.0)
        kwargs.setdefault("max_prev_move_pct", 0.0)
        # Order --limit is ¢ below ask (often 1); Dual rate still uses a both-cheap detect.
        kwargs.setdefault("dual_detect_cents", 30)
        super().__init__(*args, **kwargs)
        self.below_cents = max(1, int(self.limit_cents))
        self.lose_max_cents = max(1, min(49, int(lose_max_cents)))
        self.win_min_cents = max(51, min(99, int(win_min_cents)))
        if self.win_min_cents + self.lose_max_cents < 100:
            # e.g. lose≤10 and win≥90 ⇒ 90+10=100; allow slight slack
            pass

    def summarize(self):
        cancel = (
            f"cancel no-fill @{format_time(self.cancel_left_seconds())} left"
            if self.cancel_left_pct > 0 else "never cancel"
        )
        return (
            f"Farm dual: wait decided (loser ≤{self.lose_max_cents}¢ & winner ≥{self.win_min_cents}¢), "
            f"buy loser @{self.below_cents}¢ below ask, then winner @(99¢−fill) "
            f"(99¢ pair; {cancel}) "
            f"| capital ${self.capital:.2f} ({self.capital_source})"
        )

    def order_cost(self):
        """Loser near lose_max + winner near win_min."""
        return self.contracts * (self.lose_max_cents + self.win_min_cents) / 100.0

    def _decided_sides(self, up_ask, down_ask):
        lose_thr = self.lose_max_cents / 100.0
        win_thr = self.win_min_cents / 100.0
        if up_ask <= lose_thr + 1e-12 and down_ask >= win_thr - 1e-12:
            return "Up", "Down", up_ask, down_ask
        if down_ask <= lose_thr + 1e-12 and up_ask >= win_thr - 1e-12:
            return "Down", "Up", down_ask, up_ask
        return None

    def _first_orders(self, state, remaining, up_ask, down_ask):
        if state.placed_time_left is not None:
            return []
        if up_ask <= 0 or down_ask <= 0:
            return []
        decided = self._decided_sides(up_ask, down_ask)
        if not decided:
            return []
        lose_side, win_side, lose_ask, win_ask = decided
        below = self.below_cents / 100.0
        cheap_limit = round(max(0.01, min(0.99, lose_ask - below)), 4)
        lose_c = int(round(lose_ask * 100))
        win_c = int(round(win_ask * 100))
        cheap_c = int(round(cheap_limit * 100))
        state.action = "farm_dual"
        state.action_reason = (
            f"farm_lose_{lose_side.lower()}_{lose_c}c_win_{win_side.lower()}_{win_c}c_"
            f"buy_{cheap_c}c_wait_pair"
        )
        state.notes.append(state.action_reason)
        state.farm_win_side = win_side
        state.farm_lose_side = lose_side
        state.farm_winner_placed = False
        order = Order(lose_side, "main", cheap_limit, self.contracts, remaining, fresh=False)
        return [order]

    def _maybe_place_winner(self, state, remaining, asks):
        """After loser fills at P, rest winner @ 0.99 − P (1¢ pair gap)."""
        if getattr(state, "farm_winner_placed", False):
            return
        lose_side = getattr(state, "farm_lose_side", None)
        win_side = getattr(state, "farm_win_side", None)
        if not lose_side or not win_side:
            return
        lose_orders = [o for o in state.orders if o.side == lose_side and o.kind == "main" and o.filled]
        if not lose_orders:
            return
        if any(o.side == win_side and o.kind == "main" for o in state.orders):
            state.farm_winner_placed = True
            return
        fill_price = lose_orders[0].fill_price
        # Pair 99¢: winner limit = 0.99 − loser fill (Down@6 → Up@93).
        win_limit = round(max(0.01, min(0.99, 0.99 - fill_price)), 4)
        if round(fill_price + win_limit, 4) > 0.99 + 1e-9:
            win_limit = round(max(0.01, 0.99 - fill_price), 4)
        fill_c = int(round(fill_price * 100))
        win_c = int(round(win_limit * 100))
        order = Order(win_side, "main", win_limit, self.contracts, remaining, fresh=False)
        state.orders.append(order)
        state.farm_winner_placed = True
        note = f"farm_pair_win_{win_side.lower()}_{win_c}c_after_lose_{fill_c}c"
        state.note(note)
        state.action_reason = note
        order.check(remaining, asks.get(win_side, 0.0))

    def _trade_tick(self, state, now, remaining, up_ask, down_ask):
        if (not state.trading or state.decision_pending or state.cancelled_time_left is not None
                or state.stop_time_left is not None):
            return
        asks = {"Up": up_ask, "Down": down_ask}
        # Place loser when decided (via base place path).
        if state.placed_time_left is None:
            super()._trade_tick(state, now, remaining, up_ask, down_ask)
            # Same tick: loser may already be filled → start the 99¢ complement.
            self._maybe_place_winner(state, remaining, asks)
            for order in state.orders:
                order.check(remaining, asks[order.side])
            return
        for order in state.orders:
            order.check(remaining, asks[order.side])
        self._maybe_place_winner(state, remaining, asks)
        # Re-check in case winner lifted same tick.
        for order in state.orders:
            order.check(remaining, asks[order.side])
        self._track_other_side(state, remaining, asks)
