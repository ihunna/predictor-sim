#!/usr/bin/env python3
"""Fake-tick checks for sim/strategies and the log formats. Run: python test_dual.py"""
import csv
import os
import tempfile

from logs import MARKET_CSV_HEADER, format_lowest_cents, log_to_csv
from predict_feed import best_asks, book_depth, get_current_active_slug, window_bounds
from sim import TRADES_HEADER, last_capital_after, last_reloaded_total
from btc_atr import ATR_HOURS, atr_from_ranges
from strategies import (
    AgainstSim, ComboSim, DualSim, FarmDualSim, GapDualSim, LeaderSim, PreopenDualSim, ScalpSim,
    SCALP_ATR_MAX_USD, SCALP_DELTA_CAP_USD, SCALP_ENTRY_ELAPSED,
    SCALP_TARGET_CENTS, SCALP_VELOCITY_MAX_USD_PER_MIN, SCALP_WARMUP_SECONDS,
    scalp_atr_max_usd, scalp_cancel_left_pct, scalp_delta_cap_usd,
    scalp_target_cents, scalp_velocity_max_usd_per_min, scalp_warmup_seconds,
)
from strategies.against import against_trades_path

START = 1791813600  # 14:00 UTC = 10am ET
END = START + 300


def run_window(sim, ticks, start=START, end=END, btc=None, ptb=None):
    """ticks: (elapsed, up, down) or (elapsed, up, down, btc). Optional flat btc/ptb."""
    sim.start_window(start, end, f"btc-updown-5m-{start}", "1", now=start)
    for tick in ticks:
        if len(tick) == 4:
            offset, up, down, tick_btc = tick
        else:
            offset, up, down = tick
            tick_btc = btc
        sim.on_tick(start + offset, up, down,
                    tick_btc if tick_btc is not None else 0.0,
                    ptb if ptb is not None else 0.0)
    return sim.finish_window()


def new_sim(tmp, place_at=None, capital=100.0, hedge_cents=0, stop_loss_seconds=0, stop_loss_live=True,
            stop_loss_min_cents=0, enter_after_seconds=0, quiet_max_pct=0.0, cheap_cents=0,
            require_structure="", trade_hours=None, hours_offset=0.0):
    """Default structure gate off so older dual fill tests stay place-at-start / both-limits."""
    return DualSim("btc", 5, 30, 8, place_at, os.path.join(tmp, "trades.csv"), capital, "default",
                   hedge_cents=hedge_cents, stop_loss_seconds=stop_loss_seconds, stop_loss_live=stop_loss_live,
                   stop_loss_min_cents=stop_loss_min_cents, enter_after_seconds=enter_after_seconds,
                   quiet_max_pct=quiet_max_pct, cheap_cents=cheap_cents, require_structure=require_structure,
                   allow_balanced=True, cancel_left_pct=0.0, savior_left_pct=0.0,
                   trade_hours=trade_hours, hours_utc_offset=hours_offset)


def quiet_sim(tmp, limit=40, place_at=None, enter_after_seconds=0, quiet_max_pct=0.01, cheap_cents=20,
              pair_cents=70, strand_exit_seconds=0, hedge_cents=0, allow_balanced=False,
              require_structure=""):
    """Legacy skew dual tests: structure gate off unless set."""
    return DualSim("btc", 5, limit, 8, place_at, os.path.join(tmp, "trades.csv"), 100.0, "default",
                   hedge_cents=hedge_cents, enter_after_seconds=enter_after_seconds,
                   quiet_max_pct=quiet_max_pct, cheap_cents=cheap_cents, pair_cents=pair_cents,
                   strand_exit_seconds=strand_exit_seconds, allow_balanced=allow_balanced,
                   require_structure=require_structure, cancel_left_pct=0.0, savior_left_pct=0.0)


def seed_mixed_moves(sim, window_start, n=24):
    """First half up, second half down → PriceStructure 'mixed'."""
    step = sim.duration * 60
    half = n // 2
    for i in range(n, 0, -1):
        # i=n is oldest; first half of series (older) up, newer half down
        age = n - i  # 0 = oldest
        sim.moves[window_start - i * step] = 0.10 if age < half else -0.10


def seed_up_moves(sim, window_start, n=24):
    step = sim.duration * 60
    for i in range(n, 0, -1):
        sim.moves[window_start - i * step] = 0.05


def seed_down_moves(sim, window_start, n=24):
    step = sim.duration * 60
    for i in range(n, 0, -1):
        sim.moves[window_start - i * step] = -0.05


PTB = 100_000.0


def test_quiet_dual_rest_both(tmp):
    """Balanced both@limit when structure gate is off (legacy allow_balanced path)."""
    sim = quiet_sim(tmp, limit=40, cheap_cents=0, allow_balanced=True, quiet_max_pct=0.0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (30, 0.50, 0.51),
        (60, 0.50, 0.51),
        (100, 0.39, 0.62),
        (150, 0.62, 0.38),
    ], btc=PTB, ptb=PTB)
    assert state.placed_time_left == 300
    assert state.action == "dual" and "rest_both" in state.action_reason
    assert state.fill_type == "both"
    assert not state.up_taker and not state.down_taker


def test_dual_both_30_only_when_mixed(tmp):
    """Default dual: both @30¢ only when structure is mixed."""
    sim = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default",
                  require_structure="mixed", cancel_left_pct=0.0, stop_loss_seconds=0, savior_left_pct=0.0)
    seed_up_moves(sim, START)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.40, 0.40)], btc=PTB, ptb=PTB)
    assert state.structure == "up"
    assert state.placed_time_left is None

    sim2 = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades2.csv"), 100.0, "default",
                   require_structure="mixed", cancel_left_pct=0.0, stop_loss_seconds=0, savior_left_pct=0.0)
    seed_mixed_moves(sim2, START)
    state2 = run_window(sim2, [
        (0, 0.50, 0.51),
        (40, 0.29, 0.72),
        (100, 0.35, 0.66),
        (200, 0.80, 0.25),
    ], btc=PTB, ptb=PTB)
    assert state2.structure == "mixed"
    assert state2.action == "dual"
    assert state2.placed_time_left == 300
    assert any(o.price == 0.30 for o in state2.orders)


def test_dual_skew_lift_and_other(tmp):
    """Quiet + ask≤20¢ → lift cheap at ask and rest other at pair−ask (equal size)."""
    sim = quiet_sim(tmp, limit=40, cheap_cents=20, pair_cents=70, allow_balanced=False)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (10, 0.18, 0.83),   # Up cheap → lift Up @18, rest Down @52
        (80, 0.80, 0.50),   # Down ask ≤52 → maker fill @52
        (100, 0.80, 0.51),
    ], btc=PTB, ptb=PTB)
    assert state.action == "dual_skew"
    assert "lift_up_18c_other_52c" in state.action_reason
    assert state.up_fill_price == 0.18 and state.up_taker
    assert state.down_fill_price == 0.52
    assert state.fill_type == "both"
    row = sim.settle(state, "Down", PTB, PTB, 0.0)
    # cost 0.18*8 + 0.52*8 = 5.60; payout 8 → +2.40
    assert row["pnl"] == "2.4000", row["pnl"]


def test_dual_skew_strand_exit(tmp):
    """Optional strand_exit: cheap fills, other never does → flatten at strand_exit."""
    sim = quiet_sim(tmp, limit=40, cheap_cents=20, pair_cents=70, strand_exit_seconds=60)
    state = run_window(sim, [
        (0, 0.18, 0.83),    # lift Up @18, rest Down @52
        (100, 0.90, 0.80),  # Down never ≤52
        (250, 0.95, 0.90),  # at 50s left (<60) strand sell Up at bid 1-0.90=0.10
    ], btc=PTB, ptb=PTB)
    assert state.action == "dual_skew"
    assert state.fill_type == "only_up"
    assert state.stop_side == "Up" and state.stop_contracts == 8
    assert any("strand_sold_up" in n for n in state.notes)


def test_dual_skew_holds_stranded_by_default(tmp):
    """Default strand_exit=0 → keep cheap leg to settlement."""
    sim = quiet_sim(tmp, limit=40, cheap_cents=20, pair_cents=70, strand_exit_seconds=0)
    state = run_window(sim, [
        (0, 0.18, 0.83),
        (100, 0.90, 0.80),
        (250, 0.95, 0.90),
    ], btc=PTB, ptb=PTB)
    assert state.fill_type == "only_up"
    assert state.stop_time_left is None
    row = sim.settle(state, "Up", PTB, PTB, 0.0)
    # 8 @ 18¢ → payout 8 − 1.44 = +6.56
    assert row["pnl"] == "6.5600", row["pnl"]


def test_dual_waits_when_delta_loud(tmp):
    """|Δ| above quiet max → no place even if ask is cheap."""
    sim = quiet_sim(tmp, quiet_max_pct=0.01)
    state = run_window(sim, [
        (0, 0.18, 0.83),
        (60, 0.18, 0.83),
        (120, 0.15, 0.86),
    ], btc=PTB * 1.0005, ptb=PTB)
    assert state.placed_time_left is None
    assert "never_placed" in sim.settle(state, "Up", PTB, PTB * 1.0005, 0.05)["notes"]


def test_quiet_dual_waits_for_enter_after(tmp):
    """Does not place before enter_after even if quiet and book is fine."""
    sim = quiet_sim(tmp, enter_after_seconds=60)
    state = run_window(sim, [
        (0, 0.18, 0.83),
        (30, 0.18, 0.83),
        (59, 0.18, 0.83),
    ], btc=PTB, ptb=PTB)
    assert state.placed_time_left is None
    assert "never_placed" in sim.settle(state, "Up", PTB, PTB, 0.0)["notes"]


def scalp_sim(tmp, entry=30, target=60, ladder_first=40, exit_left=0, stop=0, confirm=5,
              require_structure="",
              cancel_left_pct=0.0, savior_left_pct=0.0, savior_force_left_pct=20.0,
              savior_stall_pct=10.0, duration=5, rsi_zone=None,
              split_entry=0, split_target=40, delta_cap=0.0,
              atr_max=0.0, velocity_max=0.0, atr_6h=None, atr_24h=None,
              trade_hours=None, hours_offset=0.0, enter_after_seconds=0,
              rsi_good_mix=False, streak_min=0):
    """Warm-up / cancel / structure / savior / RSI / split / delta / ATR / velocity / streak
    off by default so fill/TP tests stay place-on-cheap (legacy cheaper-side)."""
    sim = ScalpSim("btc", duration, 40, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default",
                   entry_cents=entry, target_cents=target, ladder_first_cents=ladder_first,
                   split_entry_cents=split_entry, split_target_cents=split_target,
                   delta_cap_usd=delta_cap, atr_max_usd=atr_max,
                   velocity_max_usd_per_min=velocity_max,
                   trade_hours=trade_hours, hours_utc_offset=hours_offset,
                   exit_left_seconds=exit_left, enter_after_seconds=enter_after_seconds,
                   stop_cents=stop, stop_confirm_seconds=confirm,
                   require_structure=require_structure, cancel_left_pct=cancel_left_pct,
                   savior_left_pct=savior_left_pct, savior_force_left_pct=savior_force_left_pct,
                   savior_stall_pct=savior_stall_pct, rsi_zone=rsi_zone,
                   rsi_good_mix=rsi_good_mix, streak_min=streak_min)
    val = atr_6h if atr_6h is not None else atr_24h
    sim.atr_6h = val
    sim.atr_24h = val
    return sim


def test_scalp_timing_defaults(tmp):
    """Streak-fade defaults: N=2, TP90, entry 150/450/900, Δ 10/20/50, vel off."""
    from strategies.scalp import SCALP_STREAK_MIN
    assert SCALP_STREAK_MIN == 2
    assert SCALP_WARMUP_SECONDS == {5: 0, 15: 0, 60: 0}
    assert SCALP_ENTRY_ELAPSED == {5: 150, 15: 450, 60: 900}
    assert SCALP_DELTA_CAP_USD == {5: 10.0, 15: 20.0, 60: 50.0}
    assert SCALP_VELOCITY_MAX_USD_PER_MIN == {5: 0.0, 15: 0.0, 60: 0.0}
    assert SCALP_ATR_MAX_USD == {5: 0.0, 15: 0.0, 60: 0.0}
    assert SCALP_TARGET_CENTS == {5: 90, 15: 90, 60: 90}
    assert ATR_HOURS == 6
    assert scalp_warmup_seconds(5) == 0
    from strategies.dual import dual_cancel_left_pct
    assert abs(dual_cancel_left_pct(5) - 67.0) < 1e-9
    assert abs(dual_cancel_left_pct(15) - 40.0) < 1e-9
    assert abs(dual_cancel_left_pct(60) - 25.0) < 1e-9
    assert abs(scalp_cancel_left_pct(5) - 50.0) < 1e-9
    assert abs(scalp_cancel_left_pct(15) - 50.0) < 1e-9
    assert abs(scalp_cancel_left_pct(60) - 75.0) < 1e-9
    for dur, cancel_left in ((5, 150), (15, 450), (60, 2700)):
        sim = ScalpSim("btc", dur, 40, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default")
        assert sim.entry_cents == 30 and sim.target_cents == SCALP_TARGET_CENTS[dur]
        assert sim.target_cents == scalp_target_cents(dur)
        assert sim.streak_min == 2
        assert sim.split_entry_cents == 0 and not sim.split_active
        assert sim.enter_after_seconds == scalp_warmup_seconds(dur)
        assert sim.entry_elapsed_max == SCALP_ENTRY_ELAPSED[dur]
        assert abs(sim.cancel_left_seconds() - cancel_left) < 1e-6
        assert scalp_delta_cap_usd(dur) == SCALP_DELTA_CAP_USD[dur]
        assert scalp_velocity_max_usd_per_min(dur) == SCALP_VELOCITY_MAX_USD_PER_MIN[dur]
        assert sim.velocity_max_usd_per_min == SCALP_VELOCITY_MAX_USD_PER_MIN[dur]
        assert sim.delta_cap_usd == SCALP_DELTA_CAP_USD[dur]
        assert sim.rsi_good_mix is False
        assert "exact streak 2" in sim.summarize() and "TP bid≥90¢" in sim.summarize()


def _seed_streak(sim, window_start, side, n):
    step = sim.duration * 60
    for i in range(1, n + 1):
        sim.history[window_start - i * step] = [side, None]


def test_scalp_streak_fade_buys_other_side(tmp):
    """Exact 2 Up → fade Down when Down ask ≤30¢ (hold)."""
    sim = scalp_sim(tmp, target=0, streak_min=2, ladder_first=0)
    _seed_streak(sim, START, "Up", 2)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.76, 0.25),  # Down cheap
        (100, 0.40, 0.40),
    ])
    assert state.action == "scalp"
    assert state.bet_side == "Down" and state.scalp_fade_side == "Down"
    assert state.down_fill_price == 0.25
    assert not state.up_fill_price
    assert "fade_2Up" in state.action_reason
    assert state.streak_before == "2 Up"


def test_scalp_streak_unknown_skips(tmp):
    """No history → streak_unknown, no entry even if ask is cheap."""
    sim = scalp_sim(tmp, target=0, streak_min=2, ladder_first=0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
    ])
    assert state.action != "scalp" and state.contracts("Up") == 0
    assert "streak_unknown" in state.notes


def test_scalp_streak_short_skips(tmp):
    """Streak of 1 < N=2 → skip."""
    sim = scalp_sim(tmp, target=0, streak_min=2, ladder_first=0)
    _seed_streak(sim, START, "Down", 1)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),  # Up cheap would be the fade if N=1
    ])
    assert state.action != "scalp"
    assert any(n.startswith("streak_1_") for n in state.notes)


def test_scalp_streak_not_broken_skips(tmp):
    """Streak of 3 > N=2 → not_broken until reset; no re-fade."""
    sim = scalp_sim(tmp, target=0, streak_min=2, ladder_first=0)
    _seed_streak(sim, START, "Up", 3)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.76, 0.25),
    ])
    assert state.action != "scalp"
    assert any("not_broken" in n for n in state.notes)


