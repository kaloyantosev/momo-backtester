"""Generate T1..T12 R-multiple & stop-loss backtest statistics for all MOMO strategy variants.

Mirrors the methodology of ema-200-300-reclaim/scripts/run_backtest.mjs adapted to MOMO FX:
- Entries & Stop Losses come strictly from MOMO's exact rules (including entry-candle avg_close /
  big-candle SL adjustments at t5[k]+300 with zero look-ahead).
- Targets T1 (1:1) through T12 (12:1) are derived directly from the active SL risk distance
  (entry +/- R * risk), NOT bound to a fixed 1:1 or 1.6:1 take-profit cap.
- Price path walks OANDA S5 (on entry bar and any touching 1m bar) -> 1m -> 5m mid OHLC (0 spread,
  prop-firm $5/lot round-turn commission accounted for in net EV).
- Conservative same-bar tie-break: if SL and an unreached target both touch inside one bar, SL hits
  first and no further targets count.

Produces web/momo_r_backtest.json (and syncs to public/static/momo_r_backtest.json).

Usage:
  python -B scripts/build_r_backtest.py --test
  python -B scripts/build_r_backtest.py
"""
from __future__ import annotations

import datetime as dt
import json
import math
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.data.calendar import load_events
from server.data.store import PAIRS, DataStore
from server.engine import backtest as bt_mod
from server.engine import strategy as st_mod
from server.engine.strategy import PriceAccess, _bars_after, merge_params, prepare

MAX_R = 12
TARGET_RS = list(range(1, MAX_R + 1))

STRATEGIES = [
    {
        "key": "m0_baseline",
        "code": "M0",
        "title": "M0 — Baseline MOMO (Original Rules)",
        "sub": "S1+S2 (11–15, 15–22 BGN) · Hook 2–5 · 30s delay & 30s checks · EMA line 0.25t · ST(3, 1.5)",
        "overrides": {},
        "clean_only": False,
    },
    {
        "key": "m1_s2_only",
        "code": "M1",
        "title": "M1 — US Session Only (S2)",
        "sub": "S2 only (15–22 BGN) · Hook 2–5 · 30s delay & 30s checks · EMA line 0.25t · ST(3, 1.5)",
        "overrides": {"s1_check_hour": 15, "s1_end_hour": 15},
        "clean_only": False,
    },
    {
        "key": "m2_s2_simple",
        "code": "M2",
        "title": "M2 — S2 + Simplified Open Entry (No 30s Checks)",
        "sub": "S2 only (15–22 BGN) · Hook 2–5 · Entry delay 0s (bar open) · No 30s checks · EMA line 0t",
        "overrides": {
            "s1_check_hour": 15, "s1_end_hour": 15,
            "entry_delay_sec": 0, "hook_confirm": False, "entry_still_check": False,
            "ema_on_line_ticks": 0.0,
        },
        "clean_only": False,
    },
    {
        "key": "m4_both_hook35",
        "code": "M4",
        "title": "M4 — Both Sessions + Hook 3–5 + Open Entry",
        "sub": "S1+S2 (11–22 BGN) · Hook 3–5 · Entry delay 0s (bar open) · No 30s checks · EMA line 0t",
        "overrides": {
            "hook_min": 3,
            "entry_delay_sec": 0, "hook_confirm": False, "entry_still_check": False,
            "ema_on_line_ticks": 0.0,
        },
        "clean_only": False,
    },
    {
        "key": "m6_s2_hook35",
        "code": "M6",
        "title": "M6 — S2 + Hook 3–5 + Open Entry (Top UI Variant)",
        "sub": "S2 only (15–22 BGN) · Hook 3–5 · Entry delay 0s (bar open) · No 30s checks · EMA line 0t",
        "overrides": {
            "s1_check_hour": 15, "s1_end_hour": 15, "hook_min": 3,
            "entry_delay_sec": 0, "hook_confirm": False, "entry_still_check": False,
            "ema_on_line_ticks": 0.0,
        },
        "clean_only": False,
    },
    {
        "key": "m7_s2_clean",
        "code": "M7",
        "title": "M7 — S2 + Clean Hooks (No Zero-Bar Adj) + Open Entry",
        "sub": "S2 only (15–22 BGN) · Hook 2–5 · Clean hooks only (no 0-bar flip adj) · Delay 0s · EMA line 0t",
        "overrides": {
            "s1_check_hour": 15, "s1_end_hour": 15,
            "entry_delay_sec": 0, "hook_confirm": False, "entry_still_check": False,
            "ema_on_line_ticks": 0.0,
        },
        "clean_only": True,
    },
    {
        "key": "m8_s2_clean_hook35",
        "code": "M8",
        "title": "M8 — S2 + Clean Hooks + Hook 3–5 (Strictest Core)",
        "sub": "S2 only (15–22 BGN) · Hook 3–5 · Clean hooks only · Delay 0s · No 30s checks · EMA line 0t",
        "overrides": {
            "s1_check_hour": 15, "s1_end_hour": 15, "hook_min": 3,
            "entry_delay_sec": 0, "hook_confirm": False, "entry_still_check": False,
            "ema_on_line_ticks": 0.0,
        },
        "clean_only": True,
    },
    {
        "key": "m9_wider_st20",
        "code": "M9",
        "title": "M9 — Wider Stop: Supertrend (3, 2.0) + Open Entry",
        "sub": "S1+S2 (11–22 BGN) · Supertrend(3, 2.0) · Hook 2–5 · Delay 0s · No 30s checks · EMA line 0t",
        "overrides": {
            "st_factor": 2.0,
            "entry_delay_sec": 0, "hook_confirm": False, "entry_still_check": False,
            "ema_on_line_ticks": 0.0,
        },
        "clean_only": False,
    },
]


