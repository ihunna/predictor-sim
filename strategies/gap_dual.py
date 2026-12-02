"""Gap dual: in-window dual with a 1¢ pair gap.

Wait until one side is **losing properly** (ask ≤ ``lose_max_cents``) — a real dip —
then rest:
- loser @ ask − ``below_cents`` (CLI ``--limit``, default 1¢)
- winner-side @ (1 − loser_ask)  so the two limits sum to 99¢ (1¢ under $1)

No preopen. Unfilled legs keep resting (cancel off by default). No flatten.
"""

from logs import format_time
from sim import BaseSim, Order


class GapDualSim(BaseSim):
    """Proper losing-side dip → dual sized for a 1¢ gap between the two limit prices."""

    strategy = "gap_dual"
    start_mode = "dual"

    def __init__(self, *args, lose_max_cents=40, **kwargs):
        kwargs.setdefault("cancel_left_pct", 0.0)
        kwargs.setdefault("stop_loss_seconds", 0)
        kwargs.setdefault("savior_left_pct", 0.0)
        kwargs.setdefault("max_prev_move_pct", 0.0)
        # Order --limit is ¢ below ask (often 1); Dual rate still uses a both-cheap detect.
        kwargs.setdefault("dual_detect_cents", 30)
        super().__init__(*args, **kwargs)
        # Cents below the loser ask for the cheap limit (CLI --limit, default 1).
        self.below_cents = max(1, int(self.limit_cents))
        # Ask ≤ this ⇒ that side is losing properly (a real dip).
        self.lose_max_cents = max(1, min(49, int(lose_max_cents)))

    def summarize(self):
        cancel = (
            f"cancel no-fill @{format_time(self.cancel_left_seconds())} left"
            if self.cancel_left_pct > 0 else "never cancel"
        )
        return (
            f"Gap dual: wait for a proper loser dip (ask ≤{self.lose_max_cents}¢), "
            f"then rest loser @{self.below_cents}¢ below ask + winner-side @ (1−loser_ask) "
            f"(pair 99¢ / 1¢ gap; {cancel}) "
            f"| capital ${self.capital:.2f} ({self.capital_source})"
        )

    def order_cost(self):
        """Worst-case both fills near mid (~50¢ each)."""
        return 2 * self.contracts * 0.50

    def _first_orders(self, state, remaining, up_ask, down_ask):
        if state.placed_time_left is not None:
            return []
        if up_ask <= 0 or down_ask <= 0:
            return []

        lose_thr = self.lose_max_cents / 100.0
        below = self.below_cents / 100.0

        # Proper dip: one side cheap enough to be clearly losing; other must be higher.
        if up_ask <= lose_thr + 1e-12 and up_ask < down_ask - 1e-12:
            lose_side, win_side = "Up", "Down"
            lose_ask = up_ask
        elif down_ask <= lose_thr + 1e-12 and down_ask < up_ask - 1e-12:
            lose_side, win_side = "Down", "Up"
            lose_ask = down_ask
        else:
            return []

        # Loser @ ask−1¢; winner-side @ (1 − loser_ask) → pair 99¢.
        cheap_limit = round(max(0.01, min(0.99, lose_ask - below)), 4)
        other_limit = round(max(0.01, min(0.99, 1.0 - lose_ask)), 4)
        if round(cheap_limit + other_limit, 4) > 0.99 + 1e-9:
            other_limit = round(max(0.01, 0.99 - cheap_limit), 4)

        lose_c = int(round(lose_ask * 100))
        win_c = int(round((up_ask if win_side == "Up" else down_ask) * 100))
        cheap_c = int(round(cheap_limit * 100))
        other_c = int(round(other_limit * 100))
        state.action = "gap_dual"
        state.action_reason = (
            f"lose_{lose_side.lower()}_{lose_c}c_win_{win_side.lower()}_{win_c}c_"
            f"buy_{cheap_c}c_other_{other_c}c"
        )
        state.notes.append(state.action_reason)
        orders = [
            Order(lose_side, "main", cheap_limit, self.contracts, remaining),
            Order(win_side, "main", other_limit, self.contracts, remaining),
        ]
        for order in orders:
            order.fresh = False
        return orders
