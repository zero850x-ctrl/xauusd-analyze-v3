#!/usr/bin/env python3
"""Offline M30 signal shadow and replay. Only the existing hybrid exit is allowed.

Run as a separate process. No report, push list, broker connection or ledger writes.
The default compares two timings for one breakout. --sources compares three
independent signals with the same locked bracket recipe and next-open execution.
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
from itertools import chain

import numpy as np
import pandas as pd

import replay_controls as reference
import walkforward_entry as wf
import xauusd_entry as entry
from xauusd_accounting import (DEFAULT_LOT_STEP, ENTRY_POLICIES, SLIPPAGE_TICKS, EntryControls,
                               SetupPrices, price_text, quote_price)

EXTRA_COST = 0.30  # USD/oz, round trip, held-fill sensitivity only


def _check_settings():
    import analyze_v3 as av
    import backtest as bt

    wf.check_study_settings()
    if not (all(m.HYBRID_EXIT and m.MOMENTUM_HOLD_EXIT and m.BROKER_UTC_OFFSET_HOURS == -3
                and m.TRAIL_STOP_ATR == 1.5 and m.TRAIL_PROFIT_ATR == 2 for m in (av, bt))
            and av.SPIKE_ATR_MULT == 3 and bt.COMMISSION_PER_TRADE == 0
            and bt.SLIPPAGE_TICKS == SLIPPAGE_TICKS == .15):
        raise ValueError("Run the entry study in a fresh hybrid process with the original settings")


def bracket(event):
    """Use the native breakout stop, staged targets and report price precision once."""
    import analyze_v3 as av

    pattern = event.pattern
    stop, _, _, risk, _ = av._breakout_stop(
        event.order, pattern, event.close, event.atr, {"price": event.upper},
        {"price": event.lower}, event.close)
    targets = av._staged_targets(pattern, event.close, risk, event.order)
    prices = SetupPrices.at(event.order, event.close, stop, targets["tp1"], targets["tp2"])
    return prices.stop, {**targets, "tp1": prices.tp1, "tp2": prices.tp2}


def _candidate(history, event, model, i, stop, targets):
    """Only the opening price of i is observable. Signal time labels candle i-1."""
    import analyze_v3 as av
    import backtest as bt

    bars = history.bars
    stamp = bars.index[i]
    if stamp - bars.index[i - 1] != entry.BAR:
        return None, "gap"
    quote = float(bars.Open.iat[i])
    if not math.isfinite(quote) or quote <= 0:
        return None, "invalid_price"
    quote = quote_price(quote)
    tp1, tp2 = targets["tp1"], targets["tp2"]
    reason = entry.opening_veto(event, model, quote, stop, tp1, tp2)
    if reason:
        return None, reason
    # Reprice risk/quality at the executable quote; never move the bracket
    # to manufacture a better R:R. Keep the original TP method labels.
    prices = SetupPrices.at(event.order, quote, stop, tp1, tp2)
    if not prices.eligible:
        return None, "poor_rr"
    quality = av._quality_from_rr(prices.rr1, prices.rr2)
    windows = history.before(i)
    if windows is None:
        return None, "missing_context"
    m30, hourly, daily = windows
    d1, h1 = av.analyze_daily_trend(daily), av.analyze_h1_trend(hourly)
    pattern = event.pattern
    setup = av._make_setup(
        pattern["direction"], pattern, d1, h1, "", already_broken=True, quality=quality,
        entry_mode=model if model in entry.RECLAIMS else "breakout",
        entry_zone=f"${price_text(quote)}", entry_trigger=f"已確認 {model}",
        add_position="-", stop_loss=stop, stop_rationale="M30 訊號收市時鎖定",
        targets={**targets, "rr1": prices.rr1, "rr2": prices.rr2}, entry_price=quote)
    setup.update(breakout_level=event.level, breakout_distance_atr=event.distance(quote))
    av._inject_kline_scores([setup], av.detect_candlestick_patterns(m30, lookback=12),
                            av.detect_candlestick_patterns(daily, lookback=8), len(m30) - 1, len(daily) - 1)
    # The shared spike gate discards the last (forming) observation.
    av._inject_push_metadata(
        [setup], d1, h1, current_price=quote, atr=event.atr, closes=np.r_[m30.Close.to_numpy(), quote],
        bar_time=stamp, time_quality_override=av._time_quality_for_hour(av._broker_hour(stamp))[0],
        defer_entry_controls=True)
    trades = bt.setups_to_trades([setup], quote, event.atr, i, stamp, d1, h1)
    if not trades:
        if setup["counter_trend_severity"] != "ALIGNED":
            return None, "counter_trend"
        if not setup["kline_confirmed"]:
            return None, "kline"
        if setup["time_quality"] == "danger":
            return None, "danger_hour"
        if setup["post_spike_blocked"]:
            return None, "post_spike"
        return None, "setup_veto"
    trade, = trades
    trade.signal_date = bars.index[i - 1]
    return trade, ""


def observe(bars, daily, start, *, preview=False, controls=EntryControls()):
    """Collect all opportunities BEFORE exposure. A preview describes just the last open."""
    import backtest as bt

    _check_settings()
    history = entry.ClosedHistory(bars, daily)
    tapes = {name: {} for name in entry.MODELS}
    vetoes = {name: Counter() for name in entry.MODELS}
    watches = Counter()
    snapshot = {"as_of_open": str(bars.index[-1]), "shadow_only": True, "exit_model": "hybrid",
                "signals": {name: "no_break" for name in entry.MODELS}}
    for event in entry.range_breaks(bars, latest=preview):
        if event.index < bt.WARMUP_BARS:
            continue
        stop, targets = bracket(event)
        if preview:
            snapshot.update(breakout_bar=str(bars.index[event.index]), level=event.level, side=event.order,
                            atr=event.atr, stop=stop, tp1=targets["tp1"], tp2=targets["tp2"])
        for model in entry.MODELS:
            confirm = event.index
            if model == "first_retest":
                confirm, state = entry.first_retest(bars, event, stop, targets["tp1"])
                if event.index + 1 >= start:
                    watches[state] += 1
                if confirm is None:
                    if preview:
                        snapshot["signals"][model] = state
                    continue
            i = confirm + 1
            if preview and i != len(bars) - 1:
                snapshot["signals"][model] = "consumed"
                continue
            trade, reason = _candidate(history, event, model, i, stop, targets)
            if preview:
                reason = reason or trade.prepare_entry(controls)
                snapshot["signals"][model] = reason or {
                    "status": "eligible_before_exposure", "quote": trade.quoted_entry,
                    "signal_bar": str(trade.signal_date), "lots": trade.position_size,
                    "planned_loss_usd": trade.planned_loss_usd}
            elif trade is not None:
                tapes[model][i] = trade, event
            elif i >= start:
                vetoes[model][reason] += 1
    if preview:
        return snapshot
    return tapes, vetoes, dict(watches)


def source_events(bars, *, preview=False):
    """Same unfiltered events for every study, including events during exposure."""
    import backtest as bt

    events = chain(entry.range_breaks(bars, latest=preview), entry.reclaims(bars, latest=preview))
    for event in events:
        if event.index < bt.WARMUP_BARS or (preview and event.index != len(bars) - 2):
            continue
        yield event.source if isinstance(event, entry.Reclaim) else "fresh", event


def source_candidate(history, event, name, *, locked=None):
    """The next open may invalidate an order, never repair a bad signal."""
    stop, targets = bracket(event) if locked is None else locked
    original = SetupPrices.at(event.order, event.close, stop, targets["tp1"], targets["tp2"])
    if not original.eligible or targets["quality"] == "POOR_RR":
        return None, "signal_rr"
    if original.risk < entry.stop_floor(event.atr):
        return None, "signal_stop_too_close"
    extreme = history.bars.Low if event.sign > 0 else history.bars.High
    if not event.sign * (extreme.iat[event.index] - stop) > 0:
        return None, "stop_inside_signal"
    trade, reason = _candidate(history, event, name, event.index + 1, stop, targets)
    if trade is not None:
        # The open may improve R:R. Describe the frozen target, not a new 1R from the fill.
        trade.tp1_method = "signal 1R" if original.tp1 == quote_price(targets["rr_tp"]) else "0.618 Fib"
    return trade, reason


def observe_sources(bars, daily, start, *, preview=False, controls=EntryControls()):
    """All three sources use the same range, pre-flight, gates and execution clock."""
    _check_settings()
    history = entry.ClosedHistory(bars, daily)
    raw = {name: {} for name in entry.SOURCES}
    tapes = {name: {} for name in entry.SOURCES}
    vetoes = {name: Counter() for name in entry.SOURCES}
    snapshot = {"as_of_open": str(bars.index[-1]), "shadow_only": True, "exit_model": "hybrid",
                "signals": {name: "no_signal" for name in entry.SOURCES}}
    for name, event in source_events(bars, preview=preview):
        j, i = event.index, event.index + 1
        if i >= start:
            raw[name][i] = event
        trade, reason = source_candidate(history, event, name)
        if preview:
            reason = reason or trade.prepare_entry(controls)
            snapshot["signals"][name] = reason or {
                "status": "eligible_before_exposure", "side": event.order, "signal_bar": str(bars.index[j]),
                "level": event.level, "atr": event.atr, "quote": trade.quoted_entry, "stop": trade.stop_price,
                "tp1": trade.tp1_price, "tp2": trade.tp2_price,
                "lots": trade.position_size, "planned_loss_usd": trade.planned_loss_usd}
        elif trade is not None:
            tapes[name][i] = trade, event
        elif i >= start:
            vetoes[name][reason] += 1
    if preview:
        return snapshot
    return tapes, vetoes, raw


def legacy_openings(bars, tape, start):
    """Timing control only. Preserve the old signal, gates, size tier and bracket."""
    import backtest as bt

    shifted, vetoes = {}, Counter()
    for j, old in tape.items():
        i = j + 1
        if i == len(bars):
            continue
        quote = float(bars.Open.iat[i])
        sign = 1 if old.side == "BUY" else -1
        if bars.index[i] - bars.index[j] != entry.BAR:
            reason = "gap"
        elif sign * (quote - old.stop_price) <= 0 or sign * (old.tp1_price - quote) <= bt.SLIPPAGE_TICKS:
            reason = "outside_bracket"
        else:
            trade = copy.copy(old)
            trade.bar_idx, trade.entry_date = i, bars.index[i]
            trade.quoted_entry, trade.entry_price = quote, quote + sign * bt.SLIPPAGE_TICKS
            if trade.breakout_distance_atr is not None:
                trade.breakout_distance_atr += sign * (quote - float(bars.Close.iat[j])) / trade.atr
            shifted[i] = trade, None
            continue
        if i >= start:
            vetoes[reason] += 1
    return shifted, vetoes


def portfolio(bars, tape, start, controls):
    """At each OPEN, check exposure first. Then process that candle's range once."""
    import backtest as bt

    settled, blocked = [], Counter()
    live, last = None, -bt.TRADE_COOLDOWN
    rows = bars[["High", "Low", "Close", "ATR", "Open"]].to_numpy(dtype=float)
    for i in range(bt.WARMUP_BARS, len(rows)):
        if i in tape:
            if live is not None:
                reason = "open_position"
            elif i - last < bt.TRADE_COOLDOWN:
                reason = "cooldown"
            else:
                order = copy.copy(tape[i][0])
                reason = order.prepare_entry(controls)
                if not reason:
                    live, last = order, i
            if reason and i >= start:
                blocked[reason] += 1
        if live is not None and bt.simulate_trade_on_bar(live, *map(float, rows[i]), exit_date=bars.index[i]):
            if live.bar_idx >= start:
                settled.append(live)
            live = None
    if live is not None and live.bar_idx >= start:
        settled.extend(bt._mark_open_trades_at_data_end([live], float(rows[-1, 2]), bars.index[-1]))
    return settled, dict(blocked)


