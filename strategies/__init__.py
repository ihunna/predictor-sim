"""Strategy bots built on BaseSim (sim.py)."""
from .against import AgainstSim
from .combo import STRATEGIES, ComboSim
from .dual import DualSim
from .farm_dual import FarmDualSim
from .gap_dual import GapDualSim
from .leader import LeaderSim
from .preopen_dual import PreopenDualSim
from .scalp import (
    ScalpSim,
    SCALP_ATR_MAX_USD,
    SCALP_DELTA_CAP_USD,
    SCALP_ENTRY_ELAPSED,
    SCALP_STREAK_MIN,
    SCALP_TARGET_CENTS,
    SCALP_VELOCITY_MAX_USD_PER_MIN,
    SCALP_WARMUP_SECONDS,
    scalp_atr_max_usd,
    scalp_cancel_left_pct,
    scalp_delta_cap_usd,
    scalp_entry_elapsed_max,
    scalp_target_cents,
    scalp_velocity_max_usd_per_min,
    scalp_warmup_seconds,
)

__all__ = [
    "AgainstSim", "ComboSim", "DualSim", "FarmDualSim", "GapDualSim", "LeaderSim",
    "PreopenDualSim", "ScalpSim",
    "STRATEGIES",
    "SCALP_ATR_MAX_USD", "SCALP_DELTA_CAP_USD", "SCALP_ENTRY_ELAPSED",
    "SCALP_STREAK_MIN", "SCALP_TARGET_CENTS", "SCALP_VELOCITY_MAX_USD_PER_MIN",
    "SCALP_WARMUP_SECONDS",
    "scalp_atr_max_usd", "scalp_cancel_left_pct", "scalp_delta_cap_usd",
    "scalp_entry_elapsed_max", "scalp_target_cents", "scalp_velocity_max_usd_per_min",
    "scalp_warmup_seconds",
]