def test_scalp_streak_zero_is_legacy_cheaper(tmp):
    """streak_min=0 → buy cheaper side (legacy), no streak gate."""
    sim = scalp_sim(tmp, target=0, streak_min=0, ladder_first=0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
    ])
    assert state.action == "scalp" and state.up_fill_price == 0.25


def test_atr_from_ranges(tmp):
    assert atr_from_ranges([]) is None
    assert atr_from_ranges([100.0, 200.0, 300.0]) == 200.0


def test_scalp_atr_gate(tmp):
    """ATR above max or missing → no orders; ATR ok → can enter."""
    ticks = [(0, 0.50, 0.51), (20, 0.25, 0.76)]
    blocked = scalp_sim(tmp, ladder_first=0, atr_max=350.0, atr_6h=400.0)
    state = run_window(blocked, ticks)
    assert state.action != "scalp" and state.contracts("Up") == 0
    assert "atr_high" in state.notes

    missing = scalp_sim(tmp, ladder_first=0, atr_max=350.0, atr_6h=None)
    state_m = run_window(missing, ticks)
    assert state_m.action != "scalp" and "atr_high" in state_m.notes

    ok = scalp_sim(tmp, ladder_first=0, atr_max=350.0, atr_6h=300.0)
    state_ok = run_window(ok, ticks)
    assert state_ok.action == "scalp" and state_ok.contracts("Up") == 8


def test_scalp_velocity_gate(tmp):
    """Entry-time vel only: hot at fill tick blocks; same adverse later may pass."""
    # −$30 vs PTB buying Up; at elapsed=20s → 90$/min > 60; at 60s → 30$/min ≤ 60.
    early = scalp_sim(tmp, ladder_first=0, velocity_max=60.0, delta_cap=200.0)
    state = run_window(early, [
        (0, 0.50, 0.51, 100_000.0),
        (20, 0.25, 0.76, 99_970.0),
    ], ptb=100_000.0)
    assert state.action != "scalp" and "velocity_high" in state.notes

    later = scalp_sim(tmp, ladder_first=0, velocity_max=60.0, delta_cap=200.0)
    state2 = run_window(later, [
        (0, 0.50, 0.51, 100_000.0),
        (60, 0.25, 0.76, 99_970.0),
    ], ptb=100_000.0)
    assert state2.action == "scalp" and state2.contracts("Up") == 8


def test_scalp_velocity_no_latch_after_cool(tmp):
    """Early hot tick does not sticky-block; cooled vel at cheap ask may enter."""
    sim = scalp_sim(tmp, ladder_first=0, velocity_max=60.0, delta_cap=200.0)
    state = run_window(sim, [
        (0, 0.50, 0.51, 100_000.0),
        (20, 0.25, 0.76, 99_970.0),  # 90$/min — would skip this tick
        (60, 0.25, 0.76, 99_970.0),  # 30$/min — no latch, may enter
    ], ptb=100_000.0)
    assert state.action == "scalp" and state.contracts("Up") == 8
    assert "velocity_latched" not in state.notes


def test_scalp_velocity_no_precheap_latch(tmp):
    """High vel while ask >entry does not latch; later cheap + cooled vel can enter."""
    sim = scalp_sim(tmp, ladder_first=0, velocity_max=20.0, delta_cap=200.0,
                    enter_after_seconds=10, cancel_left_pct=180 / 300 * 100)
    state = run_window(sim, [
        (0, 0.50, 0.51, 100_000.0),
        (20, 0.45, 0.56, 99_980.0),  # vel high, ask not cheap — ignored (no latch)
        (60, 0.25, 0.76, 99_980.0),  # cooled + cheap — enter
    ], ptb=100_000.0)
    assert state.action == "scalp" and state.contracts("Up") == 8


def test_scalp_gate_order_atr_before_delta(tmp):
    """ATR failing blocks even when Δ would pass; never reaches fill."""
    # −$10 adverse ≤ $20 Δ cap, but ATR high → atr_high, no fill.
    sim = scalp_sim(tmp, ladder_first=0, atr_max=350.0, atr_6h=500.0, delta_cap=20.0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
    ], btc=99_990.0, ptb=100_000.0)
    assert state.action != "scalp" and state.contracts("Up") == 0
    assert "atr_high" in state.notes
    assert "adverse_delta" not in state.notes


def test_scalp_warmup_blocks_then_allows(tmp):
    """5m: cheap ask before 10s ignored; inside 10–120s it fills."""
    sim = scalp_sim(tmp, ladder_first=0, enter_after_seconds=10, cancel_left_pct=180 / 300 * 100)
    assert sim.entry_elapsed_max == 120
    state = run_window(sim, [
        (5, 0.25, 0.76),   # during warm-up — no entry
        (20, 0.25, 0.76),  # gated window — enter
        (100, 0.40, 0.80),
    ])
    assert state.action == "scalp"
    assert state.up_fill_price == 0.25
    assert any("buy_up_25c" in n for n in state.notes)


def test_scalp_entry_allowed_at_inclusive_max(tmp):
    """5m: entry at exactly elapsed=120s (inclusive end of window) is allowed."""
    sim = scalp_sim(tmp, ladder_first=0, enter_after_seconds=10, cancel_left_pct=180 / 300 * 100)
    assert sim.entry_elapsed_max == 120
    state = run_window(sim, [
        (5, 0.50, 0.51),
        (120, 0.25, 0.76),  # exactly entry_elapsed_max — allowed
        (150, 0.40, 0.80),
    ])
    assert state.action == "scalp" and state.up_fill_price == 0.25


def test_scalp_hard_cutoff_blocks_late_entry(tmp):
    """5m: cheap ask after entry_elapsed_max (elapsed>120) does not enter."""
    sim = scalp_sim(tmp, ladder_first=0, enter_after_seconds=10, cancel_left_pct=180 / 300 * 100)
    state = run_window(sim, [
        (5, 0.50, 0.51),
        (130, 0.25, 0.76),  # elapsed 130s > 120s window — blocked
        (150, 0.40, 0.80),
    ])
    assert state.action != "scalp" or state.up_fill_price is None
    assert not state.orders or all(not o.filled for o in state.orders)


def test_scalp_hold_to_settle(tmp):
    """Opt-out: target=0 → buy ≤30¢ and hold (no TP)."""
    sim = scalp_sim(tmp, target=0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.18, 0.83),
        (100, 0.40, 0.80),
        (280, 0.50, 0.75),
    ])
    assert state.action == "scalp" and "hold" in state.action_reason
    assert state.up_fill_price == 0.18 and state.tp_side is None and state.stop_time_left is None
    row = sim.settle(state, "Up", 1, 2, None)
    assert float(row["pnl"]) == 6.56  # 8 − 1.44


def test_scalp_tp(tmp):
    """Default path: buy ≤30¢ → ladder half @40¢, rest @60¢ (direct jump fills both)."""
    sim = scalp_sim(tmp)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (60, 0.40, 0.38),  # up bid = 1−0.38 = 0.62 ≥ 0.60
    ])
    assert state.action == "scalp" and state.up_fill_price == 0.25 and state.up_taker
    assert state.tp_side == "Up" and state.tp_contracts == 8
    assert [(c, round(p * 100)) for _, c, p, _ in state.tp_sales] == [(4, 40), (4, 60)]
    row = sim.settle(state, "Down", 1, 2, None)
    assert float(row["pnl"]) == 2.00  # 4×0.40 + 4×0.60 − 8×0.25


def test_scalp_ladder_partial_then_settle(tmp):
    """Bid reaches 40¢ only: bank half, remaining half settles (hedged loss)."""
    sim = scalp_sim(tmp)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (60, 0.40, 0.55),  # up bid = 0.45 ≥ 0.40, < 0.60
        (100, 0.40, 0.70),  # bid falls back; no second sale
    ])
    assert state.tp_side == "Up" and state.tp_contracts == 4
    assert state.held("Up") == 4
    row = sim.settle(state, "Down", 1, 2, None)
    assert float(row["pnl"]) == -0.40  # 4×0.40 − 8×0.25; remainder loses


def test_scalp_ladder_off_all_in(tmp):
    """ladder_first=0 → all-in at target (legacy TP60)."""
    sim = scalp_sim(tmp, ladder_first=0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (60, 0.40, 0.38),
    ])
    assert state.tp_contracts == 8
    row = sim.settle(state, "Down", 1, 2, None)
    assert float(row["pnl"]) == 2.80  # (0.60 − 0.25) × 8


def test_scalp_split_entry_and_tranche_tps(tmp):
    """Split: 4 @≤30¢ → TP60; 4 more @≤20¢ → TP40 (deep tranche exits first)."""
    sim = scalp_sim(tmp, ladder_first=0, split_entry=20, split_target=40)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),   # first half: 4 Up @25
        (40, 0.18, 0.83),   # second half: 4 Up @18 (≤20)
        (60, 0.40, 0.55),   # up bid 45¢ → deep tranche sells 4 @40
        (80, 0.40, 0.38),   # up bid 62¢ → first tranche sells 4 @60
    ])
    assert state.contracts("Up") == 8
    assert [(c, round(p * 100)) for _, c, p, _ in state.tp_sales] == [(4, 40), (4, 60)]
    row = sim.settle(state, "Down", 1, 2, None)
    assert float(row["pnl"]) == 2.28  # 4×0.40 + 4×0.60 − (4×0.25 + 4×0.18)


def test_scalp_split_second_expires(tmp):
    """Ask never falls to the split level: only the first half is bought."""
    sim = scalp_sim(tmp, ladder_first=0, split_entry=20, split_target=40)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (100, 0.35, 0.66),
    ])
    assert state.contracts("Up") == 4
    row = sim.settle(state, "Up", 1, 2, None)
    assert float(row["pnl"]) == 3.00  # 4×(1 − 0.25)


def test_scalp_delta_cap(tmp):
    """Adverse move at entry above the USD cap → no entry; below it → entry."""
    sim = scalp_sim(tmp, ladder_first=0, delta_cap=20.0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
    ], btc=99_970.0, ptb=100_000.0)  # BTC −$30 vs PTB; buying Up is $30 adverse > $20 cap
    assert state.action != "scalp" and state.contracts("Up") == 0

    sim2 = scalp_sim(tmp, ladder_first=0, delta_cap=20.0)
    state2 = run_window(sim2, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
    ], btc=99_990.0, ptb=100_000.0)  # −$10 adverse ≤ cap
    assert state2.action == "scalp" and state2.contracts("Up") == 8


def test_scalp_trade_hours(tmp):
    """--scalp-hours gate: window start (14:00 UTC in tests) inside range trades, outside skips."""
    ticks = [(0, 0.50, 0.51), (20, 0.25, 0.76)]
    inside = scalp_sim(tmp, ladder_first=0, trade_hours=(11, 17), hours_offset=0.0)
    state = run_window(inside, ticks)
    assert state.action == "scalp" and state.contracts("Up") == 8

    outside = scalp_sim(tmp, ladder_first=0, trade_hours=(17, 20), hours_offset=0.0)
    state2 = run_window(outside, ticks)
    assert state2.action != "scalp" and state2.contracts("Up") == 0


def test_trade_hours_blocks_dual(tmp):
    """--trade-hours is strategy-agnostic: a dual outside the range never places."""
    sim = new_sim(tmp, trade_hours=(17, 20))  # test window starts 14:00 UTC, offset 0
    state = run_window(sim, [(0, 0.51, 0.50), (20, 0.30, 0.70)])
    assert state.placed_time_left is None and state.fill_type == "none"

    sim2 = new_sim(tmp, trade_hours=(11, 17))
    state2 = run_window(sim2, [(0, 0.51, 0.50), (20, 0.30, 0.70)])
    assert state2.placed_time_left is not None


def test_scalp_miss_is_loss(tmp):
    """No TP → hold to settle on cheap side loses when that side loses."""
    sim = scalp_sim(tmp)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (100, 0.40, 0.70),  # up bid = 0.30 — never reaches 60¢
        (280, 0.20, 0.85),
    ])
    assert state.tp_side is None and state.up_fill_price == 0.25
    row = sim.settle(state, "Down", 1, 2, None)
    assert float(row["pnl"]) == -2.0  # −0.25 × 8


def test_scalp_ignores_brief_wick(tmp):
    """Optional stop: brief wick under stop → stay; later TP."""
    sim = scalp_sim(tmp, entry=20, target=30, stop=10, confirm=5)
    state = run_window(sim, [
        (0, 0.18, 0.83),
        (10, 0.50, 0.95),
        (12, 0.50, 0.95),
        (14, 0.45, 0.70),
    ])
    assert state.stop_time_left is None
    assert state.tp_side == "Up"


def test_scalp_confirmed_stop(tmp):
    """Optional stop: bid ≤ stop for ≥ confirm seconds → flatten."""
    sim = scalp_sim(tmp, entry=20, target=0, stop=10, confirm=5)
    state = run_window(sim, [
        (0, 0.18, 0.83),
        (10, 0.50, 0.95),
        (16, 0.50, 0.95),
    ])
    assert state.stop_side == "Up" and state.stop_price == 0.05
    assert any("stop_sold_up" in n for n in state.notes)


def test_scalp_time_exit(tmp):
    """Optional time exit: flatten at exit_left on live bid."""
    sim = scalp_sim(tmp, entry=20, target=0, exit_left=30, stop=0)
    state = run_window(sim, [
        (0, 0.18, 0.83),
        (100, 0.40, 0.80),
        (280, 0.50, 0.75),
    ])
    assert state.stop_side == "Up" and abs(state.stop_price - 0.25) < 1e-9
    assert any("time_sold_up" in n for n in state.notes)


def test_scalp_only_when_mixed(tmp):
    """Default scalp gate matches dual: only buy cheap when structure is mixed."""
    sim = scalp_sim(tmp, require_structure="mixed")
    seed_up_moves(sim, START)
    state = run_window(sim, [(0, 0.50, 0.51), (20, 0.25, 0.76)], btc=PTB, ptb=PTB)
    assert state.structure == "up"
    assert state.placed_time_left is None

    sim2 = scalp_sim(tmp, require_structure="mixed")
    seed_mixed_moves(sim2, START)
    state2 = run_window(sim2, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (60, 0.40, 0.38),
    ], btc=PTB, ptb=PTB)
    assert state2.structure == "mixed"
    assert state2.action == "scalp"
    assert state2.up_fill_price == 0.25
    assert "structure_mixed" in state2.action_reason


def test_scalp_rsi_zone(tmp):
    """Optional --rsi-zone: skip when RSI outside band or unknown; allow when inside."""
    # No moves → RSI unknown → skip when zone set
    sim = scalp_sim(tmp, rsi_zone=(70, 100))
    state = run_window(sim, [(0, 0.50, 0.51), (20, 0.25, 0.76)], btc=PTB, ptb=PTB)
    assert state.rsi is None and state.placed_time_left is None

    # All-up moves → RSI 100 → enter
    sim2 = scalp_sim(tmp, rsi_zone=(70, 100))
    seed_up_moves(sim2, START)
    state2 = run_window(sim2, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (60, 0.40, 0.38),
    ], btc=PTB, ptb=PTB)
    assert state2.rsi is not None and state2.rsi >= 70
    assert state2.action == "scalp" and state2.up_fill_price == 0.25
    assert "rsi_" in state2.action_reason

    # Mixed → mid RSI → skip 70–100
    sim3 = scalp_sim(tmp, rsi_zone=(70, 100))
    seed_mixed_moves(sim3, START, n=24)
    state3 = run_window(sim3, [(0, 0.50, 0.51), (20, 0.25, 0.76)], btc=PTB, ptb=PTB)
    assert state3.rsi is not None and state3.rsi < 70
    assert state3.placed_time_left is None