def _r1(x: float | None) -> float | None:
    return None if x is None or not math.isfinite(x) else round(float(x), 1)


def _r2(x: float | None) -> float | None:
    return None if x is None or not math.isfinite(x) else round(float(x), 2)


def _mean_sd(arr: list[float]) -> tuple[float | None, float | None]:
    n = len(arr)
    if n == 0:
        return None, None
    avg = sum(arr) / n
    if n < 2:
        return _r1(avg), 0.0
    var = sum((v - avg) ** 2 for v in arr) / (n - 1)
    return _r1(avg), _r1(math.sqrt(var))


def simulate_targets_bars(
    bars: list[tuple[int, float, float, float, float]],
    d: int,
    T: int,
    entry: float,
    sl_init: float,
    adjust_at: int | None = None,
    sl2: float | None = None,
    deadline: int | None = None,
) -> dict | None:
    """Core conservative bar-by-bar target/SL simulator (used directly by unit tests and S5/1m/5m walker).

    `bars`: iterable of (t_epoch, o, h, l, c) in chronological order (only bars with t >= T checked).
    SL is checked BEFORE any unreached target on the same bar (conservative tie-break).
    """
    sgn = 1 if d == 1 else -1
    sl = sl_init
    risk = sgn * (entry - sl)
    if risk <= 0:
        return None
    adjusted = False
    targets = [0.0] + [entry + sgn * k * risk for k in TARGET_RS]
    hit_hrs: list[float | None] = [None] * (MAX_R + 1)
    sl_hit = False
    sl_hrs: float | None = None
    closed_by_deadline = False
    deadline_r = 0.0

    for t, o, hi, lo, cl in bars:
        if t < T:
            continue
        if adjust_at is not None and not adjusted and t >= adjust_at and sl2 is not None:
            r2 = sgn * (entry - sl2)
            if r2 > 0:
                sl = sl2
                risk = r2
                targets = [0.0] + [entry + sgn * k * risk for k in TARGET_RS]
            adjusted = True
        if deadline is not None and t >= deadline:
            closed_by_deadline = True
            deadline_r = sgn * (o - entry) / risk
            break
        # Conservative SL-first check
        touched_sl = (lo <= sl) if d == 1 else (hi >= sl)
        if touched_sl:
            sl_hit = True
            sl_hrs = max(0.0, (t - T) / 3600.0)
            break
        hrs = max(0.0, (t - T) / 3600.0)
        for k in TARGET_RS:
            if hit_hrs[k] is not None:
                continue
            if (hi >= targets[k]) if d == 1 else (lo <= targets[k]):
                hit_hrs[k] = hrs

    reached_t1 = hit_hrs[1] is not None
    return {
        "sl_risk": risk,
        "sl_before_t1": sl_hit and not reached_t1,
        "sl_hrs": sl_hrs if (sl_hit and not reached_t1) else None,
        "sl_hit_any": sl_hit,
        "closed_before_t1": (closed_by_deadline or not sl_hit) and not reached_t1,
        "deadline_r": deadline_r if closed_by_deadline else None,
        "hit_hrs": hit_hrs,
    }


