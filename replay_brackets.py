#!/usr/bin/env python3
"""Offline M30 stop and target experiment. No policy selection, orders or ledger writes.

Replay each unfiltered signal source with the old bracket, just a local stop,
just structural targets and both changes. For each bracket, run a second book
requiring TP1 to pay at least one stopped loss after costs at the actual open.
"""

from collections import Counter
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
import math
from statistics import median
import sys
from typing import Optional

import replay_entries as replay
import walkforward_entry as wf
import xauusd_entry as entry
from xauusd_accounting import (CONTRACT_MULTIPLIER, PRICE_SCALE, SLIPPAGE_TICKS, EntryControls,
                               SetupPrices, price_units, quote_price)


VARIANTS = ("original", "stop", "target", "both")
LOOKBACK = 60
MAX_STOP_ATR = 3
ROUND_TRIP = 2 * price_units(SLIPPAGE_TICKS)  # integer mills per ounce


@dataclass(frozen=True)
class Structure:
    invalidation: float
    local_stop: float
    objective: float
    obstacle: Optional[float]
    room_tp1: float
    room_tp2: float


def _obstacle(path, level):
    """Signed mills: a larger value is favorable on either side.

    Require a high above its two left neighbours, two closed bars to
    confirm it and no higher wick since. Never include the signal candle.
    """
    later = max(path[-2:])
    nearest = None
    for k in range(len(path) - 3, 1, -1):
        high = path[k]
        if high >= later and high > max(level, path[k-1], path[k-2]):
            nearest = high if nearest is None else min(high, nearest)
        later = max(later, high)
    return nearest


def structure(bars, event):
    """Freeze the invalidation and available space independently at signal close."""
    j, sign = event.index, event.sign
    if j < LOOKBACK or not math.isfinite(event.atr) or event.atr <= 0:
        raise ValueError("Need 60 prior M30 bars and a positive finite signal ATR")
    adverse, favorable = (bars.Low, bars.High) if sign > 0 else (bars.High, bars.Low)
    pad = math.ceil(Decimal(str(event.atr)) * Decimal(str(entry.BUFFER_ATR)) * PRICE_SCALE)
    extreme = min(sign * price_units(v) for v in adverse.iloc[j-1:j+1])
    floor = price_units(entry.stop_floor(event.atr))
    stop = min(extreme - pad, sign * price_units(event.close) - floor)

    level = sign * price_units(event.level)
    if isinstance(event, entry.Reclaim):
        objective = sign * price_units(event.upper if sign > 0 else event.lower)
    else:
        objective = level + price_units(event.upper) - price_units(event.lower)
    obstacle = _obstacle([sign * price_units(v) for v in favorable.iloc[j-LOOKBACK:j]], level)
    cap = min(objective, obstacle) if obstacle is not None else objective
    tp2 = cap - pad
    # Measure from the trigger, not the chase price. Round towards the trigger.
    tp1 = level + (tp2 - level) * 618 // 1000

    def price(units):
        return sign * units / PRICE_SCALE

    return Structure(price(extreme), price(stop), price(objective),
                     price(obstacle) if obstacle is not None else None, price(tp1), price(tp2))


def economics(side, quote, stop, tp1, tp2):
    """At the pre-slippage quote, compare net reward with a normal, non-gap stop.

    TP1 and TP2 are each one third. The BE scenarios assume the remaining
    size exits at the slipped entry, not at a second costed stop.
    """
    p = SetupPrices.at(side, quote, stop, tp1, tp2)
    if not p.structural:
        raise ValueError("Expected ordered targets and a positive signed stop distance")
    sign = 1 if side == "BUY" else -1
    q, a, b = map(price_units, (p.entry, p.tp1, p.tp2))
    risk = price_units(p.risk) + ROUND_TRIP
    gain = sign * (a - q) - ROUND_TRIP
    gain2 = sign * (b - q) - ROUND_TRIP
    margin = gain - risk
    return {
        "rr_tp1": p.rr1, "rr_tp1_net": p.net_rr1, "rr_tp2_net": gain2 / risk,
        "loss_per_oz": risk / PRICE_SCALE, "gain_per_oz": gain / PRICE_SCALE,
        "margin_per_oz": margin / PRICE_SCALE, "net_pass": margin >= 0,
        "stress_pass": margin >= 2 * price_units(replay.EXTRA_COST),
        "tp1_then_be": gain / (3 * risk), "tp2_then_be": (gain + gain2) / (3 * risk),
    }