def test_scalp_rsi_good_mix(tmp):
    """Default-style good-mix: Up only if RSI<40, Down only if RSI>60; unknown skips."""
    # Unknown RSI → skip
    sim = scalp_sim(tmp, ladder_first=0, rsi_good_mix=True)
    state = run_window(sim, [(0, 0.50, 0.51), (20, 0.25, 0.76)], btc=PTB, ptb=PTB)
    assert state.rsi is None and state.action != "scalp" and "rsi_unknown" in state.notes

    # Down regime (low RSI) + cheap Up → good mix → enter
    up_ok = scalp_sim(tmp, ladder_first=0, rsi_good_mix=True)
    seed_down_moves(up_ok, START)
    state_up = run_window(up_ok, [(0, 0.50, 0.51), (20, 0.25, 0.76)], btc=PTB, ptb=PTB)
    assert state_up.rsi is not None and state_up.rsi < 40
    assert state_up.action == "scalp" and state_up.contracts("Up") == 8

    # Up regime (high RSI) + cheap Up → contra → skip
    up_bad = scalp_sim(tmp, ladder_first=0, rsi_good_mix=True)
    seed_up_moves(up_bad, START)
    state_bad = run_window(up_bad, [(0, 0.50, 0.51), (20, 0.25, 0.76)], btc=PTB, ptb=PTB)
    assert state_bad.rsi is not None and state_bad.rsi > 60
    assert state_bad.action != "scalp" and "rsi_mix" in state_bad.notes

    # Up regime + cheap Down → good mix → enter
    dn_ok = scalp_sim(tmp, ladder_first=0, rsi_good_mix=True)
    seed_up_moves(dn_ok, START)
    state_dn = run_window(dn_ok, [(0, 0.50, 0.51), (20, 0.76, 0.25)], btc=PTB, ptb=PTB)
    assert state_dn.action == "scalp" and state_dn.contracts("Down") == 8


def test_savior_scales_with_duration(tmp):
    """50% arm / 10% stall / 20% force → 2:30+0:30+1:00 / 7:30+1:30+3:00 / 30:00+6:00+12:00."""
    s5 = scalp_sim(tmp, savior_left_pct=50.0, savior_force_left_pct=20.0, savior_stall_pct=10.0, duration=5)
    s15 = scalp_sim(tmp, savior_left_pct=50.0, savior_force_left_pct=20.0, savior_stall_pct=10.0, duration=15)
    s60 = scalp_sim(tmp, savior_left_pct=50.0, savior_force_left_pct=20.0, savior_stall_pct=10.0, duration=60)
    assert s5.savior_left_seconds() == 150 and s5.savior_stall_seconds() == 30 and s5.savior_force_left_seconds() == 60
    assert s15.savior_left_seconds() == 450 and s15.savior_stall_seconds() == 90 and s15.savior_force_left_seconds() == 180
    assert s60.savior_left_seconds() == 1800 and s60.savior_stall_seconds() == 360 and s60.savior_force_left_seconds() == 720
    assert scalp_sim(tmp, savior_left_pct=0.0).savior_left_seconds() == 0.0
    assert scalp_sim(tmp, savior_left_pct=50.0, savior_stall_pct=0.0).savior_stall_seconds() == 0.0


def test_savior_favorable_locks_and_exits(tmp):
    """Winning our side → favorable cut; flatten when bid reaches locked cut (ok immediately)."""
    sim = scalp_sim(tmp, target=0, savior_left_pct=25.0, savior_force_left_pct=10.0, savior_stall_pct=10.0)
    # Fill Up @20¢; BTC +0.2% → winner Up; arm at 70s left with up bid 40¢ ≥ cut ~34¢
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.20, 0.81),
        (100, 0.45, 0.56),
        (230, 0.55, 0.60),
    ], btc=PTB * 1.002, ptb=PTB)
    assert state.savior_cut_cents is not None and state.savior_cut_cents > 20
    assert state.stop_side == "Up" and state.stop_time_left == 70
    assert any("savior_sold_up" in n for n in state.notes)
    assert any("profit_" in n and "favorable" in n for n in state.notes)


def test_savior_adverse_waits_until_force(tmp):
    """Adverse lock does not sell at arm; force-flatten at force_left when stall is off."""
    sim = scalp_sim(tmp, target=0, savior_left_pct=25.0, savior_force_left_pct=20.0, savior_stall_pct=0.0)
    # arm @75s left, force @60s left; up bid = 1 - down_ask
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 20, 0.20, 0.81, btc=PTB * 0.998, ptb=PTB)  # fill @20
    # 70s left: arm+lock, bid 15¢ < entry → watch (no sell)
    sim.on_tick(START + 230, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)
    state = sim.current
    assert state.savior_cut_cents is not None and state.savior_cut_cents <= 20
    assert state.stop_time_left is None
    assert any("adverse" in n for n in state.notes)
    sim.on_tick(START + 245, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # 55s left ≤ force
    state = sim.finish_window()
    assert state.stop_side == "Up" and state.stop_time_left == 55
    assert any("force_" in n and "savior_sold_up" in n for n in state.notes)


def test_savior_adverse_room_no_instant_recover(tmp):
    """Adverse: bid back to entry does NOT sell immediately — needs room (stall)."""
    sim = scalp_sim(tmp, target=0, savior_left_pct=25.0, savior_force_left_pct=5.0, savior_stall_pct=10.0)
    # stall = 30s on 5m
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 20, 0.20, 0.81, btc=PTB * 0.998, ptb=PTB)  # fill @20
    sim.on_tick(START + 230, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # arm adverse, bid 15
    assert sim.current.savior_cut_cents <= 20 and sim.current.stop_time_left is None
    # bid back to entry 20¢ — room, not an instant recover sell
    sim.on_tick(START + 240, 0.55, 0.80, btc=PTB * 0.998, ptb=PTB)  # 60s left, progress
    assert sim.current.stop_time_left is None
    assert not any("recover_" in n for n in sim.current.notes)


def test_savior_stall_sells_without_progress(tmp):
    """After arm, flat bid for stall_seconds → stall sell (duration-scaled room used up)."""
    sim = scalp_sim(tmp, target=0, savior_left_pct=25.0, savior_force_left_pct=5.0, savior_stall_pct=10.0)
    # arm @75s, stall 30s, force @15s
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 20, 0.20, 0.81, btc=PTB * 0.998, ptb=PTB)
    sim.on_tick(START + 230, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # arm @70s, bid 15
    assert sim.current.stop_time_left is None
    # 25s later still flat → stall (70-45=25 < 30, still watching)
    sim.on_tick(START + 255, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # 45s left
    assert sim.current.stop_time_left is None
    # 31s after arm with no new high → stall sell
    sim.on_tick(START + 261, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # 39s left; 70-39=31 ≥ 30
    state = sim.finish_window()
    assert state.stop_side == "Up" and any("stall_" in n and "savior_sold_up" in n for n in state.notes)


def test_savior_progress_resets_stall(tmp):
    """New high bid after arm resets the stall clock — keep monitoring while climbing."""
    # force very late (1% = 3s) so stall can fire first
    sim = scalp_sim(tmp, target=0, savior_left_pct=25.0, savior_force_left_pct=1.0, savior_stall_pct=10.0)
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 20, 0.20, 0.81, btc=PTB * 0.998, ptb=PTB)
    sim.on_tick(START + 230, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # arm bid 15 @70s
    # Almost stall, then a new high → clock resets
    sim.on_tick(START + 258, 0.55, 0.85, btc=PTB * 0.998, ptb=PTB)  # 42s left; 28s no progress
    assert sim.current.stop_time_left is None
    sim.on_tick(START + 260, 0.55, 0.82, btc=PTB * 0.998, ptb=PTB)  # bid 18 new high @40s left
    assert sim.current.stop_time_left is None
    # Another 28s flat from the new high — still under stall
    sim.on_tick(START + 288, 0.55, 0.82, btc=PTB * 0.998, ptb=PTB)  # 12s left; 40-12=28 < 30
    assert sim.current.stop_time_left is None
    # Stall from last progress (still above force @3s)
    sim.on_tick(START + 291, 0.55, 0.82, btc=PTB * 0.998, ptb=PTB)  # 9s left; 40-9=31 ≥ 30
    state = sim.finish_window()
    assert state.stop_side == "Up" and any("stall_" in n for n in state.notes)


def test_savior_locks_once(tmp):
    """Cut is locked on first arm tick; later BTC Δ does not rewrite it."""
    sim = scalp_sim(tmp, target=0, savior_left_pct=25.0)
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 20, 0.20, 0.81, btc=PTB * 1.002, ptb=PTB)
    sim.on_tick(START + 100, 0.45, 0.70, btc=PTB * 1.002, ptb=PTB)  # bid 30¢ — below typical favorable cut
    sim.on_tick(START + 230, 0.55, 0.70, btc=PTB * 1.002, ptb=PTB)  # arm, lock, bid still 30
    state = sim.current
    locked = state.savior_cut_cents
    assert locked is not None and state.stop_time_left is None
    # Flip BTC hard against us — cut must stay locked
    sim.on_tick(START + 240, 0.55, 0.70, btc=PTB * 0.995, ptb=PTB)
    assert state.savior_cut_cents == locked
    assert sum(1 for n in state.notes if n.startswith("savior_locked_")) == 1
    # Bid reaches locked cut → sell
    other = 1.0 - (locked / 100.0)
    sim.on_tick(START + 250, 0.55, other, btc=PTB * 0.995, ptb=PTB)
    state = sim.finish_window()
    assert state.stop_side == "Up" and any("savior_sold_up" in n for n in state.notes)


def test_savior_tp_takes_precedence(tmp):
    """Take-profit still wins when bid hits TP on/after the arm tick."""
    sim = scalp_sim(tmp, target=60, savior_left_pct=25.0)
    state = run_window(sim, [
        (0, 0.50, 0.51),
        (20, 0.25, 0.76),
        (230, 0.40, 0.38),  # up bid 62¢ ≥ TP60; also past arm (75s)
    ], btc=PTB * 1.001, ptb=PTB)
    assert state.tp_side == "Up" and state.stop_time_left is None
    assert not any("savior_sold" in n for n in state.notes)


def test_both_fill_and_lowest_times(tmp):
    sim = new_sim(tmp)
    state = run_window(sim, [(0, 0.50, 0.51), (40, 0.29, 0.72), (100, 0.35, 0.66), (200, 0.80, 0.25), (250, 0.85, 0.22)])
    assert state.placed_time_left == 300
    assert state.up_ask_at_place == 0.50 and state.down_ask_at_place == 0.51
    assert state.lowest_up == 0.29 and state.lowest_up_time_left == 260
    assert state.lowest_down == 0.22 and state.lowest_down_time_left == 50
    assert state.up_fill_time_left == 260 and state.down_fill_time_left == 100
    assert state.fill_type == "both"
    row = sim.settle(state, "Down", 82900.0, 82850.0, -12.5)
    assert row["pnl"] == "3.2000", row["pnl"]
    assert row["capital_after"] == "103.2000"


def test_one_side_win_and_loss(tmp):
    sim = new_sim(tmp)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.28, 0.73), (290, 0.68, 0.33)])
    assert state.fill_type == "only_up"
    assert sim.settle(state, "Up", 1, 2, None)["pnl"] == "5.6000"
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.28, 0.73), (290, 0.68, 0.33)])
    assert sim.settle(state, "Down", 1, 2, None)["pnl"] == "-2.4000"
    assert sim.capital == 103.2


def test_no_fill_and_unknown(tmp):
    sim = new_sim(tmp)
    state = run_window(sim, [(0, 0.50, 0.51), (150, 0.45, 0.56)])
    assert state.fill_type == "none"
    assert sim.settle(state, "Up", 1, 2, None)["pnl"] == "0.0000"
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.20, 0.81)])
    row = sim.settle(state, "UNKNOWN", 0, 0, None)
    assert row["pnl"] == "" and "unsettled" in row["notes"] and sim.capital == 100.0


def new_preopen_sim(tmp, limit=40, contracts=8, capital=100.0, **kwargs):
    kwargs.setdefault("cancel_left_pct", 0.0)  # most unit tests; production default is 67
    kwargs.setdefault("savior_left_pct", 0.0)
    return PreopenDualSim(
        "btc", 5, limit, contracts, None, os.path.join(tmp, "preopen-trades.csv"),
        capital, "default", **kwargs,
    )


def test_preopen_dual_both_fill_hold(tmp):
    """Both next asks ≤40 during prior window → both maker-fill @40 (+20¢ settle edge)."""
    sim = new_preopen_sim(tmp)
    next_start, next_end = END, END + 300
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.38, 0.40, seconds_to_open=200)
    status = sim.probe_status()
    assert status["summary"] == "preopen_both"
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2", now=next_start)
    assert state.action_reason == "preopen_both"
    assert state.fill_type == "both"
    assert state.up_fill_price == 0.40 and state.down_fill_price == 0.40
    row = sim.settle(state, "Up", 100.0, 100.1, None)
    assert float(row["pnl"]) == round(8 - 2 * 0.40 * 8, 4)  # +$1.60


def test_preopen_dual_only_one_side_no_early_reprice(tmp):
    """One side fills @40 → other stays @40 on fill (no 1−P); first rung after full step."""
    sim = new_preopen_sim(tmp)
    next_start, next_end = END, END + 300
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.38, 0.55, seconds_to_open=250)
    down = next(o for o in sim._probe_orders if o.side == "Down")
    assert not down.filled and abs(down.price - 0.40) < 1e-9
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2", now=next_start)
    assert state.fill_type == "only_up"
    assert abs(next(o for o in state.orders if o.side == "Down").price - 0.40) < 1e-9


def test_preopen_dual_ladder_steps_open_leg(tmp):
    """One-sided → first rung after one full interval, then every 10s; no cover ever."""
    sim = new_preopen_sim(tmp)
    assert abs(sim.ladder_step_seconds - 10.0) < 1e-9
    assert sim.ladder_rungs() == [0.45, 0.50, 0.55, 0.60]
    assert abs(sim.ladder_step_interval() - 10.0) < 1e-9
    next_start, next_end = END, END + 300
    # Fill after open (not preopen) so the ladder clock is easy to assert.
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.55, 0.55, seconds_to_open=200)  # neither fills
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2",
                             now=next_start, decision_pending=False)
    assert state.fill_type == "none"
    # Up fills @40; Down stays @40 until one full interval
    sim.on_tick(next_start + 30, 0.40, 0.70)
    down = next(o for o in state.orders if o.side == "Down")
    assert state.contracts("Up") == 8 and not down.filled
    assert abs(down.price - 0.40) < 1e-9
    # still under one step → no rung
    sim.on_tick(next_start + 35, 0.80, 0.70)
    assert abs(next(o for o in state.orders if o.side == "Down").price - 0.40) < 1e-9
    # +10s → 45; +20s → 50; +30s → 55; +40s → 60
    sim.on_tick(next_start + 40, 0.80, 0.70)
    assert next(o for o in state.orders if o.side == "Down").price == 0.45
    assert "ladder_down_40c_to_45c_" in (state.action_reason or "")
    sim.on_tick(next_start + 50, 0.80, 0.70)
    assert next(o for o in state.orders if o.side == "Down").price == 0.50
    sim.on_tick(next_start + 60, 0.80, 0.70)
    assert next(o for o in state.orders if o.side == "Down").price == 0.55
    sim.on_tick(next_start + 70, 0.80, 0.70)
    assert next(o for o in state.orders if o.side == "Down").price == 0.60
    # late window: still at top, never hedge/cover
    sim.on_tick(next_start + 250, 0.80, 0.70)
    assert not any(o.kind == "hedge" for o in state.orders)
    down = next(o for o in state.orders if o.side == "Down")
    assert not down.filled and abs(down.price - 0.60) < 1e-9


def test_preopen_dual_cancel_no_fill(tmp):
    """Neither side filled by cancel_left → cancel both (default 67% left)."""
    sim = new_preopen_sim(tmp, cancel_left_pct=67.0)
    # 5m × 67% = 201s left
    assert abs(sim.cancel_left_seconds() - 201.0) < 1e-9
    next_start, next_end = END, END + 300
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.55, 0.55, seconds_to_open=200)
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2",
                             now=next_start, decision_pending=False)
    assert state.fill_type == "none"
    # Still above cancel threshold (remaining 250 > 201)
    sim.on_tick(next_start + 50, 0.80, 0.80)
    assert state.cancelled_time_left is None and state.fill_type == "none"
    # remaining=200 ≤ 201 → cancel
    sim.on_tick(next_start + 100, 0.80, 0.80)
    assert state.cancelled_time_left is not None
    assert any("cancelled_no_fill" in n for n in state.notes)