def simulate_trade_r_path(
    pa: PriceAccess,
    d: int,
    k_entry: int,
    T: int,
    entry: float,
    sl_init: float,
    adjust_at: int | None = None,
    sl2: float | None = None,
    deadline: int | None = None,
) -> dict | None:
    """Walk OANDA S5 (entry bar + any touching 1m bar) -> 1m -> 5m mid OHLC to track SL and T1..T12."""
    pp = pa.pp
    sgn = 1 if d == 1 else -1
    sl = sl_init
    risk = sgn * (entry - sl)
    if risk <= 0:
        return None
    adjusted = False
    targets = [0.0] + [entry + sgn * k * risk for k in TARGET_RS]
    hit_hrs: list[float | None] = [None] * (MAX_R + 1)
    sl_hit = False
    sl_hrs: float | None = None
    closed_by_deadline = False
    deadline_r = 0.0
    half = pp.spread / 2.0
    side = 0 if d == 1 else 1

    def maybe_adjust(t: int) -> None:
        nonlocal sl, risk, targets, adjusted
        if adjust_at is not None and not adjusted and t >= adjust_at and sl2 is not None:
            r2 = sgn * (entry - sl2)
            if r2 > 0:
                sl = sl2
                risk = r2
                targets = [0.0] + [entry + sgn * k * risk for k in TARGET_RS]
            adjusted = True

    def next_unreached_target() -> float | None:
        for k in TARGET_RS:
            if hit_hrs[k] is None:
                return targets[k]
        return None

    def process_ohlc(t: int, o: float, hi: float, lo: float, cl: float, partial: bool = False) -> bool:
        """Returns True if trade terminated (SL or deadline)."""
        nonlocal sl_hit, sl_hrs, closed_by_deadline, deadline_r
        maybe_adjust(t)
        if deadline is not None and t >= deadline:
            closed_by_deadline = True
            deadline_r = sgn * (o - entry) / risk
            return True
        touched_sl = (lo <= sl) if d == 1 else (hi >= sl)
        if touched_sl:
            sl_hit = True
            sl_hrs = max(0.0, (t - T) / 3600.0)
            return True
        hrs = max(0.0, (t - T) / 3600.0)
        for k in TARGET_RS:
            if hit_hrs[k] is not None:
                continue
            tgt = targets[k]
            hit = ((cl >= tgt) if partial else (hi >= tgt)) if d == 1 else ((cl <= tgt) if partial else (lo <= tgt))
            if hit:
                hit_hrs[k] = hrs
        return False

    def walk_s5(rows: np.ndarray, t_min: int) -> bool:
        for r in rows:
            t = int(r[0])
            if t < t_min:
                continue
            if pa.fill_mid and len(r) >= 13:
                ohlc = r[9:13] - half if side == 0 else r[9:13] + half
            else:
                ohlc = r[1:5] if side == 0 else r[5:9]
            if process_ohlc(t, float(ohlc[0]), float(ohlc[1]), float(ohlc[2]), float(ohlc[3]), False):
                return True
        return False

    if deadline is not None and deadline < T:
        deadline = T

    bar0 = int(pp.t5[k_entry])
    scan_from = bar0
    if pa.s5 is not None:
        rows = pa.s5_rows(bar0, bar0 + 300)
        if rows is not None and len(rows):
            if walk_s5(rows, T):
                reached_t1 = hit_hrs[1] is not None
                return {
                    "sl_risk": risk,
                    "sl_before_t1": sl_hit and not reached_t1,
                    "sl_hrs": sl_hrs if (sl_hit and not reached_t1) else None,
                    "sl_hit_any": sl_hit,
                    "closed_before_t1": (closed_by_deadline or not sl_hit) and not reached_t1,
                    "deadline_r": deadline_r if closed_by_deadline else None,
                    "hit_hrs": hit_hrs,
                }
            scan_from = bar0 + 300

    for tb, rs, b, a in _bars_after(pp, scan_from):
        if tb < scan_from or tb + rs <= T:
            continue
        maybe_adjust(tb)
        if deadline is not None and tb >= deadline:
            if pa.fill_mid and pa.s5 is not None:
                rows = pa.s5_rows(tb, tb + rs)
                if rows is not None and len(rows):
                    if walk_s5(rows, tb):
                        break
            mid_o = float(((b[0] + a[0]) / 2.0) + (-half if side == 0 else half)) if pa.fill_mid else float(b[0] if side == 0 else a[0])
            closed_by_deadline = True
            deadline_r = sgn * (mid_o - entry) / risk
            break

        # Envelope for drill-down check (same logic as strategy.py)
        env_hi = float(max(b[1], a[1])) if pa.fill_mid else float(b[1] if side == 0 else a[1])
        env_lo = float(min(b[2], a[2])) if pa.fill_mid else float(b[2] if side == 0 else a[2])
        mid_ohlc = (((b + a) / 2.0) - half if side == 0 else ((b + a) / 2.0) + half) if pa.fill_mid else (b if side == 0 else a)
        inside = deadline is not None and tb < deadline < tb + rs
        partial = tb < T

        sl_near = (env_lo <= sl) if d == 1 else (env_hi >= sl)
        ntgt = next_unreached_target()
        tgt_near = False if ntgt is None else ((env_hi >= ntgt) if d == 1 else (env_lo <= ntgt))

        if pa.s5 is not None and rs == 60 and not partial and (inside or sl_near or tgt_near):
            rows = pa.s5_rows(tb, tb + rs)
            if rows is not None and len(rows):
                if walk_s5(rows, tb):
                    break
                continue

        if inside:
            if sl_near:
                sl_hit = True
                sl_hrs = max(0.0, (max(tb, T) - T) / 3600.0)
                break
            frac = (deadline - tb) / rs
            px_d = float(mid_ohlc[0] + (mid_ohlc[3] - mid_ohlc[0]) * frac)
            closed_by_deadline = True
            deadline_r = sgn * (px_d - entry) / risk
            break

        if process_ohlc(max(tb, T), float(mid_ohlc[0]), float(mid_ohlc[1]), float(mid_ohlc[2]), float(mid_ohlc[3]), partial):
            break

    reached_t1 = hit_hrs[1] is not None
    return {
        "sl_risk": risk,
        "sl_before_t1": sl_hit and not reached_t1,
        "sl_hrs": sl_hrs if (sl_hit and not reached_t1) else None,
        "sl_hit_any": sl_hit,
        "closed_before_t1": (closed_by_deadline or not sl_hit) and not reached_t1,
        "deadline_r": deadline_r if closed_by_deadline else None,
        "hit_hrs": hit_hrs,
    }