def _record(bars, trade, event):
    row = {**trade.to_dict(), "bar_idx": trade.bar_idx, "atr": trade.atr,
           "entry": trade.entry_price, "exit": trade.exit_price,
           "rr": trade.rr_achieved, "pnl": trade.total_pnl, "tp1_hit": trade.tp1_hit, "tp2_hit": trade.tp2_hit}
    if event is not None:
        row.update(breakout_bar=str(bars.index[event.index]), breakout_level=event.level,
                   wait_bars=trade.bar_idx - event.index - 1)
    return row


def _forward_atr(bars, events):
    """Post-run only. Count the entry candle as bar ONE for a fill at its open."""
    out = {}
    for h in wf.HORIZONS:
        moves, costs = [], []
        for i, event in events.items():
            j = i + h - 1
            if j >= len(bars) or bars.index[j] - bars.index[i-1] != h * entry.BAR:
                continue  # no signal-to-open gap or missing half-hours in the label
            move = event.sign * (quote_price(bars.Close.iat[j]) - quote_price(bars.Open.iat[i]))
            moves.append(move / event.atr)
            costs.append(2 * SLIPPAGE_TICKS / event.atr)
        n = len(moves)
        gross = math.fsum(moves)
        out[str(h)] = {"n": n, "gross": round(gross/n, 6) if n else None,
                       "net": round((gross - math.fsum(costs))/n, 6) if n else None}
    return out