def test_preopen_dual_no_cover_late(tmp):
    """≤60s left one-sided → still no sized cover (ladder only)."""
    sim = new_preopen_sim(tmp)
    next_start, next_end = END, END + 300
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.55, 0.38, seconds_to_open=200)
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2",
                             now=next_start, decision_pending=False)
    ptb, btc_up = 100.0, 100.20
    sim.on_tick(next_start + 250, 0.80, 0.20, btc=btc_up, ptb=ptb)
    assert not any(o.kind == "hedge" for o in state.orders)
    assert state.contracts("Up") == 0
    assert state.contracts("Down") == 8


def test_preopen_dual_rest_fills_after_open(tmp):
    """Neither fills preopen; both keep resting and fill when asks dip after open."""
    sim = new_preopen_sim(tmp)
    next_start, next_end = END, END + 300
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.52, 0.51, seconds_to_open=200)
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2",
                             now=next_start, decision_pending=False)
    assert state.fill_type == "none"
    sim.on_tick(next_start + 5, 0.40, 0.40)
    assert state.fill_type == "both"
    assert state.up_fill_price == 0.40 and state.down_fill_price == 0.40


def test_preopen_dual_handoff_and_next_probe(tmp):
    """Current window keeps handed-off orders while a new next probe runs in parallel."""
    sim = new_preopen_sim(tmp)
    w1, w1_end = END, END + 300
    w2, w2_end = w1_end, w1_end + 300
    sim.begin_next_probe(w1, w1_end)
    sim.on_next_tick(0.52, 0.38, seconds_to_open=200)
    assert "preopen_only_down" in sim.probe_status()["summary"]
    state = sim.start_window(w1, w1_end, f"btc-updown-5m-{w1}", "2",
                             now=w1, decision_pending=False)
    assert state.fill_type == "only_down"
    # Open leg still @limit on fill (first rung waits one step)
    assert abs(next(o for o in state.orders if o.side == "Up").price - 0.40) < 1e-9
    sim.begin_next_probe(w2, w2_end)
    sim.on_next_tick(0.50, 0.50, seconds_to_open=300)
    assert sim.probe_status()["window_start"] == w2
    # Ask 40 ≤ resting 40 → Up fills
    sim.on_tick(w1 + 30, 0.40, 0.60)
    assert state.fill_type == "both"
    sim.on_next_tick(0.40, 0.40, seconds_to_open=100)
    assert sim.probe_status()["summary"] == "preopen_both"


def test_preopen_dual_mismatch_places_fallback_keeps_next_probe(tmp):
    """Re-enter window while probe already on next: still rest both now; keep next probe."""
    sim = new_preopen_sim(tmp)
    w1, w1_end = END, END + 300
    w2, w2_end = w1_end, w1_end + 300
    sim.begin_next_probe(w2, w2_end)
    sim.on_next_tick(0.50, 0.50, seconds_to_open=280)
    state = sim.start_window(w1, w1_end, f"btc-updown-5m-{w1}", "9",
                             now=w1 + 5, decision_pending=False)
    assert "preopen_open_fallback" in state.notes
    assert sim.probe_status()["window_start"] == w2


def test_preopen_dual_no_probe_places_fallback(tmp):
    """First window / no prior probe: still rest both @limit on open."""
    sim = new_preopen_sim(tmp)
    w1, w1_end = END, END + 300
    state = sim.start_window(w1, w1_end, f"btc-updown-5m-{w1}", "1",
                             now=w1, decision_pending=False)
    assert "preopen_open_fallback" in state.notes
    assert len(state.orders) == 2


def test_preopen_dual_maker_rebate_on_both_fill(tmp):
    """Both@40 maker: settle edge plus 25% of taker fee as rebate."""
    sim = new_preopen_sim(tmp)
    next_start, next_end = END, END + 300
    sim.begin_next_probe(next_start, next_end)
    sim.on_next_tick(0.40, 0.40, seconds_to_open=200)
    state = sim.start_window(next_start, next_end, f"btc-updown-5m-{next_start}", "2", now=next_start)
    # Taker fee 200 bps (2%); maker pays 0 and receives 25% of that on each fill.
    fee, pnl = sim.compute_result(state, "Up", maker_fee_bps=0, taker_fee_bps=200)
    notional = 2 * 0.40 * 8  # 6.40
    rebate = notional * 200 / 10000.0 * 0.25  # 0.032
    settle = 8 - notional  # +$1.60
    assert fee == round(-rebate, 4)
    assert pnl == round(settle + rebate, 4)


def new_gap_sim(tmp, limit=1, contracts=8, capital=100.0):
    return GapDualSim(
        "btc", 5, limit, contracts, None, os.path.join(tmp, "gap-trades.csv"),
        capital, "default", cancel_left_pct=0.0, savior_left_pct=0.0,
    )


def test_gap_dual_places_on_proper_loser_dip(tmp):
    """Up loser at 38¢ (≤40), Down 63¢ → buy Up @37, Down @62 (37+62=99)."""
    sim = new_gap_sim(tmp)
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START,
                             decision_pending=False)
    sim.on_tick(START + 1, 0.50, 0.51)  # balanced — no place
    assert state.placed_time_left is None
    sim.on_tick(START + 20, 0.45, 0.56)  # loser 45 > 40 — still no
    assert state.placed_time_left is None
    sim.on_tick(START + 40, 0.38, 0.63)  # proper loser dip
    assert state.placed_time_left is not None
    assert state.action_reason == "lose_up_38c_win_down_63c_buy_37c_other_62c"
    up = next(o for o in state.orders if o.side == "Up")
    down = next(o for o in state.orders if o.side == "Down")
    assert up.price == 0.37 and down.price == 0.62
    assert round(up.price + down.price, 4) == 0.99


def test_gap_dual_both_fill_settle_edge(tmp):
    """Both limits fill → +1¢/contract settle (= $0.08 at C=8) before fees."""
    sim = new_gap_sim(tmp)
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START,
                             decision_pending=False)
    sim.on_tick(START + 1, 0.38, 0.63)  # place Up 37 / Down 62
    sim.on_tick(START + 30, 0.37, 0.62)
    assert state.fill_type == "both"
    row = sim.settle(state, "Up", 100.0, 100.1, None)
    assert float(row["pnl"]) == round(8 - (0.37 + 0.62) * 8, 4)  # +0.08


def test_gap_dual_no_place_until_proper_lose(tmp):
    sim = new_gap_sim(tmp)
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START,
                             decision_pending=False)
    sim.on_tick(START + 1, 0.50, 0.51)
    sim.on_tick(START + 50, 0.42, 0.59)  # 42 > 40
    assert state.placed_time_left is None
    sim.on_tick(START + 100, 0.40, 0.61)
    assert state.action_reason.startswith("lose_up_40c_win_down_61c")


def new_farm_sim(tmp, limit=1, contracts=8, capital=100.0, lose_max=10, win_min=90):
    return FarmDualSim(
        "btc", 5, limit, contracts, None, os.path.join(tmp, "farm-trades.csv"),
        capital, "default", cancel_left_pct=0.0, savior_left_pct=0.0,
        lose_max_cents=lose_max, win_min_cents=win_min,
    )


def test_farm_dual_sequential_99_pair(tmp):
    """Up 93 / Down 7 → rest Down@6; after fill rest Up@93 (99¢ pair)."""
    sim = new_farm_sim(tmp)
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START,
                             decision_pending=False)
    sim.on_tick(START + 1, 0.50, 0.51)  # not decided
    assert state.placed_time_left is None
    sim.on_tick(START + 60, 0.85, 0.16)  # loser 16 > 10 — still wait
    assert state.placed_time_left is None
    sim.on_tick(START + 120, 0.93, 0.07)  # decided: Down@7 → buy@6
    assert state.placed_time_left is not None
    assert state.action_reason.startswith("farm_lose_down_7c_win_up_93c_buy_6c")
    down = next(o for o in state.orders if o.side == "Down")
    assert down.price == 0.06 and not down.filled
    assert not any(o.side == "Up" for o in state.orders)
    # Loser fills at 6¢ → place Up @93
    sim.on_tick(START + 150, 0.93, 0.06)
    assert down.filled and down.fill_price == 0.06
    up = next(o for o in state.orders if o.side == "Up")
    assert up.price == 0.93
    assert round(down.fill_price + up.price, 4) == 0.99
    assert "farm_pair_win_up_93c_after_lose_6c" in state.action_reason


def test_farm_dual_both_fill_settle_edge(tmp):
    """Both legs fill → +1¢/contract settle before fees."""
    sim = new_farm_sim(tmp)
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START,
                             decision_pending=False)
    sim.on_tick(START + 1, 0.93, 0.07)
    sim.on_tick(START + 30, 0.93, 0.06)  # Down fills @6 → Up@93 resting
    sim.on_tick(START + 60, 0.93, 0.06)  # Up fills @93
    assert state.fill_type == "both"
    row = sim.settle(state, "Up", 100.0, 100.1, None)
    assert float(row["pnl"]) == round(8 - (0.06 + 0.93) * 8, 4)  # +0.08


def test_place_at_and_taker_fill(tmp):
    sim = new_sim(tmp, place_at=120)
    # dips before placement count toward lowest, not toward fills
    state = run_window(sim, [(0, 0.50, 0.51), (30, 0.20, 0.81), (180, 0.25, 0.76), (250, 0.40, 0.61)])
    assert state.lowest_up == 0.20 and state.lowest_up_time_left == 270
    assert state.placed_time_left == 120
    assert state.up_taker and state.up_fill_price == 0.25 and state.up_fill_time_left == 120
    assert state.down_fill_time_left is None
    fee, pnl = sim.compute_result(state, "Up", maker_fee_bps=0, taker_fee_bps=200)
    assert fee == 0.04 and pnl == round(8 - 2.0 - 0.04, 4), (fee, pnl)
    row = sim.settle(state, "Up", 1, 2, None, taker_fee_bps=200)
    assert "up_taker" in row["notes"]


def test_joined_late_not_traded(tmp):
    sim = new_sim(tmp)
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START + 285)
    sim.on_tick(START + 285, 0.0, 0.01)
    sim.on_tick(START + 290, 0.99, 0.01)
    state = sim.finish_window()
    assert not state.trading and state.placed_time_left is None
    assert state.fill_type == "none" and state.lowest_down == 0.01
    row = sim.settle(state, "Up", 1, 2, None)
    assert row["pnl"] == "0.0000" and row["notes"] == "joined_late_285s;not_traded", row["notes"]
    assert sim.capital == 100.0
    # an on-time start still trades
    assert run_window(sim, [(0, 0.29, 0.72)]).fill_type == "only_up"


def test_no_ptb_not_traded_even_on_time(tmp):
    sim = new_sim(tmp)
    sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START, skip_reason="no_ptb")
    sim.on_tick(START + 1, 0.29, 0.72)
    state = sim.finish_window()
    assert not state.trading and state.fill_type == "none" and state.lowest_up == 0.29
    row = sim.settle(state, "Up", 1, 2, None)
    assert row["pnl"] == "0.0000" and row["notes"] == "no_ptb;not_traded", row["notes"]


def test_prev_move_filter(tmp):
    sim = new_sim(tmp)
    assert sim.max_prev_move_pct == 0.0
    assert sim.prev_move_skip_reason(5.0) is None
    assert sim.prev_move_skip_reason(None) is None
    sim.max_prev_move_pct = 0.10
    assert sim.prev_move_skip_reason(0.05) is None
    assert sim.prev_move_skip_reason(None) == "prev_move_unknown"
    assert sim.prev_move_skip_reason(0.10) == "prev_move_+0.100pct"
    assert sim.prev_move_skip_reason(-0.25) == "prev_move_-0.250pct"


def test_decision_pending_holds_orders(tmp):
    sim = new_sim(tmp)
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START, decision_pending=True)
    sim.on_tick(START + 1, 0.25, 0.76)
    assert state.placed_time_left is None and state.lowest_up == 0.25
    sim.resolve_decision(state, None)
    sim.on_tick(START + 4, 0.45, 0.56)
    sim.on_tick(START + 60, 0.29, 0.72)
    assert state.placed_time_left == 296 and state.up_fill_time_left == 240 and not state.up_taker
    sim.finish_window()

    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START, decision_pending=True)
    sim.resolve_decision(state, "prev_move_+0.150pct")
    sim.on_tick(START + 60, 0.20, 0.81)
    assert not state.trading and state.fill_type == "none"
    assert state.notes == ["prev_move_+0.150pct", "not_traded"]


def test_cancel_when_nothing_fills(tmp):
    sim = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default",
                  require_structure="", allow_balanced=True, cancel_left_pct=40.0, stop_loss_seconds=0,
                  savior_left_pct=0.0)
    assert sim.cancel_left_seconds() == 120
    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 1, 0.50, 0.51)
    sim.on_tick(START + 179, 0.45, 0.56)
    assert state.cancelled_time_left is None
    sim.on_tick(START + 180, 0.45, 0.56)
    sim.on_tick(START + 250, 0.20, 0.81)
    assert state.cancelled_time_left == 120 and state.fill_type == "none" and state.lowest_up == 0.20
    assert "cancelled_no_fill_at_02:00_left" in state.notes
    sim.finish_window()

    state = sim.start_window(START, END, f"btc-updown-5m-{START}", "1", now=START)
    sim.on_tick(START + 1, 0.50, 0.51)
    sim.on_tick(START + 60, 0.29, 0.72)
    sim.on_tick(START + 250, 0.80, 0.21)
    assert state.cancelled_time_left is None and state.fill_type == "both"
    sim.finish_window()

    sim15 = DualSim("btc", 15, 30, 8, None, os.path.join(tmp, "t15.csv"), 100, "test",
                    require_structure="", cancel_left_pct=40.0, savior_left_pct=0.0)
    assert sim15.cancel_left_seconds() == 360


def test_hedge_split(tmp):
    sim = new_sim(tmp, hedge_cents=50)
    assert sim.hedge_contracts(2.40) == 5 and sim.hedge_contracts(8.0) == 8

    # Up fills at 30¢; Down then only reaches 40¢: 5 @ 50¢ lock-in fills, 3 @ 30¢ stay open
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (120, 0.62, 0.40), (290, 0.62, 0.39)])
    hedge = state.hedge_order
    assert hedge.side == "Down" and hedge.contracts == 5 and hedge.fill_price == 0.50 and not hedge.taker
    assert hedge.fill_time_left == 180 and state.hedge_time_left == 240
    profit = next(o for o in state.orders if o.kind == "profit")
    assert profit.side == "Down" and profit.contracts == 3 and not profit.filled
    assert state.contracts("Up") == 8 and state.contracts("Down") == 5
    assert sim.compute_result(state, "Up")[1] == 3.1
    assert sim.compute_result(state, "Down")[1] == 0.1
    row = sim.settle(state, "Down", 1, 2, None)
    assert row["down_contracts"] == 5 and row["down_avg_cents"] == "50.0" and row["hedge_contracts"] == 5
    assert row["other_low_after_first_fill"] == 39 and row["other_low_after_first_fill_time_left"] == 10
    assert "hedge_down_5@50" in row["notes"]

    # Down keeps falling to 28¢: both second-side orders fill, +2.20 locked
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (120, 0.62, 0.40), (200, 0.73, 0.28)])
    assert state.contracts("Down") == 8 and abs(state.avg_price("Down") - (5 * 0.5 + 3 * 0.3) / 8) < 1e-9
    assert sim.compute_result(state, "Up")[1] == 2.2 and sim.compute_result(state, "Down")[1] == 2.2

    # Down never reaches 50¢: same as no hedge
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (200, 0.40, 0.61)])
    assert state.contracts("Down") == 0
    assert sim.compute_result(state, "Down")[1] == -2.4 and sim.compute_result(state, "Up")[1] == 5.6

    # both sides fill on the same tick: no hedge
    state = run_window(sim, [(0, 0.29, 0.29)])
    assert state.hedge_order is None and state.contracts("Up") == state.contracts("Down") == 8