def make_bucket() -> dict:
    return {
        "n": 0,
        "sl_before_t1": 0,
        "closed_before_t1": 0,
        "sl_hrs": [],
        "sl_pips": [],
        "comm_r": [],
        "t_hrs": [[] for _ in range(MAX_R + 1)],
        "t_ev_r": [[] for _ in range(MAX_R + 1)],  # net R per trade if targeting R_k (after $5/lot comm)
    }


def add_record(bucket: dict, rec: dict) -> None:
    bucket["n"] += 1
    bucket["sl_pips"].append(rec["sl_pips"])
    bucket["comm_r"].append(rec["comm_r"])
    if rec["sl_before_t1"]:
        bucket["sl_before_t1"] += 1
        if rec["sl_hrs"] is not None:
            bucket["sl_hrs"].append(rec["sl_hrs"])
    elif rec["closed_before_t1"]:
        bucket["closed_before_t1"] += 1

    comm_r = rec["comm_r"]
    for k in TARGET_RS:
        if rec["hit_hrs"][k] is not None:
            bucket["t_hrs"][k].append(rec["hit_hrs"][k])
            bucket["t_ev_r"][k].append(float(k) - comm_r)
        elif rec["sl_hit_any"]:
            bucket["t_ev_r"][k].append(-1.0 - comm_r)
        elif rec["deadline_r"] is not None:
            bucket["t_ev_r"][k].append(float(rec["deadline_r"]) - comm_r)
        else:
            # still open at end of dataset (rare)
            bucket["t_ev_r"][k].append(-comm_r)