def _proposal(history, event, source, variant, native, levels):
    """Change one leg without rebasing the other leg. All normal gates still apply."""
    import analyze_v3 as av

    local = variant in ("stop", "both")
    room = variant in ("target", "both")
    stop, targets = native
    if local:
        stop = levels.local_stop
    if room:
        targets = {**targets, "tp1": levels.room_tp1, "tp2": levels.room_tp2,
                   "fib_tp": levels.room_tp1, "tp2_fib": levels.room_tp2}
    p = SetupPrices.at(event.order, event.close, stop, targets["tp1"], targets["tp2"])
    # Reject excessive risk, never clip the stop back inside the invalidation.
    maximum = math.floor(Decimal(str(event.atr)) * MAX_STOP_ATR * PRICE_SCALE)
    if local and price_units(p.risk) > maximum:
        return p, None, "signal_stop_too_wide"
    if room:
        extreme = (history.bars.High if event.sign > 0 else history.bars.Low).iat[event.index]
        if event.sign * (p.tp1 - quote_price(extreme)) <= 0:
            return p, None, "spent_target"
    if variant != "original":
        targets = {**targets, "quality": av._quality_from_rr(p.rr1, p.rr2)}
    trade, reason = replay.source_candidate(history, event, source, locked=(stop, targets))
    if trade is not None:
        if local and abs(price_units(trade.quoted_entry) - price_units(stop)) > maximum:
            return p, None, "open_stop_too_wide"
        if room:
            trade.tp1_method = "0.618 available room"
            trade.structure_target = levels.room_tp2
        elif local:
            trade.tp1_method = "frozen original TP1"
    return p, trade, reason


def _terms(trade):
    return economics(trade.side, trade.quoted_entry, trade.stop_price, trade.tp1_price, trade.tp2_price)


def _preview_row(bars, event, p, trade, reason, controls):
    """Show the economics of a veto too, without allowing the open to repair it."""
    row = {"stop": p.stop, "tp1": p.tp1, "tp2": p.tp2, "signal_rr_tp1": p.rr1}
    i = event.index + 1
    op = float(bars.Open.iat[i])
    if bars.index[i] - bars.index[i-1] == entry.BAR and math.isfinite(op) and op > 0:
        row["quote"] = quote_price(op)
        if SetupPrices.at(event.order, op, p.stop, p.tp1, p.tp2).structural:
            row.update(economics(event.order, op, p.stop, p.tp1, p.tp2))
    net_veto = "insufficient_net_tp1" if trade is not None and not row["net_pass"] else ""
    if trade is not None:
        reason = trade.prepare_entry(controls)
        if not reason:
            row.update(lots=trade.position_size, planned_loss_usd=trade.planned_loss_usd)
    row["status"] = reason or "eligible_before_exposure"
    row["net_status"] = net_veto or row["status"]
    return row


def observe(bars, daily, start, *, preview=False, controls=EntryControls()):
    """Run the signal gates before exposure, including pre-test opportunities."""
    replay._check_settings()
    history = entry.ClosedHistory(bars, daily)
    tapes = {(source, name): {} for source in entry.SOURCES for name in VARIANTS}
    vetoes = {key: Counter() for key in tapes}
    snapshot = {source: "no_signal" for source in entry.SOURCES}
    for source, event in replay.source_events(bars, preview=preview):
        i = event.index + 1
        levels = structure(bars, event)
        native = replay.bracket(event)
        if preview:
            snapshot[source] = {
                "signal_bar": str(bars.index[event.index]), "side": event.order, "level": event.level,
                "signal_close": event.close, "atr": event.atr, "structure": asdict(levels), "brackets": {}}
        for variant in VARIANTS:
            p, trade, reason = _proposal(history, event, source, variant, native, levels)
            if preview:
                snapshot[source]["brackets"][variant] = _preview_row(bars, event, p, trade, reason, controls)
            elif trade is not None:
                tapes[source, variant][i] = trade, event
            elif i >= start:
                vetoes[source, variant][reason] += 1
    if preview:
        return {"as_of_open": str(bars.index[-1]), "shadow_only": True, "exit_model": "hybrid",
                "signals": snapshot}
    return tapes, vetoes


def _stats(bars, tape, terms, trades, blocked, vetoes, start, details):
    closed = wf.realized(trades)
    samples = [terms[t.bar_idx] for t in closed]
    planned = [t.total_pnl / (item["loss_per_oz"] * CONTRACT_MULTIPLIER * t.position_size)
               for t, item in zip(closed, samples)]
    eligible = sum(i >= start for i in tape)
    stats = {
        **wf.score(trades), **replay.settlement_stats(closed),
        "signals": eligible + sum(vetoes.values()), "signal_vetoes": dict(vetoes),
        "eligible": eligible, "portfolio_vetoes": blocked, "fills": len(trades),
        "eligible_net_pass": sum(terms[i]["net_pass"] for i in tape if i >= start),
        "net_pass": sum(x["net_pass"] for x in samples),
        "stress_pass": sum(x["stress_pass"] for x in samples),
        "wins": sum(t.rr_achieved > 0 for t in closed),
        "stopped_before_tp1": sum(not t.tp1_hit and t.exit_reason == "Stop loss" for t in closed),
        "median_stop_atr": median((x["loss_per_oz"] - 2 * SLIPPAGE_TICKS) / t.atr
                                  for x, t in zip(samples, closed)) if closed else None,
        "median_net_tp1": median(x["rr_tp1_net"] for x in samples) if closed else None,
        "median_tp1_then_be": median(x["tp1_then_be"] for x in samples) if closed else None,
        "mean_planned_r": math.fsum(planned) / len(planned) if planned else None,
        "by_side": {s: wf.score([t for t in closed if t.side == s]) for s in ("BUY", "SELL")},
    }
    if details:
        stats["trades"] = []
        for t, risk_return, item in zip(closed, planned, samples):
            event = tape[t.bar_idx][1]
            row = replay._record(bars, t, event)
            row.update(**item, signal_close=event.close, planned_r=risk_return,
                       structure=asdict(structure(bars, event)))
            stats["trades"].append(row)
    return stats