def test_stop_loss(tmp):
    sim = new_sim(tmp, stop_loss_seconds=30)
    # only Up filled, Down leads at 30s left: sell 8 Up at its bid (1 - Down ask 0.85 = 15¢)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (269, 0.20, 0.81), (270, 0.16, 0.85),
                             (290, 0.05, 0.96)])
    assert state.stop_side == "Up" and state.stop_contracts == 8 and state.stop_price == 0.15
    assert state.stop_time_left == 30 and state.held("Up") == 0
    assert sim.compute_result(state, "Down")[1] == round(1.20 - 2.40, 4)
    fee, pnl = sim.compute_result(state, "Down", taker_fee_bps=200)
    # Sale taker fee 1.20×2% = 0.024; maker-entry rebate 2.40×2%×25% = 0.012 → net fee 0.012
    assert fee == 0.012 and pnl == round(1.20 - 2.40 - 0.012, 4)
    row = sim.settle(state, "Down", 1, 2, None)
    assert row["stop_side"] == "Up" and row["stop_contracts"] == 8 and row["stop_price_cents"] == 15

    # Up filled and Up leads at 30s left: not losing, nothing sold
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (270, 0.85, 0.16)])
    assert state.stop_side is None and state.stop_checked

    # both filled: locked profit, nothing sold
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (100, 0.75, 0.28), (270, 0.10, 0.91)])
    assert state.stop_side is None

    # hedged 8 Up / 5 Down, Up leading at 30s left: if Up wins +3.10, not losing
    sim.hedge_cents, sim.hedge = 50, 0.50
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (120, 0.62, 0.40), (270, 0.80, 0.35)])
    assert state.held("Down") == 5 and state.stop_side is None

    # only checked once: losing only after 30s left is not sold
    sim.hedge_cents, sim.hedge = 0, 0.0
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (270, 0.80, 0.21), (290, 0.05, 0.96)])
    assert state.stop_side is None


def test_stop_loss_logged_only(tmp):
    sim = new_sim(tmp, stop_loss_seconds=20, stop_loss_live=False)
    ticks = [(0, 0.50, 0.51), (60, 0.30, 0.71), (280, 0.16, 0.85), (290, 0.05, 0.96)]
    state = run_window(sim, ticks)
    assert state.stop_side is None and state.held("Up") == 8
    assert state.would_stop == ("Up", 8, 0.15, 20)
    row = sim.settle(state, "Down", 1, 2, None, taker_fee_bps=200)
    # Maker entry @30¢ earns 25% rebate of 2% taker fee → net fee −0.012, pnl −2.388
    assert row["pnl"] == "-2.3880" and row["would_stop_side"] == "Up" and row["would_stop_price_cents"] == 15
    assert row["would_stop_saved"] == "+1.1760", row["would_stop_saved"]
    assert "would_stop_sell_up_8@15_at_00:20_left" in row["notes"]
    state = run_window(sim, ticks)
    assert sim.would_stop_saved(state, "Up") == round(1.20 - 8, 4)


def test_stop_loss_minimum_price(tmp):
    # live stop with a 3¢ minimum: Up's bid is 2¢ with 20s left, so the contracts are kept and only logged
    sim = new_sim(tmp, stop_loss_seconds=20, stop_loss_min_cents=3)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (280, 0.02, 0.98)])
    assert state.stop_side is None and state.held("Up") == 8
    assert state.would_stop == ("Up", 8, 0.02, 20)
    row = sim.settle(state, "Down", 1, 2, None)
    assert row["stop_side"] == "" and row["would_stop_side"] == "Up"
    assert "stop_skipped_below_3c_up_8@2_at_00:20_left" in row["notes"]
    # at 15¢ it sells as before
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (280, 0.16, 0.85)])
    assert state.stop_side == "Up" and state.stop_contracts == 8 and state.would_stop is None


def test_stop_checkpoints(tmp):
    # Up fills at 30¢; losing at 60s and 50s left; Down then fills at 30¢ (dual) so later checks don't fire
    sim = new_sim(tmp)
    ticks = [(0, 0.50, 0.51), (60, 0.30, 0.71), (240, 0.20, 0.81), (250, 0.25, 0.76), (260, 0.72, 0.29),
             (270, 0.80, 0.21), (280, 0.85, 0.16)]
    state = run_window(sim, ticks)
    assert state.stop_checks[60][:3] == ("Up", 8, 0.19) and state.stop_checks[50][:3] == ("Up", 8, 0.24)
    assert 40 not in state.stop_checks and 30 not in state.stop_checks and 20 not in state.stop_checks
    row = sim.settle(state, "Down", 1, 2, None)
    # stopping at 60s: sell 8 Up @19¢ and cancel Down → 1.52 - 2.40 = -0.88; holding the dual: +3.20
    assert row["stop_60s_side"] == "Up" and row["stop_60s_price_cents"] == 19
    assert row["stop_60s_saved"] == "-4.0800", row["stop_60s_saved"]
    assert row["stop_50s_saved"] == "-3.6800" and row["stop_40s_side"] == ""
    # one-sided loser with the live 20s stop: checkpoints are measured against holding, not the live sale
    sim = new_sim(tmp, stop_loss_seconds=20)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.30, 0.71), (270, 0.10, 0.91), (280, 0.06, 0.95)])
    row = sim.settle(state, "Down", 1, 2, None)
    assert row["stop_30s_price_cents"] == 9 and row["stop_30s_saved"] == "+0.7200"
    assert row["stop_20s_price_cents"] == 5 and row["stop_20s_saved"] == "+0.4000"
    assert row["stop_side"] == "Up" and row["pnl"] == "-2.0000"


def test_reload_when_balance_too_low(tmp):
    sim = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 3.0, "log", reload_to=100.0,
                  savior_left_pct=0.0)
    state = sim.start_window(START, END, "s", "1", now=START)
    assert state.reload == 97.0 and sim.capital == 100.0 and sim.reloaded_total == 97.0
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["reload"] == "97.0000" and row["reloaded_total"] == "97.0000" and row["capital_before"] == "100.0000"
    assert "reloaded_+97.00" in row["notes"]
    # enough for both orders ($4.80): no reload; restart picks up the running total from the log
    sim.capital = 4.80
    state = sim.start_window(START + 300, END + 300, "s", "2", now=START + 300)
    assert state.reload == 0.0 and sim.capital == 4.80
    sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert last_reloaded_total(os.path.join(tmp, "trades.csv")) == 97.0
    # off by default
    sim = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "t2.csv"), -1.0, "log", savior_left_pct=0.0)
    assert sim.start_window(START, END, "s", "1", now=START).reload == 0.0 and sim.capital == -1.0


def test_cheap_side_bounces(tmp):
    sim = new_sim(tmp)
    # Up drops to 5¢ at 200s left, its bid (1 - Down ask) bounces to 11¢, 7¢, 12¢, 13¢, then dies
    ticks = [(0, 0.50, 0.51), (50, 0.07, 0.94), (100, 0.05, 0.96), (120, 0.12, 0.89), (130, 0.08, 0.93),
             (140, 0.13, 0.88), (150, 0.14, 0.87), (200, 0.02, 0.99)]
    state = run_window(sim, ticks)
    up = state.cheap_up[5]
    assert up.touch_time_left == 200 and up.max_bid == 0.13 and up.max_bid_time_left == 150 and up.bounces == 2
    # 20¢ level: touched at 250s left (7¢), best bid 13¢, never back to 41¢
    up20 = state.cheap_up[20]
    assert up20.touch_time_left == 250 and up20.max_bid == 0.13 and up20.bounces == 0
    assert state.cheap_down[20].touch_time_left is None
    row = sim.settle(state, "Down", 1, 2, None)
    assert row["up_touch_5c_time_left"] == 200 and row["up_max_bid_after_5c"] == 13
    assert row["up_bounces_11c_after_5c"] == 2 and row["down_touch_5c_time_left"] == ""
    assert row["up_touch_10c_time_left"] == 250 and row["up_bounces_21c_after_10c"] == 0
    assert row["up_max_bid_after_20c"] == 13 and row["down_bounces_41c_after_20c"] == ""
    # 40¢ level: Up first at 7¢ (250s left) too, since the 50¢ open never reached 40¢
    assert row["up_touch_40c_time_left"] == 250 and row["up_max_bid_after_30c"] == 13
    assert row["up_bounces_81c_after_40c"] == 0 and row["down_touch_30c_time_left"] == ""
    # logged for skipped windows too
    sim.start_window(START, END, "s", "1", now=START, skip_reason="no_ptb")
    for off, u, d in ticks:
        sim.on_tick(START + off, u, d)
    assert sim.finish_window().cheap_up[5].bounces == 2


def test_rise_then_fall(tmp):
    sim = new_sim(tmp)
    # Up's bid (1 - Down ask) rises to 66¢ at 200s left, dips to 52¢ at 150s, recovers to 80¢, ends 70¢
    ticks = [(0, 0.52, 0.50), (50, 0.60, 0.42), (100, 0.67, 0.34), (150, 0.50, 0.48), (200, 0.82, 0.20), (290, 0.72, 0.30)]
    state = run_window(sim, ticks)
    r60, r65, r75 = state.rise_up[60], state.rise_up[65], state.rise_up[75]
    assert r60.touch_time_left == 200 and r60.min_bid == 0.52 and r60.min_bid_time_left == 150
    assert r65.touch_time_left == 200 and r65.min_bid == 0.52
    assert r75.touch_time_left == 100 and r75.min_bid == 0.70 and r75.min_bid_time_left == 10
    assert state.rise_down[60].touch_time_left is None
    row = sim.settle(state, "Up", 1, 2, None)
    assert row["up_rise_60c_time_left"] == 200 and row["up_min_bid_after_60c"] == 52
    assert row["up_min_bid_after_75c"] == 70 and row["down_rise_60c_time_left"] == ""


def test_book_averages(tmp):
    sim = new_sim(tmp)
    state = sim.start_window(START, END, "s", "1", now=START)
    state.record_book({"up_ask_size": 100, "up_ask_depth": 300, "down_ask_size": 50, "down_ask_depth": 200}, 0.52, 0.50)
    state.record_book({"up_ask_size": 200, "up_ask_depth": 500, "down_ask_size": 150, "down_ask_depth": 400}, 0.51, 0.51)
    state.record_book(None, 0.0, 0.5)
    state.volume_early_usd, state.volume_early_time_left = 1234.5, 240
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["up_ask_size_avg"] == "150.00" and row["up_ask_depth_5c_avg"] == "400.00"
    assert row["down_ask_depth_5c_avg"] == "300.00" and row["book_samples"] == 2
    assert row["spread_cents_avg"] == "2.00", row["spread_cents_avg"]
    assert row["volume_usd_early"] == "1234.50" and row["volume_early_time_left"] == 240


def test_open_and_end_asks(tmp):
    sim = new_sim(tmp)
    state = sim.start_window(START, END, "s", "1", now=START)
    state.preopen_asks = (0.56, 0.45)
    for off, u, d in [(0, 0.0, 0.5), (1, 0.55, 0.47), (100, 0.40, 0.61), (291, 0.80, 0.21), (295, 0.90, 0.11)]:
        sim.on_tick(START + off, u, d)
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["preopen_up_ask"] == 56 and row["preopen_down_ask"] == 45
    assert row["open_up_ask"] == 55 and row["open_down_ask"] == 47 and row["open_time_left"] == 299
    assert row["up_ask_10s_left"] == 80 and row["down_ask_10s_left"] == 21
    # decided window: Down's book is empty with 10s left, Up's price is still logged
    sim.start_window(START + 300, END + 300, "s", "2", now=START + 300)
    for off, u, d in [(0, 0.5, 0.51), (292, 0.97, 0.0)]:
        sim.on_tick(START + 300 + off, u, d)
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["up_ask_10s_left"] == 97 and row["down_ask_10s_left"] == ""


def test_snapshots_into_window(tmp):
    sim = new_sim(tmp)
    sim.start_window(START, END, "s", "1", now=START)
    ptb = 100000.0
    for off, u, d, btc in [(0, 0.50, 0.51, 100000.0), (11, 0.51, 0.50, 100005.0), (29, 0.52, 0.49, 100010.0),
                           (31, 0.58, 0.43, 100020.0), (35, 0.10, 0.91, 99000.0), (62, 0.66, 0.35, 100050.0),
                           (200, 0.70, 0.31, 0.0)]:
        sim.on_tick(START + off, u, d, btc, ptb)
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["up_ask_10s_in"] == 51 and row["btc_move_pct_10s_in"] == "+0.0050"
    assert row["up_ask_30s_in"] == 58 and row["down_ask_30s_in"] == 43 and row["btc_move_pct_30s_in"] == "+0.0200"
    assert row["up_ask_60s_in"] == 66 and row["btc_move_pct_60s_in"] == "+0.0500"
    # no tick within 5s after 20s, 40s, 50s, 90s...: left blank rather than filled with a late price
    assert row["up_ask_20s_in"] == "" and row["up_ask_40s_in"] == "" and row["up_ask_50s_in"] == ""
    assert row["up_ask_90s_in"] == "" and row["btc_move_pct_120s_in"] == ""
    # BTC went 1% below the price to beat at 35s in (265s left), then 0.05% above at 62s in (238s left)
    assert row["btc_down_0.05pct_time_left"] == 265 and row["btc_up_0.05pct_time_left"] == 238
    # signed delta + asks only when the rounded % changes
    assert row["btc_delta_changes"] == (
        "0s:+0.0000@50/51;11s:+0.0050@51/50;29s:+0.0100@52/49;"
        "31s:+0.0200@58/43;35s:-1.0000@10/91;62s:+0.0500@66/35"
    ), row["btc_delta_changes"]
    sim.start_window(START + 300, END + 300, "s", "2", now=START + 300)
    sim.on_tick(START + 310, 0.5, 0.51, 100040.0, ptb)
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["btc_up_0.05pct_time_left"] == "" and row["btc_down_0.05pct_time_left"] == ""
    assert row["btc_delta_changes"] == "10s:+0.0400@50/51", row["btc_delta_changes"]


def test_btc_delta_changes_on_change_only(tmp):
    """Same rounded delta is not re-logged; sign shows direction; asks snapshotted on change."""
    sim = new_sim(tmp)
    sim.start_window(START, END, "s", "1", now=START)
    ptb = 100000.0
    ticks = [
        (0, 0.50, 0.51, 100000.0),
        (5, 0.50, 0.51, 100000.0),
        (10, 0.48, 0.53, 100010.0),
        (15, 0.47, 0.54, 100010.0),  # asks move but delta same → no new event
        (40, 0.55, 0.46, 99990.0),
    ]
    for off, u, d, btc in ticks:
        sim.on_tick(START + off, u, d, btc, ptb)
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["btc_delta_changes"] == "0s:+0.0000@50/51;10s:+0.0100@48/53;40s:-0.0100@55/46", row[
        "btc_delta_changes"
    ]


def test_tie(tmp):
    sim = new_sim(tmp)
    state = run_window(sim, [(0, 0.29, 0.29)])
    assert state.fill_type == "both"
    assert sim.compute_result(state, "Tie")[1] == round(8 - 0.58 * 8, 4)


