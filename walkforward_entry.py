#!/usr/bin/env python3
"""Expanding-window entry study. No ledger access, push changes or auto-deployment.

Run this as a separate process. Pick --oos-start BEFORE inspecting the test days.
Each policy replays the same bar engine, including its own cooldown and exposure.
"""

import argparse
import json
import math
import os
import sys
from bisect import bisect_right
from contextlib import redirect_stdout
from datetime import date

import numpy as np
import pandas as pd

from xauusd_accounting import EntryControls
from xauusd_diagnostics import ER_PERIOD, TREND_THRESHOLD, format_breakdown


POLICIES = ("baseline", "trend", "no_chase")
MIN_TRAIN_TRADES = 30
MAX_EXTENSION_ATR = 0.5
HORIZONS = (1, 3, 6)


def accepts(policy, trade):
    """Only the selected signal's pre-execution features are available here."""
    if policy == "baseline":
        return True
    if policy == "trend":
        return (trade.side, trade.market_regime) in (("BUY", "UPTREND"), ("SELL", "DOWNTREND"))
    if policy == "no_chase":
        distance = trade.breakout_distance_atr
        return distance is not None and math.isfinite(distance) and distance <= MAX_EXTENSION_ATR
    raise ValueError(f"Unknown entry policy: {policy}")


def _validate_times(index):
    if index.empty or not index.is_monotonic_increasing or not index.is_unique or index.hasnans:
        raise ValueError("Bar times must be unique, increasing and readable")