def settlement_stats(closed):
    """Both sensitivities hold fills, exit paths and the engine's R denominator fixed."""
    net = math.fsum(t.rr_achieved for t in closed)
    unit_cost = math.fsum(1 / abs(t.entry_price - t.stop_price) for t in closed)
    cost = 2 * SLIPPAGE_TICKS * unit_cost
    return {
        "slippage_r": round(cost, 4) if closed else None,
        "before_cost_r": round(net + cost, 4) if closed else None,
        "stress_r": round(net - EXTRA_COST * unit_cost, 4) if closed else None,
        "tp1_hits": sum(t.tp1_hit for t in closed), "tp2_hits": sum(t.tp2_hit for t in closed),
    }


def _source_stats(bars, events, tape, trades, closed):
    """Separate signal direction from realized returns and fixed-fill fee sensitivity."""
    fills = {t.bar_idx: events[t.bar_idx] for t in trades}
    return {
        "signals": len(events), "eligible": sum(i in tape for i in events), "fills": len(trades),
        "forward_atr": {"raw": _forward_atr(bars, events), "filled": _forward_atr(bars, fills)},
        **settlement_stats(closed),
    }


def study_starts(bars, daily, first_day, folds, *, sources):
    import backtest as bt

    starts = wf.fold_starts(bars.index, first_day, folds)
    start = starts[0]
    if start <= bt.WARMUP_BARS or (daily.index < bars.index[start].normalize()).sum() < 30:
        raise ValueError("Keep at least 30 prior UTC trading dates for the completed D1 trend")
    if sources:
        atr = bars.ATR.iloc[bt.WARMUP_BARS:].to_numpy(dtype=float)
        if not (np.isfinite(atr) & (atr > 0)).all():
            raise ValueError("Expected positive finite M30 ATR after warmup")
    return starts