def finalize_bucket(b: dict) -> dict:
    n = b["n"]
    sl_avg, sl_sd = _mean_sd(b["sl_hrs"])
    slp_avg, slp_sd = _mean_sd(b["sl_pips"])
    avg_comm_r = (sum(b["comm_r"]) / n) if n else 0.0
    targets = []
    best_ev = None
    best_r = None
    for k in TARGET_RS:
        hits = len(b["t_hrs"][k])
        h_avg, h_sd = _mean_sd(b["t_hrs"][k])
        ev_r = (sum(b["t_ev_r"][k]) / n) if n else 0.0
        ev_r2 = _r2(ev_r)
        if n > 0 and (best_ev is None or ev_r > best_ev):
            best_ev = ev_r
            best_r = k
        targets.append({
            "r": k,
            "hits": hits,
            "pct": _r1((hits / n) * 100.0) if n else 0.0,
            "avgHrs": h_avg,
            "sdHrs": h_sd,
            "evR": ev_r2,
        })
    return {
        "n": n,
        "slBeforeT1": b["sl_before_t1"],
        "slBeforeT1Pct": _r1((b["sl_before_t1"] / n) * 100.0) if n else 0.0,
        "slBeforeT1AvgHrs": sl_avg,
        "slBeforeT1SdHrs": sl_sd,
        "openBeforeT1": b["closed_before_t1"],
        "openBeforeT1Pct": _r1((b["closed_before_t1"] / n) * 100.0) if n else 0.0,
        "avgSlPips": slp_avg,
        "sdSlPips": slp_sd,
        "avgCommR": _r2(avg_comm_r),
        "bestEvR": _r2(best_ev) if best_ev is not None else None,
        "bestR": best_r,
        "targets": targets,
    }


def _compute_momo_sl_and_deadline(pp, P: dict, tab: dict, ntimes: np.ndarray, tr: dict):
    """Recompute exact MOMO sl_init, adjust_at, sl2, and intraday deadline for a trade returned by run_backtest."""
    d = 1 if tr["dir"] == "BUY" else -1
    sgn = d
    T = int(tr["entry_ts"])
    k = int(np.searchsorted(pp.t5, T, side="right")) - 1
    C = k - 1
    tick = pp.tick
    rnd = lambda v: round(round(v / tick) * tick, 6)  # noqa: E731

    big_pips = float(P["big_candle_pips"])
    rng_sig = round((pp.h[C] - pp.l[C]) / pp.pip, 6)
    rng_pre = round((pp.h[C - 1] - pp.l[C - 1]) / pp.pip, 6)
    big = big_pips > 0 and rng_sig >= big_pips and rng_pre >= big_pips
    sl_init = float(tr["sl_initial"])
    entry = float(tr["entry"])
    adjust_at = sl2 = None
    if P["sl_mode"] != "avg_live" and (big or P["sl_mode"] == "avg_close"):
        if pp.sdir[k] == -d:
            cand = rnd(pp.st[k]) if big else rnd((pp.st[C] + pp.st[k]) / 2.0)
            if sgn * (entry - cand) > 0:
                adjust_at, sl2 = int(pp.t5[k]) + 300, cand

    # Intraday MOMO deadline (identical to backtest.py:372-411)
    deadline = None
    cb = int(P["close_before_news_min"]) * 60
    if cb > 0 and len(ntimes):
        j = int(np.searchsorted(ntimes, T + cb, side="right"))
        if j < len(ntimes):
            deadline = int(ntimes[j]) - cb
    if P["close_at_session_end"] and tr["session"]:
        end_h = int(P["s1_end_hour"] if tr["session"] == "S1" else P["s2_end_hour"])
        se = bt_mod._local_end(pp.loc_date[k], end_h, P["tz"])
        if se > T and (deadline is None or se < deadline):
            deadline = se
    if P["close_at_day_end"]:
        de = bt_mod._day_close(pp.loc_date[k], T, P)
        if deadline is None or de < deadline:
            deadline = de
    if P["close_on_red_session"] and P["use_adx_filter"] and tr["session"] == "S1":
        _, us_green, _, us_check = tab.get((pp.loc_date[k], 2), (0, True, 0, 0))
        if not us_green and us_check > T and (deadline is None or us_check < deadline):
            deadline = us_check
    if P.get("exit_on_entry_ema_cross", True):
        if sgn * (pp.c[k] - pp.ema[k]) < -float(P["ema_on_line_ticks"]) * pp.tick:
            close_entry_bar = int(pp.t5[k]) + 300
            if close_entry_bar > T and (deadline is None or close_entry_bar <= deadline):
                deadline = close_entry_bar
    if P.get("exit_on_entry_hist_fade", True) and sgn * (pp.hist[k] - pp.hist[C]) <= 0:
        close_entry_bar = int(pp.t5[k]) + 300
        if close_entry_bar > T and (deadline is None or close_entry_bar <= deadline):
            deadline = close_entry_bar
    return k, sl_init, adjust_at, sl2, deadline