def test_log_formats_and_capital_restore(tmp):
    sim = new_sim(tmp)
    sim.settle(run_window(sim, [(0, 0.50, 0.51), (60, 0.28, 0.73)]), "Up", 1, 2, 0.5)
    sim.settle(run_window(sim, [(0, 0.50, 0.51)]), "Down", 2, 1, None)
    path = os.path.join(tmp, "trades.csv")
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == TRADES_HEADER
    assert all(len(r) == len(TRADES_HEADER) for r in rows)
    assert len(rows) == 3
    assert last_capital_after(path, 50.0) == (105.6, "log")

    updown = os.path.join(tmp, "btc-5-updown.csv")
    log_to_csv(updown, START, 82900.123, 82850.0, format_lowest_cents(0.29), format_lowest_cents(float("inf")), "Down")
    with open(updown, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == MARKET_CSV_HEADER
    assert rows[1] == [str(START), "$82900.12", "$82850.00", "29¢", "N/A", "Down"], rows[1]
    log_to_csv(updown, START, 82900.123, 82850.0, "30¢", "N/A", "Down")  # a second bot, same window
    with open(updown, newline="", encoding="utf-8") as f:
        assert len(list(csv.reader(f))) == 2


def test_old_log_upgraded_in_place(tmp):
    path = os.path.join(tmp, "trades.csv")
    old_header = [c for c in TRADES_HEADER if c not in ("up_contracts", "hedge_cents")] + ["retired"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=old_header)
        writer.writeheader()
        writer.writerow({c: "" for c in old_header} | {"window_start": "1", "capital_after": "111.0", "retired": "x"})
    sim = new_sim(tmp)
    sim.settle(run_window(sim, [(0, 0.50, 0.51)]), "Up", 1, 2, None)
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert not [p for p in os.listdir(tmp) if p.endswith(".bak")]
    assert len(rows) == 2 and list(rows[0])[:len(TRADES_HEADER)] == TRADES_HEADER
    assert rows[0]["window_start"] == "1" and rows[0]["up_contracts"] == "none" and rows[0]["retired"] == "x"
    assert rows[1]["window_start"] == str(START) and rows[1]["up_contracts"] == "0" and rows[1]["retired"] == "none"
    assert last_capital_after(path, 0) == (100.0, "log")


def test_book_and_slugs():
    assert best_asks({"asks": [[0.31, 10]], "bids": [[0.27, 5]]}) == (0.31, 0.73)
    assert best_asks({"asks": [], "bids": []}) == (0.0, 0.0)
    depth = book_depth({"asks": [[0.30, 340], [0.31, 30], [0.36, 50]], "bids": [[0.29, 95], [0.24, 85], [0.20, 9]]})
    assert depth == {"up_ask_size": 340, "up_ask_depth": 370, "down_ask_size": 95, "down_ask_depth": 180}, depth
    assert book_depth({"asks": [], "bids": []})["up_ask_depth"] == 0.0
    assert get_current_active_slug("btc", 5, at=START + 10) == "btc-updown-5m-1791813600"
    assert get_current_active_slug("eth", 15, at=START + 899) == "eth-updown-15m-1791813600"
    assert get_current_active_slug("btc", 60, at=START + 5) == "bitcoin-up-or-down-october-12-2026-10am-et"
    assert window_bounds(60, at=START + 1800) == (START, START + 3600)


def combo_sim(tmp, strategy, **kwargs):
    kwargs.setdefault("savior_left_pct", 0.0)
    # Fixtures use exact-3 streaks; production default is 2.
    kwargs.setdefault("against_min_streak", 3)
    return ComboSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default", strategy=strategy,
                    **kwargs)


def regime_sim(tmp, **kwargs):
    return combo_sim(tmp, "regime", fav_max_move_pct=0, **kwargs)


def test_regime_decision(tmp):
    sim = regime_sim(tmp)
    assert sim.regime_decision(START) == ("skip", "streak_unknown")
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Down", True]}
    assert sim.regime_decision(START) == ("fav", "streak_2_up")
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", False],
                   START - 1200: ["Down", True]}
    assert sim.regime_decision(START) == ("skip", "no_dual_in_last_3")
    sim.history = {START - 300: ["Down", False], START - 600: ["Up", True]}
    assert sim.regime_decision(START) == ("dual", "dual_in_last_3")
    sim.history = {START - 300: ["Down", False], START - 600: ["Up", False]}
    assert sim.regime_decision(START) == ("skip", "recent_duals_unknown")
    # the last window's winner comes from its official prices before it settles
    sim.history = {START - 300: [None, False], START - 600: ["Up", True], START - 900: ["Down", False]}
    sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, "Up") == ("fav", "streak_2_up")
    assert sim.current.streak_before == "2 Up" and sim.current.recent_duals == "1/3"

    sim.strategy = "fav"
    sim.history = {START - 300: ["Down", True], START - 600: ["Up", True]}
    assert sim.regime_decision(START) == ("skip", "streak_1_down")
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Down", True]}
    assert sim.regime_decision(START) == ("fav", "streak_2_up")


def test_regime_favourite_window(tmp):
    sim = regime_sim(tmp, stop_loss_seconds=20)
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    state.action, state.action_reason = "fav", "streak_2_up"
    sim.resolve_decision(state, None, mode="fav")
    for offset, up, down in ((1, 0.47, 0.54), (60, 0.30, 0.71), (290, 0.96, 0.05)):
        sim.on_tick(START + offset, up, down)
    state = sim.finish_window()
    assert state.fill_type == "only_down" and state.contracts("Down") == 8 and state.down_taker
    assert state.stop_side is None and not state.would_stop
    row = sim.settle(state, "Down", 1, 2, None, taker_fee_bps=200)
    assert row["pnl"] == "3.5936" and row["action"] == "fav" and row["down_avg_cents"] == "54.0"
    assert sim.history[START] == ["Down", True]

    state = sim.start_window(START + 300, END + 300, "s", "1", now=START + 300, decision_pending=True)
    sim.resolve_decision(state, None, mode="fav")
    sim.on_tick(START + 301, 0.40, 0.58)
    assert not state.trading and "fav_down_58c_over_55c" in state.notes and not state.orders


def test_against_waits_for_ask_under_max(tmp):
    """Over max → wait; lift when ask ≤max before cancel_left; give up at cancel_left."""
    # 5m, cancel_left 67% → 201s left. Wait while remaining > 201.
    sim = against_sim(tmp, against_max_cents=55, cancel_left_pct=67.0, against_filter="bare",
                      against_min_streak=2)
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Down", True]}
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, 0.01)[0] == "against"
    sim.resolve_decision(state, None, mode="against")
    assert state.bet_side == "Down"
    # ask 56¢ → wait
    sim.on_tick(START + 1, 0.45, 0.56)
    assert state.trading and state.placed_time_left is None and not state.orders
    assert any(n.startswith("waiting_against_down_56c_over_55c") for n in state.notes)
    # dips to 50¢ while still above cancel_left → lift
    sim.on_tick(START + 30, 0.50, 0.50)
    assert state.placed_time_left is not None and state.fill_type == "only_down"
    assert state.avg_price("Down") == 0.50


def test_against_gives_up_over_max_at_cancel_left(tmp):
    sim = against_sim(tmp, against_max_cents=55, cancel_left_pct=67.0, against_filter="bare",
                      against_min_streak=2)
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Down", True]}
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, 0.01)[0] == "against"
    sim.resolve_decision(state, None, mode="against")
    sim.on_tick(START + 1, 0.45, 0.56)  # wait
    # remaining = 201 → cancel_left boundary → give up
    sim.on_tick(START + (300 - 201), 0.45, 0.56)
    assert not state.trading and not state.orders
    assert "against_down_56c_over_55c" in state.notes and "not_traded" in state.notes


def test_against_strategy(tmp):
    sim = combo_sim(tmp, "against")
    three_up = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                START - 1200: ["Down", True]}
    sim.history = dict(three_up)
    assert sim.regime_decision(START, None, 0.01) == ("skip", "streak_3_up_move_+0.010pct")
    assert sim.regime_decision(START, None, None) == ("skip", "prev_move_unknown")
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Down", True]}
    assert sim.regime_decision(START, None, 0.08) == ("skip", "streak_2_up")

    sim.history = dict(three_up)
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, -0.05) == ("against", "streak_3_up_move_-0.050pct")
    assert state.bet_side == "Down"
    sim.resolve_decision(state, None, mode="against")
    for offset, up, down in ((1, 0.53, 0.48), (290, 0.97, 0.04)):
        sim.on_tick(START + offset, up, down)
    state = sim.finish_window()
    assert state.fill_type == "only_down" and state.avg_price("Down") == 0.48 and state.stop_side is None
    row = sim.settle(state, "Down", 1, 2, None, taker_fee_bps=200)
    assert row["pnl"] == "4.0832"


def against_sim(tmp, **kwargs):
    kwargs.setdefault("min_move_vs_avg", 0)
    kwargs.setdefault("savior_left_pct", 0.0)
    # Fixtures use exact-3 streaks; production default is 2.
    kwargs.setdefault("against_min_streak", 3)
    return AgainstSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default", **kwargs)


def up_structure_moves(n=14):
    """Moves that make an up structure with RSI agreeing (upish). Avg abs move ~0.05%."""
    pattern = [-0.05, 0.05, -0.05, 0.05, 0.05, 0.05, -0.05, 0.05, 0.05, 0.05, 0.05, 0.05]
    while len(pattern) < n:
        pattern = [0.05] + pattern
    return {START - i * 300: m for i, m in zip(range(n, 0, -1), pattern[-n:])}


def test_against_move_vs_average(tmp):
    sim = against_sim(tmp, min_move_vs_avg=1.0, avg_windows=12, rsi_windows=4)
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                   START - 1200: ["Down", True]}
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, 0.05) == (
        "skip", "filter_struct_rsi_streak_3_up_move_+0.050pct_avg_move_unknown")
    sim.moves = up_structure_moves(12)
    # Up streak with up structure is the trending side → skip; need a Down streak to bet
    assert sim.regime_decision(START, None, 0.05) == (
        "skip", "filter_struct_rsi_streak_3_up_move_+0.050pct_1.00x_avg_structure_up_rsi_100_with_structure")
    assert round(state.avg_move_pct, 6) == 0.05 and round(state.move_vs_avg, 6) == 1.0 and state.structure == "up"
    sim.history = {START - 300: ["Down", False], START - 600: ["Down", False], START - 900: ["Down", True],
                   START - 1200: ["Up", True]}
    assert sim.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_75")
    assert state.bet_side == "Up" and state.rsi is not None
    sim.moves[START - 300] = -0.02  # last move now under the average
    assert sim.regime_decision(START, None, None)[0] == "skip"
    assert sim.regime_decision(START, None, -0.02) == (
        "skip", "filter_struct_rsi_streak_3_down_move_-0.020pct_0.42x_avg")
    assert round(state.move_vs_avg, 2) == 0.42
    row = sim.settle(sim.finish_window(), "Up", 1, 2, None)
    assert row["move_vs_avg"] == "0.42" and row["structure"] == "up" and row["rsi_14"]


def test_against_exactly_three_and_take_profit(tmp):
    sim = against_sim(tmp, avg_windows=12)
    three_up = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                START - 1200: ["Down", True]}
    sim.history = dict(three_up)
    sim.moves = up_structure_moves()
    three_down = {START - 300: ["Down", False], START - 600: ["Down", False], START - 900: ["Down", True],
                  START - 1200: ["Up", True]}
    sim.history = dict(three_down)
    assert sim.regime_decision(START, None, None) == ("skip", "prev_move_unknown")
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    # Down streak against up structure + RSI agree → buy Up (move vs avg is logged, not required)
    assert sim.regime_decision(START, None, -0.01) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.010pct_0.21x_avg_structure_up_rsi_76")
    assert sim.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_71")
    assert state.bet_side == "Up" and state.take_profit == 0
    # the streak kept going: skipped until it breaks
    sim.history[START] = ["Down", False]
    assert sim.regime_decision(START + 300, None, -0.08) == ("skip", "streak_4_down_not_broken")
    sim.history[START + 300] = ["Up", False]
    assert sim.regime_decision(START + 600, None, 0.08) == ("skip", "streak_1_up")

    sim.take_profit_all = True
    sim.history = dict(three_down)
    sim.moves = up_structure_moves()
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_71_tp_85c")
    assert state.take_profit == 0.85 and state.bet_side == "Up"
    sim.resolve_decision(state, None, mode="against")
    for offset, up, down in ((1, 0.48, 0.53), (100, 0.86, 0.16), (150, 0.87, 0.14), (290, 0.04, 0.97)):
        sim.on_tick(START + offset, up, down)
    state = sim.finish_window()
    assert state.tp_side == "Up" and state.tp_contracts == 8 and state.tp_time_left == 150
    assert state.held("Up") == 0 and "take-profit" in sim.orders_text(state)
    row = sim.settle(state, "Down", 1, 2, None, taker_fee_bps=200)
    assert row["pnl"] == "2.8832" and row["take_profit_cents"] == 85 and row["tp_contracts"] == 8

    sim.take_profit_cents = 0
    sim.history = dict(three_down)
    sim.moves = up_structure_moves()
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_71")
    assert state.take_profit == 0


def test_against_structure(tmp):
    sim = against_sim(tmp, avg_windows=12)
    three_up = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                START - 1200: ["Down", True]}
    sim.history = dict(three_up)
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, 0.05) == (
        "skip", "filter_struct_rsi_streak_3_up_move_+0.050pct_structure_unknown")
    # Up streak with up structure → trending side → skip
    sim.moves = up_structure_moves()
    assert sim.regime_decision(START, None, 0.05) == (
        "skip", "filter_struct_rsi_streak_3_up_move_+0.050pct_1.00x_avg_structure_up_rsi_79_with_structure")
    assert state.structure == "up"
    # Down streak against an up structure + RSI agree → against (buy Up)
    sim.history = {START - 300: ["Down", False], START - 600: ["Down", False], START - 900: ["Down", True],
                   START - 1200: ["Up", True]}
    sim.moves = up_structure_moves()
    assert sim.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_71")
    assert state.bet_side == "Up"
    # choppy moves → mixed → skip
    sim.history = dict(three_up)
    sim.moves = {START - i * 300: (0.05 if i % 2 else -0.05) for i in range(1, 13)}
    assert sim.regime_decision(START, None, 0.05) == (
        "skip", "filter_struct_rsi_streak_3_up_move_+0.050pct_1.00x_avg_structure_mixed")
    assert state.structure == "mixed"