def study(bars, daily, first_day, folds=5, *, controls=EntryControls(), legacy=None, sources=False):
    """Fixed comparisons, never select a model. Count by entry date, including boundary exposure."""
    import backtest as bt

    starts = study_starts(bars, daily, first_day, folds, sources=sources)
    start = starts[0]
    if sources:
        if legacy is not None:
            raise ValueError("Use the same next-open timing for the source comparison")
        tapes, vetoes, raw = observe_sources(bars, daily, start)
    else:
        tapes, vetoes, watches = observe(bars, daily, start)
    streams = {}
    if legacy is not None:
        reference._validate(bars, legacy)
        rows = bars[["High", "Low", "Close", "ATR", "Open"]].to_numpy(dtype=float)
        trades, counts = reference._portfolio([legacy[i] for i in sorted(legacy)], rows, bars.index,
                                              start, controls, {})
        streams["legacy_close"] = trades, counts["vetoes"]
        tapes["legacy_open"], vetoes["legacy_open"] = legacy_openings(bars, legacy, start)
    for name, tape in tapes.items():
        streams[name] = portfolio(bars, tape, start, controls)
    windows = []
    for a, b in zip(starts, starts[1:] + [len(bars)]):
        windows.append({"first": str(bars.index[a]), "last": str(bars.index[b-1]),
                        "test": {k: wf.score([t for t in trades if a <= t.bar_idx < b])
                                 for k, (trades, _) in streams.items()}})
    results = {}
    for name, (trades, blocked) in streams.items():
        closed = wf.realized(trades)
        results[name] = {
            **wf.score(trades), "wins": sum(t.rr_achieved > 0 for t in closed),
            "by_side": {s: wf.score([t for t in closed if t.side == s]) for s in ("BUY", "SELL")},
            "signal_vetoes": dict(vetoes.get(name, {})), "portfolio_vetoes": blocked,
            "trades": [_record(bars, t, tapes[name][t.bar_idx][1] if name in tapes else None)
                       for t in closed]}
        if sources:
            results[name].update(_source_stats(bars, raw[name], tapes[name], trades, closed))
            for t, record in zip(closed, results[name]["trades"]):
                event = raw[name][t.bar_idx]
                p = SetupPrices.at(t.side, t.quoted_entry, t.stop_price, t.tp1_price, t.tp2_price)
                record.update(signal_close=event.close, prior_low=event.lower, prior_high=event.upper,
                              rr_tp1=p.rr1, rr_tp1_net=p.net_rr1)
    return {
        "inputs": {"first": str(bars.index[0]), "last": str(bars.index[-1]), "bars": len(bars),
                   "first_test": str(bars.index[start]), "test_bars": len(bars) - start,
                   "exit_model": "hybrid", "trail_atr": bt.TRAIL_STOP_ATR, "trail_profit_atr": bt.TRAIL_PROFIT_ATR,
                   "broker_utc_offset": bt.BROKER_UTC_OFFSET_HOURS, "slippage_per_side": bt.SLIPPAGE_TICKS,
                   "commission": bt.COMMISSION_PER_TRADE, "cooldown_bars": bt.TRADE_COOLDOWN,
                   "max_concurrent": bt.BT_MAX_CONCURRENT, "entry_controls": controls.metadata(),
                   "range_bars": entry.RANGE_BARS, "buffer_atr": entry.BUFFER_ATR,
                   "range_context": "completed UTC D1 and H1",
                   **({} if sources else {"wait_bars": entry.WAIT_BARS, "max_retest_atr": entry.MAX_RETEST_ATR})},
        **({"source_test": {"slow_bars": entry.SLOW_BARS, "quiet_bars": entry.WAIT_BARS,
                            "extra_cost_usd_oz": EXTRA_COST, "min_stop_atr": entry.STOP_FLOOR_ATR}}
           if sources else {"retest_watches_by_first_open": watches}),
        "folds": windows, "strategies": results}