def _difference(base, alternative):
    """Different stops change the R denominator. Also reconcile the cash result."""
    matched = base.keys() & alternative.keys()
    added = alternative.keys() - base.keys()
    removed = base.keys() - alternative.keys()
    result = {"matched": len(matched), "added": len(added), "removed": len(removed)}
    for unit, field in (("r", "rr_achieved"), ("usd", "total_pnl")):
        common = math.fsum(getattr(alternative[i], field) - getattr(base[i], field) for i in matched)
        extra = math.fsum(getattr(alternative[i], field) for i in added)
        missed = math.fsum(getattr(base[i], field) for i in removed)
        result.update({f"matched_delta_{unit}": common, f"added_{unit}": extra,
                       f"removed_{unit}": missed, f"delta_{unit}": common + extra - missed})
    return result


def study(bars, daily, first_day, folds=5, *, controls=EntryControls(), details=True):
    """Fixed portfolios; roll exposure through warmup and all date boundaries."""
    import backtest as bt

    starts = replay.study_starts(bars, daily, first_day, folds, sources=True)
    start = starts[0]
    tapes, vetoes = observe(bars, daily, start)
    spans = list(zip(starts, starts[1:] + [len(bars)]))
    windows = [{"first": str(bars.index[a]), "last": str(bars.index[b-1]), "test": {}} for a, b in spans]
    results = {}
    for source in entry.SOURCES:
        settled = {}
        for variant in VARIANTS:
            gross = tapes[source, variant]
            terms = {i: _terms(t) for i, (t, _) in gross.items()}
            net = {i: pair for i, pair in gross.items() if terms[i]["net_pass"]}
            for arm, tape in ((variant, gross), (variant + "_net", net)):
                key = f"{source}.{arm}"
                refused = vetoes[source, variant].copy()
                excluded = sum(i >= start and i not in tape for i in gross)
                if excluded:
                    refused["insufficient_net_tp1"] = excluded
                trades, blocked = replay.portfolio(bars, tape, start, controls)
                stats = _stats(bars, tape, terms, trades, blocked, refused, start, details)
                settled[arm] = {t.bar_idx: t for t in wf.realized(trades)}
                if arm != "original":
                    stats["vs_original"] = _difference(settled["original"], settled[arm])
                if arm != variant:
                    stats["vs_gross"] = _difference(settled[variant], settled[arm])
                results[key] = stats
                for w, (a, b) in zip(windows, spans):
                    w["test"][key] = wf.score([t for t in trades if a <= t.bar_idx < b])
    return {
        "inputs": {"first": str(bars.index[0]), "first_test": str(bars.index[start]),
                   "last": str(bars.index[-1]), "test_bars": len(bars) - start, "exit_model": "hybrid",
                   "entry_controls": controls.metadata(), "max_concurrent": bt.BT_MAX_CONCURRENT,
                   "cooldown_bars": bt.TRADE_COOLDOWN, "broker_utc_offset": bt.BROKER_UTC_OFFSET_HOURS,
                   "slippage_per_side": SLIPPAGE_TICKS, "extra_cost": replay.EXTRA_COST,
                   "buffer_atr": entry.BUFFER_ATR, "stop_floor_atr": entry.STOP_FLOOR_ATR,
                   "local_stop_max_atr": MAX_STOP_ATR, "obstacle_bars": LOOKBACK,
                   "range_bars": entry.RANGE_BARS, "min_net_tp1_at_open": 1},
        "strategies": results, "folds": windows}


def main():
    parser = replay.cli_parser(__doc__)
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        try:
            bars, daily, controls = replay.cli_inputs(args)
            if args.preview:
                result = observe(bars, daily, len(bars) - 1, preview=True, controls=controls)
            else:
                result = study(bars, daily, args.start, args.folds, controls=controls, details=args.json)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.json or args.preview:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    print(f"{result['inputs']['first_test']} → {result['inputs']['last']} | hybrid | _net：開市淨 TP1 ≥ 1:1")
    for name, s in result["strategies"].items():
        print(f"{name}: 淨比達標 {s['eligible_net_pass']}/{s['eligible']} 個合資格訊號", end=" | ")
        if s["n"]:
            print(f"平倉 {s['n']} 筆 | 淨比中位 {s['median_net_tp1']:.3f} | TP1 {s['tp1_hits']} 筆"
                  f" | 淨 {s['net_r']:+.2f}R | 加費 {s['stress_r']:+.2f}R | 回撤 {s['max_drawdown_r']:.2f}R")
        else:
            print(f"無已平倉交易 | 期末標價剔除 {s['marks_excluded']}")


if __name__ == "__main__":
    main()