def test_against_rsi_agree(tmp):
    """Against requires RSI to agree with structure (up>55 / down<45); mid and disagree skip."""
    three_down = {START - 300: ["Down", False], START - 600: ["Down", False], START - 900: ["Down", True],
                  START - 1200: ["Up", True]}

    # RSI unknown: enough moves for structure, not for default rsi_windows=14
    sim = against_sim(tmp, avg_windows=12)
    sim.history = dict(three_down)
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    sim.moves = up_structure_moves(12)
    assert sim.regime_decision(START, None, -0.05) == (
        "skip", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_unknown")
    assert state.rsi is None and state.structure == "up"

    # mid / disagree / agree with a short RSI window so fixtures control the lean
    sim = against_sim(tmp, avg_windows=12, rsi_windows=4)
    sim.history = dict(three_down)
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)

    # last window is overwritten to prev_move (-0.05); balance the other three for RSI ~50
    sim.moves = up_structure_moves(12)
    sim.moves[START - 600] = 0.05
    sim.moves[START - 900] = 0.05
    sim.moves[START - 1200] = -0.05
    assert sim.regime_decision(START, None, -0.05) == (
        "skip", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_50_rsi_mid")
    assert round(state.rsi) == 50

    sim.moves = up_structure_moves(12)
    for i in range(1, 5):
        sim.moves[START - i * 300] = -0.05
    assert sim.regime_decision(START, None, -0.05) == (
        "skip", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_0_rsi_disagree")
    assert state.rsi == 0.0

    sim.moves = up_structure_moves(12)
    assert sim.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_75")
    assert state.bet_side == "Up"


def test_against_trades_path_per_filter():
    assert against_trades_path("btc", 5, "struct_rsi") == "btc-5-predict-against-trades.csv"
    assert against_trades_path("btc", 5, "bare") == "btc-5-predict-against-bare-trades.csv"
    assert against_trades_path("eth", 15, "struct") == "eth-15-predict-against-struct-trades.csv"
    assert against_trades_path("btc", 60, "rsi") == "btc-60-predict-against-rsi-trades.csv"


def test_against_filter_bare_rsi_and_struct(tmp):
    """bare / rsi / struct-only filters."""
    three_up = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                START - 1200: ["Down", True]}
    three_down = {START - 300: ["Down", False], START - 600: ["Down", False], START - 900: ["Down", True],
                  START - 1200: ["Up", True]}

    bare = against_sim(tmp, avg_windows=12, against_filter="bare")
    bare.history = dict(three_up)
    state = bare.start_window(START, END, "s", "1", now=START, decision_pending=True)
    # with-structure would skip on struct_rsi; bare still takes
    bare.moves = up_structure_moves()
    assert bare.regime_decision(START, None, 0.05) == (
        "against", "filter_bare_streak_3_up_move_+0.050pct_1.00x_avg_structure_up_rsi_79")
    assert state.bet_side == "Down"
    bare.history[START] = ["Up", False]
    assert bare.regime_decision(START + 300, None, 0.05) == ("skip", "streak_4_up_not_broken")

    rsi = against_sim(tmp, avg_windows=12, rsi_windows=4, against_filter="rsi")
    rsi.history = dict(three_down)
    state = rsi.start_window(START, END, "s", "1", now=START, decision_pending=True)
    rsi.moves = up_structure_moves(12)
    # fade Down → bet Up, RSI high → with trend → take (no structure required)
    assert rsi.regime_decision(START, None, -0.05) == (
        "against", "filter_rsi_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_75")
    assert state.bet_side == "Up"
    rsi.history = dict(three_up)
    # fade Up → bet Down while RSI high → against RSI trend → skip
    assert rsi.regime_decision(START, None, 0.05) == (
        "skip", "filter_rsi_streak_3_up_move_+0.050pct_1.00x_avg_structure_up_rsi_100_rsi_against_trend")

    # struct only: against clear structure, no RSI gate (mid/disagree still take)
    st = against_sim(tmp, avg_windows=12, rsi_windows=4, against_filter="struct")
    st.history = dict(three_down)
    state = st.start_window(START, END, "s", "1", now=START, decision_pending=True)
    st.moves = up_structure_moves(12)
    for i in range(1, 5):
        st.moves[START - i * 300] = -0.05  # RSI disagree with up structure
    assert st.regime_decision(START, None, -0.05) == (
        "against", "filter_struct_streak_3_down_move_-0.050pct_1.00x_avg_structure_up_rsi_0")
    assert state.bet_side == "Up"
    st.history = dict(three_up)
    st.moves = up_structure_moves(12)
    assert st.regime_decision(START, None, 0.05) == (
        "skip", "filter_struct_streak_3_up_move_+0.050pct_1.00x_avg_structure_up_rsi_100_with_structure")


def test_stick_regime_classify_and_latch(tmp):
    """HARD_STICK unlocks MAIN; RETURN_CHOP re-locks; thin bars do not invent a lock."""
    from stick_regime import StickRegime, classify_stick, day_bars_metrics

    open_px = 100_000.0
    day0 = (START // 86400) * 86400  # UTC midnight of the START day

    def hard_bars(base_ts):
        out, px = [], open_px
        for i in range(24):
            ptb = px
            px = open_px * (1 - 0.04 * (i + 1) / 24)
            out.append({"ts": base_ts + i * 300, "ptb": ptb, "fp": px})
        return out

    def chop_bars(base_ts):
        # Dump ~2.4% then climb back near open (high giveback / return chop).
        out, path_px = [], open_px
        for i in range(12):
            ptb = path_px
            path_px = open_px * (1 - 0.002 * (i + 1))
            out.append({"ts": base_ts + i * 300, "ptb": ptb, "fp": path_px})
        for i in range(12):
            ptb = path_px
            path_px = open_px * (1 - 0.024 + 0.002 * (i + 1))
            out.append({"ts": base_ts + (12 + i) * 300, "ptb": ptb, "fp": path_px})
        return out

    hard = hard_bars(day0)
    m = day_bars_metrics(hard)
    assert m is not None and classify_stick(m) == "HARD_STICK"

    chop = chop_bars(day0 + 86_400)
    mc = day_bars_metrics(chop)
    assert mc is not None and classify_stick(mc) == "RETURN_CHOP"

    reg = StickRegime()
    assert reg.allow_against_main()  # no bars yet
    for b in hard:
        reg.record(b["ts"], b["ptb"], b["fp"])
    m2 = reg.refresh(now_ts=hard[-1]["ts"])
    assert m2.tag == "HARD_STICK" and reg.unlocked and reg.allow_against_main()

    for b in chop:
        reg.record(b["ts"], b["ptb"], b["fp"])
    m3 = reg.refresh(now_ts=chop[-1]["ts"])  # new UTC day → latch resets, then RETURN_CHOP
    assert m3.tag == "RETURN_CHOP"
    assert not reg.unlocked and not reg.allow_against_main()

    # MAIN on RETURN_CHOP: day |net| schedule still applies (no stick lock skip).
    # Chop ends near open → |net| small → need exact-4.
    win = chop[-1]["ts"] + 300
    sim = against_sim(tmp, avg_windows=12, rsi_windows=4, against_filter="struct_rsi",
                      against_min_streak=2)
    sim.stick_regime = reg
    assert m3.net <= 4.0 + 1e-9, m3.net
    three_down = {win - 300: ["Down", False], win - 600: ["Down", False], win - 900: ["Down", True],
                  win - 1200: ["Up", True]}
    four_down = {win - 300: ["Down", False], win - 600: ["Down", False],
                 win - 900: ["Down", False], win - 1200: ["Down", True],
                 win - 1500: ["Up", True]}
    sim.history = dict(three_down)
    state = sim.start_window(win, win + 300, "s", "1", now=win, decision_pending=True)
    sim.moves = {win - i * 300: (0.05 if i <= 6 else 0.04) for i in range(1, 13)}
    action, reason = sim.regime_decision(win, None, -0.05)
    assert action == "skip" and reason.startswith("streak_3_"), (action, reason)
    assert state.stick_tag == "RETURN_CHOP" and state.against_need_streak == 4
    sim.history = dict(four_down)
    state = sim.start_window(win, win + 300, "s", "1", now=win, decision_pending=True)
    sim.moves = {win - i * 300: (0.05 if i <= 6 else 0.04) for i in range(1, 13)}
    action, reason = sim.regime_decision(win, None, -0.05)
    assert action == "against" and "need_4" in reason, (action, reason, m3.net)
    assert state.against_need_streak == 4

    # Day |net| ≤4% → need exact-4 (streak 3 is not enough; streak 4 takes).
    win2 = START
    mild = []
    px = open_px
    for i in range(20):
        ptb = px
        px = open_px * (1 + 0.00025 * (i + 1))  # ~0.5% drift → |net|≤4 → N=4
        mild.append({"ts": day0 + i * 300, "ptb": ptb, "fp": px})
    mild_reg = StickRegime()
    for b in mild:
        mild_reg.record(b["ts"], b["ptb"], b["fp"])
    mm = mild_reg.refresh(now_ts=mild[-1]["ts"])
    assert mm.tag in ("OTHER", "SOFT_STICK"), mm.tag
    assert mm.net <= 4.0 + 1e-9

    sim2 = against_sim(tmp, avg_windows=12, rsi_windows=4, against_filter="struct_rsi",
                       against_min_streak=2)
    sim2.stick_regime = mild_reg
    four_down = {win2 - 300: ["Down", False], win2 - 600: ["Down", False],
                 win2 - 900: ["Down", False], win2 - 1200: ["Down", True],
                 win2 - 1500: ["Up", True]}
    three_only = {win2 - 300: ["Down", False], win2 - 600: ["Down", False],
                  win2 - 900: ["Down", True], win2 - 1200: ["Up", True]}
    sim2.history = dict(three_only)
    state2 = sim2.start_window(win2, win2 + 300, "s", "1", now=win2, decision_pending=True)
    sim2.moves = {win2 - i * 300: (0.05 if i <= 6 else 0.04) for i in range(1, 13)}
    action2, reason2 = sim2.regime_decision(win2, None, -0.05)
    assert action2 == "skip" and reason2.startswith("streak_3_"), (action2, reason2)
    assert state2.against_need_streak == 4

    sim2.history = dict(four_down)
    state3 = sim2.start_window(win2, win2 + 300, "s", "1", now=win2, decision_pending=True)
    sim2.moves = {win2 - i * 300: (0.05 if i <= 6 else 0.04) for i in range(1, 13)}
    action3, reason3 = sim2.regime_decision(win2, None, -0.05)
    assert action3 == "against" and "need_4" in reason3, (action3, reason3)
    assert state3.against_need_streak == 4 and state3.bet_side == "Up"

    # Day |net| in (4, 15] → exact-3; >15% → exact-2.
    from strategies.against import need_streak_from_day_net
    assert need_streak_from_day_net(0.0) == 4
    assert need_streak_from_day_net(4.0) == 4
    assert need_streak_from_day_net(4.01) == 3
    assert need_streak_from_day_net(15.0) == 3
    assert need_streak_from_day_net(15.01) == 2
    assert need_streak_from_day_net(None) == 4

    def _seed_day(reg, base_ts, end_pct, n_bars=24):
        px = open_px
        bars = []
        for i in range(n_bars):
            ptb = px
            px = open_px * (1 + end_pct * (i + 1) / n_bars)
            bars.append({"ts": base_ts + i * 300, "ptb": ptb, "fp": px})
            reg.record(bars[-1]["ts"], bars[-1]["ptb"], bars[-1]["fp"])
        return reg.refresh(now_ts=bars[-1]["ts"]), bars[-1]["ts"] + 300

    mid_reg = StickRegime()
    mmid, win3 = _seed_day(mid_reg, day0 + 200_000, -0.06)  # ~6% → N=3
    assert 4.0 < mmid.net <= 15.0, mmid.net
    # If classifier tags chop, force a smoother dump — chop would skip.
    if mmid.tag == "RETURN_CHOP":
        mid_reg = StickRegime()
        mmid, win3 = _seed_day(mid_reg, day0 + 200_000, -0.07, n_bars=36)
        assert mmid.tag != "RETURN_CHOP", mmid.tag
        assert 4.0 < mmid.net <= 15.0, mmid.net
    sim3 = against_sim(tmp, avg_windows=12, rsi_windows=4, against_filter="struct_rsi",
                       against_min_streak=2)
    sim3.stick_regime = mid_reg
    sim3.history = {win3 - 300: ["Down", False], win3 - 600: ["Down", False],
                    win3 - 900: ["Down", True], win3 - 1200: ["Up", True]}
    state_m = sim3.start_window(win3, win3 + 300, "s", "1", now=win3, decision_pending=True)
    sim3.moves = {win3 - i * 300: (0.05 if i <= 6 else 0.04) for i in range(1, 13)}
    action_m, reason_m = sim3.regime_decision(win3, None, -0.05)
    assert action_m == "against" and "need_3" in reason_m, (action_m, reason_m, mmid.net, mmid.tag)
    assert state_m.against_need_streak == 3

    hard_reg = StickRegime()
    mh, win4 = _seed_day(hard_reg, day0 + 400_000, -0.16)  # ~16% → N=2
    assert mh.net > 15.0, mh.net
    if mh.tag == "RETURN_CHOP":
        hard_reg = StickRegime()
        mh, win4 = _seed_day(hard_reg, day0 + 400_000, -0.17, n_bars=36)
        assert mh.tag != "RETURN_CHOP", mh.tag
        assert mh.net > 15.0, mh.net
    sim4 = against_sim(tmp, avg_windows=12, rsi_windows=4, against_filter="struct_rsi",
                       against_min_streak=2)
    sim4.stick_regime = hard_reg
    sim4.history = {win4 - 300: ["Down", False], win4 - 600: ["Down", True],
                    win4 - 900: ["Up", True]}
    state_h = sim4.start_window(win4, win4 + 300, "s", "1", now=win4, decision_pending=True)
    sim4.moves = {win4 - i * 300: (0.05 if i <= 6 else 0.04) for i in range(1, 13)}
    action_h, reason_h = sim4.regime_decision(win4, None, -0.05)
    assert action_h == "against" and "need_2" in reason_h, (action_h, reason_h, mh.net, mh.tag)
    assert state_h.against_need_streak == 2


def test_dual_occurrence_rate():
    """Tip-weighted strength over last 12 settled; duals near tip score higher."""
    from dual_occurrence import (
        DualOccurrence, lookback_for_duration, lookback_for_hours,
        skip_reason_for_run, _cents, _tip_weighted_strength,
    )

    assert lookback_for_duration(5) == 12
    assert lookback_for_duration(15) == 12
    assert lookback_for_duration(60) == 12
    assert lookback_for_hours(1.0, 5) == 12
    assert DualOccurrence(30, duration_minutes=5).lookback == 12

    # Tip pair ≈ strength 2; bottom pair ≈ 0
    assert _tip_weighted_strength([0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 1]) == 2
    assert _tip_weighted_strength([1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]) == 0

    base = START
    # Duals only at bottom → weak
    d = DualOccurrence(limit_cents=30, lookback=12, need=2)
    for i in range(6):
        d.record(base + i * 300, 0.25, 0.28)  # dual (old)
    for i in range(6, 12):
        d.record(base + i * 300, 0.25, 0.80)  # not dual
    s = d.refresh()
    assert s.count == 6 and s.run == 0 and s.max_run == 6
    assert s.strength <= 1
    assert skip_reason_for_run(s, 2)

    # Tip streak 3 → stronger
    d2 = DualOccurrence(limit_cents=30, lookback=12, need=2)
    for i in range(9):
        d2.record(base + i * 300, 0.80, 0.80)
    for i in range(9, 12):
        d2.record(base + i * 300, 0.20, 0.20)
    s2 = d2.refresh()
    assert s2.run == 3 and s2.strength >= 2
    assert skip_reason_for_run(s2, 2) is None

    # Current window excluded when now_ts = next window start
    d3 = DualOccurrence(limit_cents=30, lookback=12, need=2)
    for i in range(12):
        d3.record(base + i * 300, 0.20, 0.20)  # all dual
    # Asking strength for window base+12*300 → uses prior 12 (all dual, strong)
    s3 = d3.refresh(now_ts=base + 12 * 300)
    assert s3.known == 12 and s3.strength >= 4
    # live_dual must not change strength
    s3b = d3.refresh(now_ts=base + 12 * 300, live_dual=False)
    assert s3b.strength == s3.strength

    # Tip pair after noise → passes need 2
    pattern2 = [0, 0, 1, 0, 1, 1, 0, 0, 0, 0, 1, 1]
    d_tip = DualOccurrence(limit_cents=30, lookback=12, need=2)
    for i, is_dual in enumerate(pattern2):
        d_tip.record(base + i * 300, 0.20 if is_dual else 0.80, 0.20 if is_dual else 0.80)
    st = d_tip.refresh()
    assert st.run == 2 and st.strength >= 2
    assert skip_reason_for_run(st, 2) is None

    up = os.path.join(tempfile.mkdtemp(), "up.csv")
    with open(up, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Time stamp", "price_to_beat", "final_price", "lowest_up", "lowest_down", "outcome"])
        w.writerow([base, "100", "100", "20¢", "80¢", "Down"])
        for i in range(1, 6):
            w.writerow([base + i * 300, "100", "100", "20¢", "25¢", "Up"])
    d4 = DualOccurrence(limit_cents=30, lookback=12, need=2)
    assert d4.load_updown(up) == 6
    s4 = d4.refresh()
    assert s4.count == 5 and s4.run == 5 and s4.strength >= 2

    assert _cents("1¢") == 1.0 and _cents(0.30) == 30.0 and _cents("30") == 30.0


def test_dual_rate_gate_skips_low(tmp):
    """Skip when tip-weighted strength < need; place when tip duals strong enough."""
    sim = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default",
                  dual_run_need=2, dual_run_windows=12, cancel_left_pct=0.0, savior_left_pct=0.0)
    assert sim.dual_rate_skip_reason(now_ts=START)  # warming
    # Duals only at bottom of lookback → tip-weighted strength weak → skip
    for i in range(12):
        dual = i < 6
        sim.dual_occurrence.record(
            START - (12 - i) * 300,
            0.20 if dual else 0.80,
            0.20 if dual else 0.80,
        )
    reason = sim.dual_rate_skip_reason(now_ts=START)
    assert reason and "dual_strength" in reason
    # Tip pair (newest two) → strength≥2 → trade / place
    sim.dual_occurrence.record(START - 600, 0.20, 0.20)
    sim.dual_occurrence.record(START - 300, 0.20, 0.20)
    assert sim.dual_rate_skip_reason(now_ts=START) is None
    sim2 = DualSim("btc", 5, 30, 8, None, os.path.join(tmp, "t2.csv"), 100.0, "default",
                   dual_run_need=0, cancel_left_pct=0.0)
    assert sim2.dual_rate_skip_reason(now_ts=START) is None
    gap = GapDualSim("btc", 5, 1, 8, None, os.path.join(tmp, "g.csv"), 100.0, "default",
                     dual_run_need=2)
    assert gap.dual_detect_cents == 30
    assert gap.limit_cents == 1


def test_volume_usd_from_stats_endpoint():
    """Market.stats is often null; volume lives on /v1/markets/{id}/stats."""
    from predict_feed import _volume_usd_from_market

    assert _volume_usd_from_market({"stats": {"volumeTotalUsd": 12.5}}) == 12.5
    assert _volume_usd_from_market({"volumeTotalUsd": 9.0}) == 9.0
    assert _volume_usd_from_market({"stats": None}, market_id=None) == 0.0


def test_combo_strategy(tmp):
    sim = combo_sim(tmp, "combo", trend_windows=0)
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Down", True]}
    assert sim.regime_decision(START, None, 0.01) == ("skip", "streak_2_up")
    sim.history = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                   START - 1200: ["Down", True]}
    assert sim.regime_decision(START, None, 0.08) == ("against", "streak_3_up_move_+0.080pct")
    assert sim.regime_decision(START, None, 0.01) == ("skip", "streak_3_up_move_+0.010pct")
    sim.history = {START - 300: ["Up", False], START - 600: ["Down", True]}
    assert sim.regime_decision(START, None, 0.08) == ("skip", "streak_1_up")


def test_combo_continue(tmp):
    sim = combo_sim(tmp, "combo", trend_windows=0)
    three_up = {START - 300: ["Up", False], START - 600: ["Up", False], START - 900: ["Up", True],
                START - 1200: ["Down", True]}
    sim.history = dict(three_up)
    sim.moves = {START - 600: 0.04}
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    assert sim.regime_decision(START, None, 0.03) == ("continue", "streak_3_up_move_+0.030pct_slowing_from_+0.040pct")
    assert state.bet_side == "Up" and sim.moves[START - 300] == 0.03
    sim.moves[START - 600] = 0.02
    assert sim.regime_decision(START, None, 0.03) == ("against", "streak_3_up_move_+0.030pct")
    sim.moves[START - 600] = 0.2
    assert sim.regime_decision(START, None, 0.06) == ("against", "streak_3_up_move_+0.060pct")
    sim.moves[START - 600] = 0.04
    assert sim.regime_decision(START, None, 0.01)[0] == "continue"
    sim.continue_max_move_pct = 0
    assert sim.regime_decision(START, None, 0.01) == ("skip", "streak_3_up_move_+0.010pct")
    sim.continue_max_move_pct = 0.05

    state.action, state.action_reason = sim.regime_decision(START, None, 0.03)
    sim.resolve_decision(state, None, mode="continue")
    for offset, up, down in ((1, 0.55, 0.46), (290, 0.97, 0.04)):
        sim.on_tick(START + offset, up, down)
    state = sim.finish_window()
    assert state.fill_type == "only_up" and state.avg_price("Up") == 0.55
    assert sim.orders_text(state) == "with streak Up 8 @ 55¢"
    row = sim.settle(state, "Up", 100.0, 100.05, None, taker_fee_bps=200)
    assert row["action"] == "continue" and abs(sim.moves[START] - 0.05) < 1e-9

    against = combo_sim(tmp, "against")
    against.history, against.moves = dict(three_up), {START - 600: 0.04}
    assert against.regime_decision(START, None, 0.03) == ("against", "streak_3_up_move_+0.030pct")


def test_combo_trend(tmp):
    sim = combo_sim(tmp, "combo", trend_windows=12)
    # 12 windows before the streak: Up 3, Down 1, Up 4, Down 2, Up 2 -> 2 Up streaks v 0 Down
    before = ["Up"] * 3 + ["Down"] + ["Up"] * 4 + ["Down"] * 2 + ["Up"] * 2

    def setup(streak_side, n=3):
        streak_start = START - n * 300
        sim.history = {streak_start - (12 - i) * 300: [o, False] for i, o in enumerate(before)}
        sim.history[streak_start - 300] = ["Down" if streak_side == "Up" else "Up", False]
        sim.history.update({streak_start + i * 300: [streak_side, False] for i in range(n)})

    assert sim.trend_before(START - 900) is None
    setup("Down")
    assert sim.trend_before(START - 900) == ("Up", 2, 0)
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    tag = "trend_up_2v0_against_trend"
    assert sim.regime_decision(START, None, -0.03) == ("skip", f"streak_3_down_move_-0.030pct_{tag}")
    assert sim.regime_decision(START, None, -0.06) == ("against", f"streak_3_down_move_-0.060pct_{tag}")
    assert state.bet_side == "Up"
    # the streak kept going: no second bet against it, unless the stop is off
    sim.history[START] = ["Down", False]
    assert sim.regime_decision(START + 300, None, -0.08) == (
        "skip", f"streak_4_down_move_-0.080pct_{tag}_lost_on_this_streak")
    sim.against_stop_after_loss = False
    assert sim.regime_decision(START + 300, None, -0.08)[0] == "against"
    sim.against_stop_after_loss = True

    setup("Up")
    tag = "trend_up_2v0_with_trend"
    assert sim.regime_decision(START, None, 0.01) == ("skip", f"streak_3_up_move_+0.010pct_{tag}")  # move before unknown
    sim.moves[START - 600] = 0.04
    assert sim.regime_decision(START, None, 0.03) == ("continue", f"streak_3_up_move_+0.030pct_{tag}_slowing_from_+0.040pct")
    assert state.bet_side == "Up"
    assert sim.regime_decision(START, None, 0.045) == ("skip", f"streak_3_up_move_+0.045pct_{tag}")
    assert sim.regime_decision(START, None, 0.07) == ("skip", f"streak_3_up_move_+0.070pct_{tag}")

    before[:] = ["Up"] * 3 + ["Down"] * 3 + ["Up", "Down"] * 3
    setup("Up")
    assert sim.trend_before(START - 900) == (None, 1, 1)
    assert sim.regime_decision(START, None, 0.03) == ("skip", "streak_3_up_move_+0.030pct_no_trend_1v1")
    sim.history.pop(START - 1500)
    assert sim.regime_decision(START, None, 0.03) == ("skip", "streak_3_up_move_+0.030pct_no_trend_1v1")
    sim.history.pop(START - 1800)
    assert sim.regime_decision(START, None, 0.03) == ("skip", "streak_3_up_move_+0.030pct_trend_unknown")


def test_regime_history_from_log(tmp):
    sim = regime_sim(tmp)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.28, 0.73), (200, 0.73, 0.28)])
    assert sim.history[START] == [None, True]
    sim.settle(state, "Up", 1, 2, None)
    state = run_window(sim, [(0, 0.50, 0.51), (60, 0.45, 0.56)], start=START + 300, end=END + 300)
    sim.settle(state, "Down", 1, 2, None)
    loaded = regime_sim(tmp)
    loaded.load_history(sim.trades_file)
    assert loaded.history == {START: ["Up", True], START + 300: ["Down", False]}
    assert loaded.moves == {START: 100.0, START + 300: 100.0}
    assert loaded.regime_decision(START + 600) == ("dual", "dual_in_last_3")


