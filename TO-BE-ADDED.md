# To-be-added (re-check before shipping)

Candidates that looked promising on a snapshot but are **not** defaults yet.
Re-run the noted replay after more windows accumulate; only promote if the edge holds
live-matched (same gates/fills as the bot).

---

## Against MAIN: persist hard move (6h net ≥ **2%** with structure)

**Status:** pending · say **execute persist** to implement  
**Scope:** `against_filter=struct_rsi` only (not bare / struct / rsi)  
**Proposed:** after exact-N + against-structure + RSI agree, also require 6h net %
aligned with local structure at **±2%**:
- structure down → net ≤ −2%
- structure up → net ≥ +2%
- else skip

Net from PTB of the window 6h ago → final of the last closed window.
Bars: 5m=72, 15m=24, 60m=6.

### Snapshot evidence (2026-11-18, full BTC updown ~36d)

Exact-2, `lowest_*`≤55¢ fill gate, flat 55¢ hold, C=8.

| Slice | n | WR | Σ |
|-------|---|----|---|
| Hard 2% + local (5m) | 27 | 74% | +$41 |
| Hard 2% + local (combined) | 34 | 68% | +$34 |
| Local when not hard (combined) | 641 | 55% | −$20 |

Hard |6h net|≥2% ≈ **6%** of windows (~2.2d / ~36d); mostly down. 15m/60m hard+local thin.

Agent rule: `.cursor/rules/execute-persist.mdc`

### Recheck before / when executing

1. Re-run hard-2% + `struct_rsi` live-matched table on current updown.
2. Implement only on MAIN; leave bare unchanged.

---

## Against: `struct_rsi` + UTC hours **12:00–20:00** only

**Status:** pending re-check · not implemented  
**Proposed:** after exact-2 + `struct_rsi` pass, skip unless window start hour ∈ [12, 20) UTC.  
**Do not use 08–20** — that band includes weak **08–12** and washes out the lift.

### Snapshot evidence (2026-11-12, exact-2 break WR / outcome)

| Slice (15+60, `struct_rsi` pass) | n | break WR |
|----------------------------------|---|----------|
| All hours | 147 | 55.8% |
| **12–20 UTC** | **43** | **62.8%** |
| 08–20 UTC (one block) | 69 | 55.1% (no lift) |
| 08–12 UTC | 26 | 42.3% |

Weekday vs weekend was flat (~55.7% / 56.1%) — not a candidate.

Live ≤50¢ hold fills for hour buckets were too thin to trust at snapshot time.

### Recheck

1. Rebuild exact-2 + `struct_rsi` break WR for **12–20 vs other** on 15m/60m (and 5m) updown.
2. Live-matched AgainstSim: `struct_rsi`, N=2, ≤50¢, hold; compare all-hours vs hour gate 12–20 (n, W, L, WR, EV, Σ).
3. Promote only if 12–20 still beats all-hours on WR **and** live EV/Σ with usable n; else drop or revise.