def self_test() -> None:
    hr = 3600
    # 1. Long trade hits T1, T2, then touches T3 AND SL on same bar -> conservative SL-first blocks T3
    bars = [
        (0 * hr, 1.1000, 1.1002, 1.0998, 1.1000),  # entry=1.1000, sl=1.0990 (risk=0.0010=10p) -> T1=1.1010, T2=1.1020, T3=1.1030
        (1 * hr, 1.1002, 1.1012, 1.0995, 1.1010),  # hits T1 at 1h
        (3 * hr, 1.1010, 1.1023, 1.1005, 1.1018),  # hits T2 at 3h
        (5 * hr, 1.1015, 1.1035, 1.0989, 1.0992),  # touches BOTH T3 and SL -> SL wins!
        (8 * hr, 1.1000, 1.1150, 1.1000, 1.1150),  # after SL -> must NOT count
    ]
    r1 = simulate_targets_bars(bars, d=1, T=0, entry=1.1000, sl_init=1.0990)
    assert r1 is not None
    assert r1["sl_before_t1"] is False
    assert r1["hit_hrs"][1] == 1.0
    assert r1["hit_hrs"][2] == 3.0
    assert r1["hit_hrs"][3] is None, "Same-bar SL must prevent T3"
    assert r1["hit_hrs"][12] is None

    # 2. SL before T1
    bars_sl = [
        (0 * hr, 1.1000, 1.1005, 1.0995, 1.1000),
        (2 * hr, 1.0998, 1.1009, 1.0989, 1.0991),
    ]
    r2 = simulate_targets_bars(bars_sl, d=1, T=0, entry=1.1000, sl_init=1.0990)
    assert r2 is not None and r2["sl_before_t1"] is True and r2["sl_hrs"] == 2.0 and r2["hit_hrs"][1] is None

    # 3. Entry-candle SL adjustment updates target levels at adjust_at
    bars_adj = [
        (0, 1.1000, 1.1005, 1.0995, 1.1004),      # initial SL=1.0990 (risk=10p -> T1=1.1010)
        (300, 1.1004, 1.1006, 1.1001, 1.1005),    # SL tightens to 1.0995 (risk=5p -> T1=1.1005, T2=1.1010)
        (600, 1.1005, 1.1011, 1.1004, 1.1010),    # hits T2 (1.1010) under updated 5p risk!
    ]
    r3 = simulate_targets_bars(bars_adj, d=1, T=0, entry=1.1000, sl_init=1.0990, adjust_at=300, sl2=1.0995)
    assert r3 is not None and r3["hit_hrs"][1] is not None and r3["hit_hrs"][2] is not None
    assert abs(r3["sl_risk"] - 0.0005) < 1e-9

    # 4. Short trade with deadline before SL/T1
    bars_sh = [
        (0, 1.1000, 1.1004, 1.0996, 1.0998),      # SELL entry=1.1000, SL=1.1010 (10p) -> T1=1.0990
        (300, 1.0998, 1.1002, 1.0995, 1.0996),
        (600, 1.0996, 1.0997, 1.0985, 1.0986),    # deadline at 600 -> exits at open 1.0996 (+0.4R) before T1
    ]
    r4 = simulate_targets_bars(bars_sh, d=-1, T=0, entry=1.1000, sl_init=1.1010, deadline=600)
    assert r4 is not None and r4["sl_before_t1"] is False and r4["closed_before_t1"] is True
    assert r4["hit_hrs"][1] is None and abs(r4["deadline_r"] - 0.4) < 1e-6

    print("self_test OK (4/4 assertions passed)")