def test_load_updown_fills_streak_gaps(tmp):
    updown = os.path.join(tmp, "btc-5-updown.csv")
    with open(updown, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Time stamp", "price_to_beat", "final_price", "lowest_up", "lowest_down", "outcome"])
        w.writerow([START - 900, "$100.00", "$99.00", "10¢", "40¢", "Down"])
        w.writerow([START - 600, "$99.00", "$98.00", "5¢", "50¢", "Down"])
        w.writerow([START - 300, "$98.00", "$97.00", "8¢", "45¢", "Down"])
    sim = against_sim(tmp)
    sim.load_updown(updown)
    assert sim.history[START - 300][0] == "Down"
    assert sim._streak_before(START) == (3, "Down")
    assert round(sim.moves[START - 300], 4) == round((97 - 98) / 98 * 100, 4)


# Up's bid (1 - Down ask) first reaches 61¢ at 1:10 in; Up then dips to 51¢ (fills at 52¢), Down to 21¢ (fills at 25¢)
LEADER_TICKS = [(0, 0.50, 0.51), (30, 0.55, 0.46), (70, 0.62, 0.39), (100, 0.51, 0.50), (200, 0.80, 0.21),
                (250, 0.85, 0.16)]


def leader_sim(tmp):
    # stop-loss and cancel are on for the dual; the leader strategy ignores them
    return LeaderSim("btc", 5, 30, 8, None, os.path.join(tmp, "trades.csv"), 100.0, "default",
                     stop_loss_seconds=20, stop_loss_live=True, savior_left_pct=0.0)


def test_leader_bought_at_ask(tmp):
    sim = leader_sim(tmp)
    assert sim.watch_seconds() == (60, 120) and sim.order_cost() == 5.6
    assert sim.prev_move_skip_reason(0.12) is None and sim.prev_move_skip_reason(-0.10) is None
    assert sim.prev_move_skip_reason(0.05) == "prev_move_+0.050pct_calm"
    assert sim.prev_move_skip_reason(None) == "prev_move_unknown"
    # Up's bid reaches 61¢ at 1:10 in: 8 Up bought at once at its 62¢ ask, held through the dip and to the end
    state = run_window(sim, LEADER_TICKS)
    assert state.leader_side == "Up" and state.leader_time_left == 230 and state.placed_time_left == 230
    assert state.action == "leader" and state.action_reason == "leader_up_at_01:10_in", state.action_reason
    assert state.fill_type == "only_up" and state.up_fill_price == 0.62 and state.up_taker
    assert state.up_fill_time_left == 230 and state.contracts("Up") == 8
    assert state.hedge_order is None and state.cancelled_time_left is None and state.stop_side is None
    row = sim.settle(state, "Up", 82900.0, 82950.0, 0.02, taker_fee_bps=200)
    assert row["pnl"] == "2.9408" and row["leader_side"] == "Up" and row["limit_cents"] == "ask<=70", row
    state = run_window(sim, LEADER_TICKS)
    assert sim.compute_result(state, "Down", taker_fee_bps=200)[1] == -5.0592


def test_leader_skips(tmp):
    sim = leader_sim(tmp)
    # Up reached 60¢ before 1:00 in: not a leader; nothing else by 2:00 in
    state = run_window(sim, [(0, 0.50, 0.51), (30, 0.65, 0.36), (70, 0.66, 0.35), (125, 0.70, 0.31)])
    assert not state.trading and not state.orders and state.action_reason == "no_leader"
    assert state.notes == ["no_leader_by_02:00_in", "not_traded"], state.notes
    assert sim.settle(state, "Down", 1, 2, None)["pnl"] == "0.0000"
    # Up early, then Down reaches 60¢ inside the watch: Down is the leader
    state = run_window(sim, [(0, 0.50, 0.51), (30, 0.65, 0.36), (90, 0.38, 0.63)])
    assert state.leader_side == "Down" and state.leader_time_left == 210 and state.down_fill_price == 0.63
    # leader's ask over the 70¢ cap (wide spread): skipped
    state = run_window(sim, [(0, 0.50, 0.51), (80, 0.40, 0.75)])
    assert state.leader_side == "Down" and not state.trading and not state.orders
    assert state.action_reason == "leader_down_ask_75c"
    # calm last window
    state = sim.start_window(START, END, "s", "1", now=START, decision_pending=True)
    sim.resolve_decision(state, sim.prev_move_skip_reason(0.03))
    sim.on_tick(START + 70, 0.62, 0.39)
    assert not state.trading and not state.orders and state.mode == "leader"
    assert state.action == "skip" and state.action_reason == "prev_move_+0.030pct_calm"


def main():
    with tempfile.TemporaryDirectory() as tmp:
        for test in (
            test_both_fill_and_lowest_times,
            test_one_side_win_and_loss,
            test_no_fill_and_unknown,
            test_preopen_dual_both_fill_hold,
            test_preopen_dual_only_one_side_no_early_reprice,
            test_preopen_dual_ladder_steps_open_leg,
            test_preopen_dual_cancel_no_fill,
            test_preopen_dual_no_cover_late,
            test_preopen_dual_rest_fills_after_open,
            test_preopen_dual_handoff_and_next_probe,
            test_preopen_dual_mismatch_places_fallback_keeps_next_probe,
            test_preopen_dual_no_probe_places_fallback,
            test_preopen_dual_maker_rebate_on_both_fill,
            test_gap_dual_places_on_proper_loser_dip,
            test_gap_dual_both_fill_settle_edge,
            test_gap_dual_no_place_until_proper_lose,
            test_farm_dual_sequential_99_pair,
            test_farm_dual_both_fill_settle_edge,
            test_place_at_and_taker_fill,
            test_quiet_dual_rest_both,
            test_dual_both_30_only_when_mixed,
            test_dual_skew_lift_and_other,
            test_dual_skew_strand_exit,
            test_dual_skew_holds_stranded_by_default,
            test_dual_waits_when_delta_loud,
            test_quiet_dual_waits_for_enter_after,
            test_scalp_timing_defaults,
            test_scalp_streak_fade_buys_other_side,
            test_scalp_streak_unknown_skips,
            test_scalp_streak_short_skips,
            test_scalp_streak_not_broken_skips,
            test_scalp_streak_zero_is_legacy_cheaper,
            test_atr_from_ranges,
            test_scalp_atr_gate,
            test_scalp_velocity_gate,
            test_scalp_velocity_no_latch_after_cool,
            test_scalp_velocity_no_precheap_latch,
            test_scalp_gate_order_atr_before_delta,
            test_scalp_warmup_blocks_then_allows,
            test_scalp_entry_allowed_at_inclusive_max,
            test_scalp_hard_cutoff_blocks_late_entry,
            test_scalp_hold_to_settle,
            test_scalp_tp,
            test_scalp_ladder_partial_then_settle,
            test_scalp_ladder_off_all_in,
            test_scalp_split_entry_and_tranche_tps,
            test_scalp_split_second_expires,
            test_scalp_delta_cap,
            test_scalp_trade_hours,
            test_trade_hours_blocks_dual,
            test_scalp_miss_is_loss,
            test_scalp_ignores_brief_wick,
            test_scalp_confirmed_stop,
            test_scalp_time_exit,
            test_scalp_only_when_mixed,
            test_scalp_rsi_zone,
            test_scalp_rsi_good_mix,
            test_savior_scales_with_duration,
            test_savior_favorable_locks_and_exits,
            test_savior_adverse_waits_until_force,
            test_savior_adverse_room_no_instant_recover,
            test_savior_stall_sells_without_progress,
            test_savior_progress_resets_stall,
            test_savior_locks_once,
            test_savior_tp_takes_precedence,
            test_joined_late_not_traded,
            test_no_ptb_not_traded_even_on_time,
            test_prev_move_filter,
            test_decision_pending_holds_orders,
            test_cancel_when_nothing_fills,
            test_hedge_split,
            test_stop_loss,
            test_stop_loss_logged_only,
            test_stop_loss_minimum_price,
            test_stop_checkpoints,
            test_reload_when_balance_too_low,
            test_cheap_side_bounces,
            test_rise_then_fall,
            test_book_averages,
            test_open_and_end_asks,
            test_snapshots_into_window,
            test_btc_delta_changes_on_change_only,
            test_tie,
            test_log_formats_and_capital_restore,
            test_old_log_upgraded_in_place,
            test_regime_decision,
            test_regime_favourite_window,
            test_against_strategy,
            test_against_waits_for_ask_under_max,
            test_against_gives_up_over_max_at_cancel_left,
            test_against_exactly_three_and_take_profit,
            test_against_structure,
            test_against_rsi_agree,
            test_against_move_vs_average,
            test_against_filter_bare_rsi_and_struct,
            test_stick_regime_classify_and_latch,
            test_combo_strategy,
            test_combo_continue,
            test_combo_trend,
            test_regime_history_from_log,
            test_load_updown_fills_streak_gaps,
            test_leader_bought_at_ask,
            test_leader_skips,
        ):
            test(tempfile.mkdtemp(dir=tmp))
            print(f"✅ {test.__name__}")
        test_book_and_slugs()
        print("✅ test_book_and_slugs")
        test_against_trades_path_per_filter()
        print("✅ test_against_trades_path_per_filter")
        test_dual_occurrence_rate()
        print("✅ test_dual_occurrence_rate")
        with tempfile.TemporaryDirectory() as tmp:
            test_dual_rate_gate_skips_low(tmp)
        print("✅ test_dual_rate_gate_skips_low")
        test_volume_usd_from_stats_endpoint()
        print("✅ test_volume_usd_from_stats_endpoint")
    print("All tests passed")


if __name__ == "__main__":
    main()
