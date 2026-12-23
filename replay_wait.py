#!/usr/bin/env python3
"""Offline wait-for-price study. Hybrid exit only; never changes live policy.

Each baseline breakout candidate (from the veto scan) may defer entry by up to N
M30 bars for a fixed US$0.30/oz more favourable quote. Baseline fills at the
original quoted level with adverse slippage once; waits must touch the unslipped
desired quote before slippage is applied.
"""
import argparse
import copy
import json
import math
import os
import sys
from collections import Counter
from contextlib import redirect_stdout
from datetime import date

import pandas as pd

import replay_controls as rc
import walkforward_entry as wf
from xauusd_accounting import DEFAULT_LOT_STEP, EntryControls, quote_price
from xauusd_accounting import SLIPPAGE_TICKS

WAIT_IMPROVE = 0.30
DEFAULT_HORIZON = 3


def _desired_quote(trade):
    sign = 1 if trade.side == "BUY" else -1
    return quote_price(trade.quoted_entry - sign * WAIT_IMPROVE)


def _touched(side, level, high, low):
    if side == "BUY":
        return low <= level
    return high >= level


def _baseline_arm(candidate, rows, times, start, controls):
    """Single-candidate immediate fill at the original quote."""
    import backtest as bt

    t = copy.copy(candidate)
    reason = t.prepare_entry(controls)
    if reason or candidate.bar_idx < start:
        return None, reason or "before_test"
    slip = SLIPPAGE_TICKS if t.side == "BUY" else -SLIPPAGE_TICKS
    t.entry_price = quote_price(t.quoted_entry + slip)
    free = rc._settle(t, rows, times, {})
    return t, free


def _wait_arm(candidate, rows, times, start, controls, horizon):
    import backtest as bt

    i = candidate.bar_idx
    if i < start:
        return None, "before_test", None
    desired = _desired_quote(candidate)
    sign = 1 if candidate.side == "BUY" else -1
    # Original gross TP1 must still clear 1:1 at the improved quote.
    risk = abs(candidate.quoted_entry - candidate.stop_price)
    gain = sign * (candidate.tp1_price - desired)
    if risk <= 0 or gain < risk - 1e-9:
        return None, "sub_threshold_after_wait", None
    fill_idx = None
    for j in range(i + 1, min(len(rows), i + 1 + horizon)):
        if j >= len(rows):
            break
        high, low, close, atr, op = map(float, rows[j])
        if math.isnan(atr) or atr <= 0:
            return None, "bad_atr", None
        if sign * (desired - candidate.stop_price) <= 0:
            return None, "stop_before_fill", None
        if sign * (candidate.tp1_price - desired) <= SLIPPAGE_TICKS:
            return None, "tp1_spent", None
        if _touched(candidate.side, desired, high, low):
            fill_idx = j
            break
    if fill_idx is None:
        return None, "expired", desired
    t = copy.copy(candidate)
    reason = t.prepare_entry(controls)
    if reason:
        return None, reason, desired
    t.bar_idx = fill_idx
    t.entry_date = times[fill_idx]
    t.quoted_entry = desired
    t.entry_price = quote_price(desired + sign * SLIPPAGE_TICKS)
    rc._settle(t, rows, times, {})
    return t, "", desired


def study(bars, tape, first_day, folds, risk_usd, lot_step, horizons):
    starts = wf.fold_starts(bars.index, first_day, folds)
    start = starts[0]
    controls = EntryControls("baseline", risk_usd, lot_step)
    rows = bars[["High", "Low", "Close", "ATR", "Open"]].to_numpy(dtype=float)
    times = bars.index
    ordered = [tape[i] for i in sorted(tape)]
    immediate, waits = {}, {}
    missed = Counter()
    for hz in horizons:
        waits[hz] = []
    for c in ordered:
        if c.bar_idx < start:
            continue
        base, why = _baseline_arm(c, rows, times, start, controls)
        if base:
            immediate[c.bar_idx] = base
        for hz in horizons:
            t, reason, desired = _wait_arm(c, rows, times, start, controls, hz)
            if t:
                waits[hz].append(t)
            elif reason:
                missed[f"h{hz}:{reason}"] += 1
    def score(trades):
        closed = wf.realized(trades)
        return dict(n=len(closed), net_r=round(sum(t.rr_achieved for t in closed), 4),
                    wins=sum(t.rr_achieved > 0 for t in closed))
    out = {
        "inputs": {"wait_improve_usd": WAIT_IMPROVE, "horizons": list(horizons),
                   "first_test": str(times[start]), "exit_model": "hybrid"},
        "immediate": score(list(immediate.values())),
        "wait": {str(h): score(waits[h]) for h in horizons},
        "missed": dict(missed),
    }
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--through", type=date.fromisoformat)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--risk-usd", type=float, default=20.0)
    parser.add_argument("--lot-step", type=float, default=DEFAULT_LOT_STEP)
    parser.add_argument("--horizons", default="1,3,6")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    wf.configure_study("hybrid")
    os.environ.update(BROKER_UTC_OFFSET_HOURS="-3")
    sys.modules["tvDatafeed"] = None
    horizons = tuple(int(x) for x in args.horizons.split(","))
    with redirect_stdout(sys.stderr):
        import backtest as bt
        EntryControls("baseline", args.risk_usd, args.lot_step)
        bars, daily = wf.load_csv(args.csv)
        cutoff = args.through or (pd.Timestamp.now(tz="UTC").date() - pd.Timedelta(days=1))
        bars, daily = bars.loc[:str(cutoff)], daily.loc[:str(cutoff)]
        bars = bt.add_indicators(bars.copy())
        tape = rc.collect_candidates(bars, daily)
    result = study(bars, tape, args.start, args.folds, args.risk_usd, args.lot_step, horizons)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
        return
    print(result)


if __name__ == "__main__":
    main()