def cli_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--csv", required=True, help="One venue, UTC M30 candle starts")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--start", type=date.fromisoformat, help="First scored UTC date")
    mode.add_argument("--preview", action="store_true", help="Shadow only: evaluate the last CSV open")
    parser.add_argument("--through", type=date.fromisoformat, help="Last complete UTC date, inclusive")
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--policy", choices=ENTRY_POLICIES, default="baseline")
    parser.add_argument("--risk-usd", type=float)
    parser.add_argument("--lot-step", type=float, default=DEFAULT_LOT_STEP)
    parser.add_argument("--json", action="store_true")
    return parser


def cli_inputs(args):
    """Standalone offline processes only. Pin all settings before importing the engine."""
    wf.configure_study("hybrid")
    os.environ.update(BROKER_UTC_OFFSET_HOURS="-3", TRAIL_STOP_ATR="1.5", TRAIL_PROFIT_ATR="2",
                      SPIKE_ATR_MULT="3")
    sys.modules["tvDatafeed"] = None
    import backtest as bt

    controls = EntryControls(args.policy, args.risk_usd, args.lot_step)
    bars, daily = wf.load_csv(args.csv)
    now = pd.Timestamp.now(tz="UTC")
    if args.through and args.through >= now.date():
        raise ValueError("--through must be a completed UTC day")
    if args.through or not args.preview:
        end = args.through or (now - pd.Timedelta(days=1)).date()
        bars, daily = bars.loc[:str(end)], daily.loc[:str(end)]
    if len(bars) <= bt.WARMUP_BARS or bars.index[-1] > now:
        raise ValueError("Insufficient history or a future candle")
    return bt.add_indicators(bars.copy()), daily, controls


def main():
    parser = cli_parser(__doc__)
    experiment = parser.add_mutually_exclusive_group()
    experiment.add_argument("--with-legacy", action="store_true", help="Also scan the old engine (slow)")
    experiment.add_argument("--sources", action="store_true", help="Compare fresh, sweep and MA reclaims")
    args = parser.parse_args()
    if args.preview and args.with_legacy:
        parser.error("--with-legacy requires --start")
    with redirect_stdout(sys.stderr):
        try:
            bars, daily, controls = cli_inputs(args)
            if args.preview:
                observe_fn = observe_sources if args.sources else observe
                result = observe_fn(bars, daily, len(bars) - 1, preview=True, controls=controls)
            else:
                legacy = reference.collect_candidates(bars, daily) if args.with_legacy else None
                result = study(bars, daily, args.start, args.folds, controls=controls,
                               legacy=legacy, sources=args.sources)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.json or args.preview:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    print(f"{result['inputs']['first_test']} → {result['inputs']['last']} | hybrid，獨立單倉")
    for name, stats in result["strategies"].items():
        mean = f"{stats['expectancy_r']:+.4f}R" if stats["n"] else "—"
        if not stats["n"]:
            print(f"{name}: 無已平倉交易 | 期末標價剔除 {stats['marks_excluded']}")
            continue
        stress = f" | 加費後 {stats['stress_r']:+.2f}R" if args.sources else ""
        print(f"{name}: n={stats['n']} | {stats['net_r']:+.2f}R | 每筆 {mean}"
              f" | 已平倉回撤 {stats['max_drawdown_r']:.2f}R{stress} | 期末標價剔除 {stats['marks_excluded']}")


if __name__ == "__main__":
    main()