def main() -> None:
    if "--test" in sys.argv:
        self_test()
        return

    # Skip MTM curve & Pine indicator comparison during batch extraction (zero impact on trades)
    bt_mod._Run._equity_window = lambda self, *a, **kw: None
    bt_mod.pine_indicator_signals = lambda *a, **kw: ([], [])

    cache = ROOT / "data_cache"
    store = DataStore(cache, cache)

    # Full continuous OANDA cache: 2024-12-01 -> 2026-11-06 (start entries 2024-12-03 so 1H ADX(10) has warmup)
    t_load_start = pd.Timestamp("2024-12-01", tz="UTC")
    t_start = pd.Timestamp("2024-12-03", tz="UTC")
    t_end = pd.Timestamp("2026-11-06", tz="UTC")

    print("Loading full OANDA 1m+5m+1H+S5 dataset (2024-12-01 -> 2026-11-06)...", flush=True)
    pdatas = store.get_many(PAIRS, "oanda", t_load_start, t_end, False, True)
    events = load_events(cache / "calendar", pd.Timestamp("2024-11-28").date(), pd.Timestamp("2026-11-12").date())
    print(f"Loaded {len(pdatas)} pairs and {len(events)} calendar events.", flush=True)

    PERIOD_KEYS = ["all", "y2025", "y2026", "dec24"]
    MODES = ["sl_only", "momo_exits"]
    DIRS = ["both", "long", "short"]

    def empty_mode_tree() -> dict:
        return {
            dk: {
                "periods": {pk: make_bucket() for pk in PERIOD_KEYS},
                "pairs": {p: make_bucket() for p in PAIRS},
            }
            for dk in DIRS
        }

    out_strategies = {}

    for spec in STRATEGIES:
        # Use rr=50 in run_backtest so no artificial 1.6R TP closes a trade prematurely during entry discovery
        P = merge_params({**spec["overrides"], "rr": 50.0})
        res = bt_mod.run_backtest(pdatas, events, P, t_start, t_end, store.s5, None, None)
        trades = res["trades"]
        if spec["clean_only"]:
            trades = [t for t in trades if not t["hook_zero_adjusted"]]

        # Prepare per-pair contexts once for this parameter set
        prep = {p: prepare(pdatas[p], P) for p in PAIRS}
        rates = bt_mod.RateBook(prep)
        tabs = {p: st_mod.session_table(prep[p], P) for p in PAIRS}
        ntimes_map = {p: st_mod.news_times(events, p, P)[0] for p in PAIRS}
        pas = {p: PriceAccess(prep[p], P, store.s5, None) for p in PAIRS}

        units = float(P["lots"]) * 100000.0
        comm_usd = float(P["commission_per_lot"]) * float(P["lots"])

        mode_trees = {m: empty_mode_tree() for m in MODES}

        for tr in trades:
            pair = tr["pair"]
            pp = prep[pair]
            d = 1 if tr["dir"] == "BUY" else -1
            dir_key = "long" if d == 1 else "short"
            entry_iso = tr["entry_time"]
            if entry_iso < "2025-01-01":
                p_key = "dec24"
            elif entry_iso < "2026-01-01":
                p_key = "y2025"
            else:
                p_key = "y2026"

            k, sl_init, adjust_at, sl2, deadline = _compute_momo_sl_and_deadline(
                pp, P, tabs[pair], ntimes_map[pair], tr
            )

            for m_key, dl in (("sl_only", None), ("momo_exits", deadline)):
                sim = simulate_trade_r_path(
                    pas[pair], d, k, int(tr["entry_ts"]), float(tr["entry"]), sl_init, adjust_at, sl2, dl
                )
                if sim is None:
                    continue
                sl_pips = sim["sl_risk"] / pp.pip
                risk_usd = rates.to_usd(pair, sim["sl_risk"] * units, int(tr["entry_ts"]), float(tr["entry"]))
                comm_r = (comm_usd / risk_usd) if risk_usd > 0 else 0.0
                rec = {**sim, "sl_pips": sl_pips, "comm_r": comm_r}

                for dk in ("both", dir_key):
                    add_record(mode_trees[m_key][dk]["periods"]["all"], rec)
                    add_record(mode_trees[m_key][dk]["periods"][p_key], rec)
                    add_record(mode_trees[m_key][dk]["pairs"][pair], rec)

        # Finalize all buckets
        final_modes = {}
        for m_key in MODES:
            final_modes[m_key] = {}
            for dk in DIRS:
                final_modes[m_key][dk] = {
                    "periods": {pk: finalize_bucket(mode_trees[m_key][dk]["periods"][pk]) for pk in PERIOD_KEYS},
                    "pairs": {p: finalize_bucket(mode_trees[m_key][dk]["pairs"][p]) for p in PAIRS},
                }

        b_sl = final_modes["sl_only"]["both"]["periods"]["all"]
        b_mm = final_modes["momo_exits"]["both"]["periods"]["all"]
        print(
            f"  {spec['code']} {spec['key']:18s} | n={b_sl['n']:3d} | "
            f"SL-only: T1={b_sl['targets'][0]['pct']:4.1f}% T2={b_sl['targets'][1]['pct']:4.1f}% T3={b_sl['targets'][2]['pct']:4.1f}% "
            f"Best={b_sl['bestEvR']:+.2f}R@T{b_sl['bestR']} | "
            f"MOMO-exits: T1={b_mm['targets'][0]['pct']:4.1f}% T2={b_mm['targets'][1]['pct']:4.1f}% Best={b_mm['bestEvR']:+.2f}R@T{b_mm['bestR']}",
            flush=True,
        )

        out_strategies[spec["key"]] = {
            "key": spec["key"],
            "code": spec["code"],
            "title": spec["title"],
            "sub": spec["sub"],
            "overrides": spec["overrides"],
            "cleanOnly": spec["clean_only"],
            "modes": final_modes,
        }

    payload = {
        "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "asOf": "2026-11-05",
        "dateRange": {"start": "2024-12-03", "end": "2026-11-05"},
        "pairs": PAIRS,
        "periods": [
            {"key": "all", "label": "All (23m)"},
            {"key": "y2025", "label": "2025 (IS)"},
            {"key": "y2026", "label": "2026 Jan–Nov (OOS)"},
            {"key": "dec24", "label": "Dec 2024 (Unseen)"},
        ],
        "costs": {"spreadPips": 0.0, "commissionPerLotUsd": 5.0, "fillBasis": "mid"},
        "rules": {
            "sl": "MOMO Supertrend SL (signal candle ST, then avg signal/entry ST at entry candle close; big candles >= 9p use entry ST)",
            "targets": "T1 (1:1) through T12 (12:1) multiples of active SL distance",
            "sameBarTieBreak": "Conservative (SL hits before unreached targets on same S5/1m/5m bar)",
            "precision": "OANDA S5 on entry bar & any touching 1m bar, 1m everywhere else",
        },
        "strategyOrder": [s["key"] for s in STRATEGIES],
        "strategies": out_strategies,
    }

    web_out = ROOT / "web" / "momo_r_backtest.json"
    pub_out = ROOT / "public" / "static" / "momo_r_backtest.json"
    pub_out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, separators=(",", ":"))
    web_out.write_text(text, encoding="utf-8")
    shutil.copyfile(web_out, pub_out)
    print(f"Wrote {web_out} ({len(text):,} bytes) and synced to {pub_out}", flush=True)


if __name__ == "__main__":
    main()
