#!/usr/bin/env python3
"""Fixed XAUUSD entry, risk and exit comparisons. Offline M30 only, no strategy selection.

The expensive scan vetoes every order to observe the first eligible candidate
on *every* bar. No entry, veto or exit in one portfolio determines the next
opportunity in another. Only the exit attribution diagnostic fixes entries.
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

import walkforward_entry as wf
from xauusd_accounting import DEFAULT_LOT_STEP, MAX_SELL_EXTENSION_ATR, EntryControls


EXIT_TESTS = {
    "no_tp2": {"keep_tp2": False},
    "no_be": {"tp1_breakeven": False},
    "delay_trail": {"delay_trail": True},
}


def collect_candidates(bars, daily):
    """One strict, no-exposure scan. A veto must never reveal the runner-up."""
    import backtest as bt

    wf.check_study_settings()
    tape = {}

    def collect(t):
        if t.bar_idx in tape:
            raise ValueError("Multiple first choices for one bar")
        tape[t.bar_idx] = t
        return False

    if bt.run_backtest(bars, daily, entry_filter=collect, strict=True):
        raise RuntimeError("The observation pass unexpectedly traded")
    return tape


def _validate(bars, tape):
    import backtest as bt

    wf.check_study_settings()
    if not bt.MOMENTUM_HOLD_EXIT or not bt.HYBRID_EXIT or bt.COMMISSION_PER_TRADE != 0:
        raise ValueError("The reference exit must be hybrid with spread-only costs")
    if (bars.index[1:] - bars.index[:-1]).min() != pd.Timedelta(minutes=30):
        raise ValueError("Expected M30 timestamps")
    for i, t in tape.items():
        if (not bt.WARMUP_BARS <= i < len(bars) or t.bar_idx != i
                or t.entry_date != bars.index[i] or t.signal_date != t.entry_date
                or t.limit_order or t.entry_mode != "breakout" or t.entry_controls is not None
                or t.closed or t.bars_held or t.exit_date is not None or t.tp1_hit or t.tp2_hit
                or t.pnl_tp1 or t.pnl_tp2 or t.pnl_tp3 or t.trail_active or t.trail_profit_reached
                or t.trail_stop is not None or t.side not in ("BUY", "SELL") or t.quoted_entry is None):
            raise ValueError(f"Expected a fresh uncapped market candidate at bar {i}")
        slip = bt.SLIPPAGE_TICKS * (1 if t.side == "BUY" else -1)
        if not math.isclose(t.quoted_entry + slip, t.entry_price, abs_tol=1e-8, rel_tol=0):
            raise ValueError(f"Inconsistent adverse fill at bar {i}")


def _settle(t, rows, times, exits):
    """Single position: return the first bar free to re-enter, before cooldown."""
    import backtest as bt

    for i in range(t.bar_idx + 1, len(rows)):
        high, low, close, atr, op = map(float, rows[i])
        if math.isnan(atr) or atr <= 0:
            continue
        if bt.simulate_trade_on_bar(t, high, low, close, atr, op, exit_date=times[i], **exits):
            return i  # engine manages exits before scanning this bar
    bt._mark_open_trades_at_data_end([t], float(rows[-1, 2]), times[-1])
    return len(rows)


def _portfolio(ordered, rows, times, start, controls, exits):
    import backtest as bt

    trades, vetoes = [], Counter()
    free = seen = resized = 0
    for candidate in ordered:
        i = candidate.bar_idx
        if i < free:
            continue
        t = copy.copy(candidate)
        reason = t.prepare_entry(controls)
        if i >= start:
            seen += 1
            if reason:
                vetoes[reason] += 1
            elif t.position_size < candidate.position_size:
                resized += 1
        if reason:
            continue
        # Warm-up trades still control exposure at the first test boundary.
        free = max(i + bt.TRADE_COOLDOWN, _settle(t, rows, times, exits))
        if i >= start:
            trades.append(t)
    return trades, {"candidates": seen, "vetoes": dict(vetoes), "resized": resized}


def _paired_exits(reference, tape, rows, times, exits):
    """Counterfactual only: holding entries fixed can produce overlapping positions."""
    deltas, base = [], []
    for t in wf.realized(reference):
        other = copy.copy(tape[t.bar_idx])
        _settle(other, rows, times, exits)
        if other.exit_reason == "End of data":
            continue
        base.append(t.rr_achieved)
        deltas.append(other.rr_achieved - t.rr_achieved)
    return {"n": len(base), "excluded": len(reference) - len(base),
            "baseline_net_r": round(math.fsum(base), 4),
            "delta_r": round(math.fsum(deltas), 4),
            "improved": sum(d > 1e-9 for d in deltas),
            "worsened": sum(d < -1e-9 for d in deltas)}


def _score(trades, budget):
    closed = wf.realized(trades)
    equity = peak = drawdown = 0.
    for t in closed:
        equity += t.total_pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    plans = [t.planned_loss_usd for t in closed if t.planned_loss_usd is not None]
    return {
        **wf.score(trades),
        "wins": sum(t.rr_achieved > 0 for t in closed),
        "losses": sum(t.rr_achieved < 0 for t in closed),
        "max_drawdown_usd": round(drawdown, 2),
        "max_planned_loss_usd": max(plans, default=None),
        "losses_over_budget": sum(t.total_pnl < -budget - 1e-8 for t in closed),
        # Scale-free diagnostic, NOT the cash return of the stepped position.
        "usd_if_one_r_equals_budget": round(math.fsum(t.rr_achieved for t in closed) * budget, 2),
        "by_side": {side: wf.score([t for t in closed if t.side == side]) for side in ("BUY", "SELL")},
    }


def compare(bars, tape, first_day, folds=5, risk_usd=20., lot_step=DEFAULT_LOT_STEP):
    import backtest as bt

    starts = wf.fold_starts(bars.index, first_day, folds)
    if starts[0] <= bt.WARMUP_BARS:
        raise ValueError("Insufficient history before the test start")
    _validate(bars, tape)
    budget = EntryControls("baseline", risk_usd, lot_step)
    if budget.risk_usd is None:
        raise ValueError("The comparison requires a dollar budget")
    policies = ("baseline", "long_only", "strict_sell")
    arms = {name: EntryControls(name) for name in policies}
    arms.update({name + "_budget": EntryControls(name, budget.risk_usd, budget.lot_step)
                 for name in policies})
    arms.update({name: EntryControls() for name in EXIT_TESTS})
    rows = bars[["High", "Low", "Close", "ATR", "Open"]].to_numpy(dtype=float)
    times = bars.index
    ordered = [tape[i] for i in sorted(tape)]
    bounds = list(zip(starts, starts[1:] + [len(bars)]))
    windows = [{"first": str(times[a]), "last": str(times[b-1]), "test": {}} for a, b in bounds]
    results, paired = {}, {}
    for name, controls in arms.items():
        exits = EXIT_TESTS.get(name, {})
        trades, decisions = _portfolio(ordered, rows, times, starts[0], controls, exits)
        if name == "baseline":
            reference = trades
            original = {t.bar_idx for t in reference}
        if exits:
            paired[name] = _paired_exits(reference, tape, rows, times, exits)
        for (a, b), window in zip(bounds, windows):
            window["test"][name] = wf.score([t for t in trades if a <= t.bar_idx < b])
        closed = wf.realized(trades)
        results[name] = {
            **_score(trades, budget.risk_usd), **decisions,
            "new_entries_vs_baseline": sum(t.bar_idx not in original for t in closed),
            "trades": [{**t.to_dict(), "bar_idx": t.bar_idx, "rr": t.rr_achieved,
                        "pnl": t.total_pnl, "tp1_hit": t.tp1_hit, "tp2_hit": t.tp2_hit}
                       for t in closed],
        }
    return {
        "inputs": {"first": str(times[0]), "last": str(times[-1]), "bars": len(bars),
                   "first_test": str(times[starts[0]]), "test_bars": len(bars)-starts[0],
                   "raw_candidates": len(ordered), "risk_usd": budget.risk_usd,
                   "lot_step": budget.lot_step, "max_sell_extension_atr": MAX_SELL_EXTENSION_ATR,
                   "exit_model": "hybrid", "exit_tests": EXIT_TESTS, "daily_mode": bt.daily_mode(),
                   "broker_utc_offset": bt.BROKER_UTC_OFFSET_HOURS, "max_concurrent": bt.BT_MAX_CONCURRENT,
                   "cooldown_bars": bt.TRADE_COOLDOWN, "slippage_per_side": bt.SLIPPAGE_TICKS,
                   "trail_atr": bt.TRAIL_STOP_ATR, "trail_profit_atr": bt.TRAIL_PROFIT_ATR},
        "folds": windows, "strategies": results, "same_entry_diagnostics": paired,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, help="One venue, UTC M30 candle starts")
    parser.add_argument("--start", required=True, type=date.fromisoformat, help="First scored day")
    parser.add_argument("--through", type=date.fromisoformat, help="Last complete UTC day, inclusive")
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--risk-usd", type=float, default=20.)
    parser.add_argument("--lot-step", type=float, default=DEFAULT_LOT_STEP)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    wf.configure_study("hybrid")
    os.environ.update(BROKER_UTC_OFFSET_HOURS="-3", TRAIL_STOP_ATR="1.5", TRAIL_PROFIT_ATR="2")
    sys.modules["tvDatafeed"] = None  # offline CLI must not open a TradingView session
    with redirect_stdout(sys.stderr):
        import backtest as bt

        try:
            EntryControls("baseline", args.risk_usd, args.lot_step)
            bars, daily = wf.load_csv(args.csv)
            today = pd.Timestamp.now(tz="UTC").date()
            if args.through and args.through >= today:
                raise ValueError("--through must be a completed UTC day")
            cutoff = args.through or (pd.Timestamp(today) - pd.Timedelta(days=1)).date()
            bars, daily = bars.loc[:str(cutoff)], daily.loc[:str(cutoff)]
            if wf.fold_starts(bars.index, args.start, args.folds)[0] <= bt.WARMUP_BARS:
                raise ValueError("Insufficient pre-test history")
            _validate(bars, {})
            bars = bt.add_indicators(bars.copy())
            tape = collect_candidates(bars, daily)
            result = compare(bars, tape, args.start, args.folds, args.risk_usd, args.lot_step)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    print(f"{result['inputs']['first_test']} → {result['inputs']['last']} | hybrid 基準，獨立單倉")
    for name, stats in result["strategies"].items():
        print(f"{name}: n={stats['n']} | {stats['net_r']:+.2f}R | US${stats['net_usd']:+.2f}"
              f" | 已平倉回撤 US${stats['max_drawdown_usd']:.2f} | 排除期末標價 {stats['marks_excluded']}")
    print("同一批入場嘅出場差異（可能重疊，唔係組合盈利）")
    for name, stats in result["same_entry_diagnostics"].items():
        print(f"{name}: n={stats['n']} | 相對 hybrid {stats['delta_r']:+.2f}R")


if __name__ == "__main__":
    main()