def fold_starts(index, first_test_day, folds):
    """Split distinct trading dates, never trades, into disjoint test windows."""
    _validate_times(index)
    days = {}
    for i, stamp in enumerate(index):
        if stamp.date() >= first_test_day:
            days.setdefault(stamp.date(), i)
    starts = list(days.values())
    if folds < 1 or len(starts) < folds or starts[0] == 0:
        raise ValueError("Need history before --oos-start and at least one test date per fold")
    return [starts[i * len(starts) // folds] for i in range(folds)]


def realized(trades):
    return [t for t in trades if t.closed and t.exit_reason != "End of data"]


def score(trades):
    """Closed-trade drawdown; the engine returns trades in settlement order."""
    settled = realized(trades)
    equity = peak = dd = 0.
    for t in settled:
        equity += t.rr_achieved
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    n = len(settled)
    return {"n": n, "marks_excluded": len(trades) - n,
            "net_r": round(equity, 4), "expectancy_r": round(equity / n, 4) if n else None,
            "max_drawdown_r": round(dd, 4),
            "net_usd": round(math.fsum(t.total_pnl for t in settled), 2)}


def fit_before(runs, cutoff):
    """Rank by net R over the same past period, never by the next fold's results."""
    train = {}
    for name in POLICIES:
        # An entry before the cutoff does NOT imply its outcome was known then.
        past = [t for t in realized(runs[name]) if t.entry_date < cutoff and t.exit_date < cutoff]
        train[name] = score(past)
    base = train["baseline"]
    eligible = [name for name in POLICIES[1:]
                if train[name]["n"] >= MIN_TRAIN_TRADES and base["n"] >= MIN_TRAIN_TRADES]
    if not eligible:
        return "baseline", "insufficient_training", train
    best = max(eligible, key=lambda name: train[name]["net_r"])
    if train[best]["net_r"] <= max(0, base["net_r"]):
        return "baseline", "no_positive_improvement", train
    return best, "positive_training_improvement", train


def forward_returns(trades, closes, exit_slippage, commission, multiplier):
    """Post-run direction check, deliberately ignoring stops/TPs.

    The simulated entry already paid one side of the spread. Measure an
    adverse exit at each later close, without inventing missing future bars.
    These labels are never passed to the entry filter or the training step.
    """
    out = {}
    for h in HORIZONS:
        rs = []
        for t in trades:
            end = t.bar_idx + h
            if end >= len(closes):
                continue
            change = (float(closes[end]) - t.entry_price) * (1 if t.side == "BUY" else -1)
            cost = exit_slippage + commission / (t.position_size * multiplier)
            rs.append((change - cost) / abs(t.entry_price - t.stop_price))
        out[str(h)] = {"n": len(rs), "expectancy_r": round(math.fsum(rs) / len(rs), 4) if rs else None}
    return out


def configure_study(exit_model):
    """CLI processes only, before importing the engine. Keep the baseline uncapped."""
    for name in ("XAUUSD_ENTRY_POLICY", "XAUUSD_RISK_USD", "XAUUSD_LOT_STEP"):
        os.environ.pop(name, None)
    os.environ.update(BT_DAILY_MODE="partial", BT_PAPER_INPUTS="1", BT_MAX_CONCURRENT="1",
                      LIMIT_MODE_PUSH="0", BT_REQUIRE_TREND="0", BT_DELAY_TRAIL="0",
                      EXIT_MODEL=exit_model)


def check_study_settings():
    import backtest as bt

    if (bt.daily_mode() != "partial" or not bt.BT_PAPER_INPUTS or bt.BT_MAX_CONCURRENT != 1
            or bt.BT_REQUIRE_TREND or bt.BT_DELAY_TRAIL or os.environ.get("LIMIT_MODE_PUSH") == "1"
            or EntryControls.from_env().metadata() is not None):
        raise ValueError("Use the study CLI for isolated partial-daily, market-only controls")


def study(bars, daily, first_test_day, folds=3):
    import backtest as bt

    check_study_settings()
    starts = fold_starts(bars.index, first_test_day, folds)
    if starts[0] <= bt.WARMUP_BARS:
        raise ValueError("Too little pre-test history for indicator warmup")
    seen, vetoes = {}, {}

    def replay(name, schedule):
        seen[name] = vetoes[name] = 0
        initial_policy = name if name in POLICIES else "baseline"

        def gate(t):
            if t.limit_order:
                raise ValueError("Breakout study cannot trade pending orders")
            fold = bisect_right(starts, t.bar_idx) - 1
            policy = schedule[fold] if fold >= 0 else initial_policy
            allowed = accepts(policy, t)
            if fold >= 0:
                seen[name] += 1
                vetoes[name] += int(not allowed)
            return allowed

        return bt.run_backtest(bars, daily, entry_filter=gate, strict=True)

    # The fixed streams are causal. Only their prefix of already-settled
    # outcomes can be used at each boundary. No post-hoc pruning of trades.
    runs = {name: replay(name, [name] * folds) for name in POLICIES}
    selections = [fit_before(runs, bars.index[i]) for i in starts]
    schedule = [selection[0] for selection in selections]
    if all(p == "baseline" for p in schedule):
        runs["walk_forward"] = runs["baseline"]
        seen["walk_forward"], vetoes["walk_forward"] = seen["baseline"], 0
    else:
        # A single continuous replay: crossing a fold never closes an existing
        # position, resets cooldown, or copies positions from a different run.
        runs["walk_forward"] = replay("walk_forward", schedule)

    windows = []
    for start, end, (selected, reason, train) in zip(starts, starts[1:] + [len(bars)], selections):
        windows.append({
            "first": str(bars.index[start]), "last": str(bars.index[end - 1]),
            "selected": selected, "reason": reason, "train": train,
            "test": {name: score([t for t in trades if start <= t.bar_idx < end])
                     for name, trades in runs.items()},
        })

    test = {}
    for name, trades in runs.items():
        entries = [t for t in trades if t.bar_idx >= starts[0]]
        test[name] = {
            **score(entries), "candidates": seen[name], "vetoed": vetoes[name],
            "entry_diagnostics": bt.realized_entry_stats(entries),
            "forward_r": forward_returns(entries, bars.Close.to_numpy(), bt.SLIPPAGE_TICKS,
                                         bt.COMMISSION_PER_TRADE, bt.CONTRACT_MULTIPLIER),
            "trades": [t.to_dict() for t in entries],
        }
    return {
        "inputs": {"first": str(bars.index[0]), "last": str(bars.index[-1]), "bars": len(bars),
                   "first_test": str(bars.index[starts[0]]), "daily_mode": bt.daily_mode(),
                   "paper_inputs": bt.BT_PAPER_INPUTS, "max_concurrent": bt.BT_MAX_CONCURRENT,
                   "broker_utc_offset": bt.BROKER_UTC_OFFSET_HOURS,
                   "exit_model": bt.exit_model_name(bt.MOMENTUM_HOLD_EXIT, bt.HYBRID_EXIT),
                   "slippage_per_side": bt.SLIPPAGE_TICKS, "commission": bt.COMMISSION_PER_TRADE,
                   "trail_atr": bt.TRAIL_STOP_ATR, "trail_profit_atr": bt.TRAIL_PROFIT_ATR,
                   "er_period": ER_PERIOD, "trend_threshold": TREND_THRESHOLD,
                   "max_extension_atr": MAX_EXTENSION_ATR, "min_train_trades": MIN_TRAIN_TRADES},
        "folds": windows, "out_of_sample": test,
    }


def load_csv(path):
    """One venue, UTC candle-start timestamps. Build its daily series locally."""
    df = pd.read_csv(path, usecols=["datetime", "Open", "High", "Low", "Close", "Volume"])
    df.index = pd.to_datetime(df.pop("datetime"), utc=True, errors="raise")
    _validate_times(df.index)
    gaps = df.index[1:] - df.index[:-1]
    step = gaps.min()
    if step not in (pd.Timedelta(minutes=30), pd.Timedelta(hours=1)) or ((gaps % step) != pd.Timedelta(0)).any():
        raise ValueError("Use M30 or H1 candle timestamps on a consistent grid")
    df = df.astype(float)
    if not np.isfinite(df.to_numpy()).all() or (
            (df.Low <= 0) | (df.Volume < 0) | (df.Low > df.Open) | (df.Low > df.Close)
            | (df.High < df.Open) | (df.High < df.Close)).any():
        raise ValueError("Expected finite OHLCV, positive prices, valid candle ranges and nonnegative volume")
    daily = df.resample("1D").agg({"Open": "first", "High": "max", "Low": "min",
                                   "Close": "last", "Volume": "sum"}).dropna(subset=["Close"])
    return df, daily


def print_study(result):
    meta = result["inputs"]
    print(f"{meta['source']} | {meta['first']} → {meta['last']} | {meta['exit_model']}, partial D1")
    print(f"訓練門檻：基準同候選各至少 {meta['min_train_trades']} 筆已平倉")
    for w in result["folds"]:
        counts = ", ".join(f"{name}={s['n']}" for name, s in w["train"].items())
        print(f"{w['first']} → {w['last']}: {w['selected']} ({w['reason']})"
              f" | 訓練 {counts} | 測試 {w['test']['walk_forward']['net_r']:+.2f}R")
    for name, stats in result["out_of_sample"].items():
        er = stats["expectancy_r"]
        mean = "—" if er is None else f"{er:+.3f}R"
        print(f"{name}: n={stats['n']} | {stats['net_r']:+.2f}R | 每筆 {mean}"
              f" | 回撤 {stats['max_drawdown_r']:.2f}R | 擋 {stats['vetoed']}/{stats['candidates']}"
              f" | 剔除期末標價 {stats['marks_excluded']}")
    base = result["out_of_sample"]["baseline"]
    print("\n基準入場（測試期）")
    print(format_breakdown(base["entry_diagnostics"]))
    print("不設止賺止損嘅方向對照（扣成本，唔係交易績效）")
    for h, row in base["forward_r"].items():
        mean = f"{row['expectancy_r']:+.4f}R" if row["n"] else "—"
        print(f"  +{h} bars: n={row['n']}  每筆 {mean}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--csv", help="UTC M30 or H1 CSV: datetime,Open,High,Low,Close,Volume")
    source.add_argument("--days", type=int, default=60, help="Yahoo GC=F: <=60 M30, <=730 H1")
    parser.add_argument("--oos-start", required=True, type=date.fromisoformat)
    parser.add_argument("--through", type=date.fromisoformat, help="Last complete date, inclusive")
    parser.add_argument("--folds", type=int, default=3)
    parser.add_argument("--exit-model", choices=("hybrid", "momentum-hold", "fixed-tp2"), default="hybrid")
    parser.add_argument("--json", action="store_true", help="Write structured results to stdout")
    args = parser.parse_args()
    if not 1 <= args.days <= 730:
        parser.error("Use intraday data (1–730 days)")
    configure_study(args.exit_model)
    with redirect_stdout(sys.stderr):
        import backtest as bt

        if args.csv:
            try:
                bars, daily = load_csv(args.csv)
            except (ValueError, OSError) as exc:
                parser.error(str(exc))
            label = f"CSV: {os.path.basename(args.csv)} (UTC)"
        else:
            bars, daily = bt.fetch_backtest_data(args.days)
            label = f"Yahoo GC=F {bt._pick_interval(args.days)} (期貨，非 OANDA 現貨)"
        today = pd.Timestamp.now(tz=bars.index.tz or "UTC").date()
        if args.through and args.through >= today:
            parser.error("--through must be a completed day in the input timezone")
        bars = bars[bars.index.date <= args.through] if args.through else bars[bars.index.date < today]
        if len(bars) <= bt.WARMUP_BARS or daily is None or daily.empty:
            parser.error("Insufficient intraday or daily history")
        if args.csv:
            bars = bt.add_indicators(bars.copy())
        result = study(bars, daily, args.oos_start, args.folds)
        result["inputs"]["source"] = label
    if args.json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    else:
        print_study(result)


if __name__ == "__main__":
    main()
