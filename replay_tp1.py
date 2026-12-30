#!/usr/bin/env python3
"""Offline TP1 first passage, partial exits and breakeven on locked R9 entries.

No policy selection or live settings. Use the hybrid bar engine for sequencing,
including the entry bar. Pair the same fills separately from single-slot books.
"""

from __future__ import annotations

import copy
import json
import math
import sys
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import TYPE_CHECKING

import replay_brackets as brackets
import replay_entries as replay
from replay_wait import close_failed_break
import walkforward_entry as wf
import xauusd_entry as entry
from xauusd_accounting import (CONTRACT_MULTIPLIER, PRICE_SCALE, SLIPPAGE_TICKS, EntryControls,
                               entry_fill, price_units, tighten_stop)

if TYPE_CHECKING:
    from backtest import Trade


# One change at a time. The two lot-grid books never upsize the initial order.
SPLITS = {"hybrid": (1, 1, 1), "half": (2, 1, 1), "front": (4, 1, 1), "all_tp1": (1, 0, 0)}
PROTECTION = ("close_be", "basket_be", "early_be", "trail_only")
RULES = (*SPLITS, "bank_one", *PROTECTION, "lot_thirds", "lot_bank_one")
# Used by replay_selection only. Keep the original eleven-book control unchanged.
TWO_STAGE = ("two", "two_early")
HORIZONS = (1, 3, 6, 12, 24, 100)
MIN_PAST = 30
PRIOR_WEIGHT = 20


def distance_atr(t):
    """TP1 travel required from the observable open, in signal ATRs."""
    return abs(price_units(t.tp1_price) - price_units(t.quoted_entry)) / PRICE_SCALE / t.atr


def lot_units(lots, step):
    """None for off-grid sizes. Do not increase or silently round a sized order."""
    n, extra = divmod(Decimal(str(lots)), Decimal(str(step)))
    return int(n) if n >= 1 and not extra else None


def two_stage_units(n):
    """Give an odd step to TP1. Both exits must be executable."""
    if n < 2:
        raise ValueError("Two-stage exit requires two tradable lot steps")
    return (n+1)//2, n//2, 0


def allocation(rule, lots, step, terms):
    """Relative integer quantities; loss and gain already include both fills."""
    if rule in SPLITS:
        return SPLITS[rule]
    if rule in PROTECTION:
        return SPLITS["hybrid"]
    loss, gain = map(price_units, (terms["loss_per_oz"], terms["gain_per_oz"]))
    if not 0 < loss <= gain:
        raise ValueError("Need net TP1 >= 1 at the opening quote")
    if rule == "bank_one":
        # Sell loss/gain of the position at TP1, split the balance equally.
        return 2 * loss, gain - loss, gain - loss
    if rule not in ("lot_thirds", "lot_bank_one", *TWO_STAGE):
        raise ValueError(f"Unknown exit rule: {rule}")
    n = lot_units(lots, step)
    if n is None:
        raise ValueError("Entry size must be a whole number of lot steps")
    if rule in TWO_STAGE:
        return two_stage_units(n)
    first = (n+2)//3 if rule == "lot_thirds" else (n*loss+gain-1)//gain
    return first, (n-first+1)//2, (n-first)//2


@dataclass
class Fill:
    trade: Trade
    weights: tuple[int, int, int]
    terms: dict
    first_bar: int | None = None  # age, entry candle = 1
    contested_stop: float | None = None
    be_exit: bool = False
    warning_bar: int | None = None  # first completed close back through the frozen level

    @property
    def marked(self):
        return self.trade.exit_reason == "End of data"

    @property
    def planned_r(self):
        t = self.trade
        return t.total_pnl / (self.terms["loss_per_oz"] * CONTRACT_MULTIPLIER * t.position_size)

    @property
    def stop_first_r(self):
        """A contested TP1/stop candle always closes the position either way."""
        t = self.trade
        if self.contested_stop is None or not t.tp1_hit:
            return t.rr_achieved
        sign = 1 if t.side == "BUY" else -1
        return sign * (self.contested_stop - t.entry_price) / abs(t.entry_price - t.stop_price)

    def on_grid(self, step):
        size, unit = Decimal(str(self.trade.position_size)), Decimal(str(step))
        return all(size * k % (unit * sum(self.weights)) == 0 for k in self.weights)


def _protect(fill, rule, close, sign, be):
    """Additional floors are decided at the close, only for the NEXT candle."""
    t = fill.trade
    if rule == "early_be" and not t.tp1_hit:
        if sign * (price_units(close) - price_units(be)) < price_units(fill.terms["loss_per_oz"]):
            return
    elif rule == "close_be" and t.tp1_hit:
        if sign * (close - t.tp1_price) < 0:
            return
    elif rule == "basket_be" and t.tp1_hit:
        if not t.tp2_hit:
            # Credit the first third against the remaining two. Round the
            # allowable giveback DOWN; after TP2 protect the runner itself.
            credit = price_units(fill.terms["gain_per_oz"]) // 2
            be = (price_units(be) - sign * credit) / PRICE_SCALE
    else:
        return
    t.trail_active = True
    t.trail_stop = tighten_stop(t.stop_price, t.trail_stop, be, is_sell=sign < 0)


def early_return(event, age, close):
    """R16: only call after the candle's existing barriers have been processed."""
    return 1 <= age <= entry.WAIT_BARS and event.sign * (close - event.level) <= 0


def simulate(t, rows, times, rule, step, *, watch=None):
    """Consume a fresh, sized order. Thirds are path-independent until a leg flattens it."""
    import backtest as bt

    if watch is not None and (rule != "two_early" or watch.index + 1 != t.bar_idx or watch.order != t.side):
        raise ValueError("Expected the preceding breakout for a two_early order")
    terms = brackets._terms(t)
    if not terms["net_pass"]:
        raise ValueError("TP1 study requires the R9 net opening gate")
    weights = allocation(rule, t.position_size, step, terms)
    if rule == "two_early":
        rule = "early_be"  # same trigger and ratchet as R10, different quantities
    if weights != SPLITS["hybrid"]:
        first = weights[0] * terms["rr_tp1_net"]
        terms["tp1_then_be"] = first / sum(weights)
        terms["tp2_then_be"] = (first + weights[1] * terms["rr_tp2_net"]) / sum(weights)
    fill = Fill(t, weights, terms)
    sign = 1 if t.side == "BUY" else -1
    be = entry_fill(t.entry_price, t.side)  # stop trigger accounts for exit slippage too
    immediate = rule not in ("close_be", "basket_be", "trail_only")
    for i in range(t.bar_idx, len(rows)):
        if fill.warning_bar is not None:
            close_failed_break(t, float(rows[i, 3]), times[i])
            break
        high, low, close, op = map(float, rows[i])
        stop = t.trail_stop if t.trail_active else t.stop_price
        target_in = high >= t.tp1_price if sign > 0 else low <= t.tp1_price
        stop_in = low <= stop if sign > 0 else high >= stop
        if (not t.tp1_hit and target_in and stop_in and
                sign * (op-stop) > 0 and sign * (t.tp1_price-op) > 0):
            fill.contested_stop = bt._stop_fill(stop, op, sign > 0, low, high)
        # Early BE alone must not arm the 1.5 ATR ratchet before the usual
        # 2 ATR close or TP1. The engine still handles pre-bar stop ordering.
        wait = rule == "early_be" and not (t.tp1_hit or target_in)
        bt.simulate_trade_on_bar(t, high, low, close, t.atr, op, times[i],
                                 tp1_breakeven=immediate, delay_trail=wait)
        if t.tp1_hit and fill.first_bar is None:
            fill.first_bar = t.bars_held
        if weights[2] == 0 and (t.tp1_hit if not weights[1] else t.tp2_hit):
            # No phantom tail: release the slot on the last paid target.
            t.tp2_hit = bool(weights[1])
            t.exit_price = (t.tp2_price if t.tp2_hit else t.tp1_price) - sign * SLIPPAGE_TICKS
            t.exit_reason = "TP2" if t.tp2_hit else "TP1"
            t.exit_date, t.closed = times[i], True
        if t.closed:
            fill.be_exit = t.exit_reason == "Trailing stop" and stop == be
            break
        _protect(fill, rule, close, sign, be)
        if watch is not None and not t.tp1_hit and early_return(watch, t.bars_held, close):
            fill.warning_bar = t.bars_held
    else:
        bt._mark_open_trades_at_data_end([t], float(rows[-1, 2]), times[len(rows)-1])

    # Each engine leg already paid one entry and one exit on one third.
    # Scale once, including an unsold portion closed by a gap or timeout.
    if weights != SPLITS["hybrid"]:
        for name, units in zip(("pnl_tp1", "pnl_tp2", "pnl_tp3"), weights):
            setattr(t, name, getattr(t, name) * (3 * units / sum(weights)))
    return fill


def portfolio(tape, rows, times, start, controls, rule, *, fixed=None, watch_indices=()):
    """Sparse next-open replay. A position exiting on bar i still occupies i's open."""
    import backtest as bt

    fills, blocked = {}, Counter()
    last, end = -bt.TRADE_COOLDOWN, -1
    for i in sorted(tape if fixed is None else fixed):
        if fixed is None and i <= end:
            reason = "open_position"
        elif fixed is None and i-last < bt.TRADE_COOLDOWN:
            reason = "cooldown"
        else:
            t = copy.copy(tape[i][0])
            reason = t.prepare_entry(controls)
            if not reason:
                watch = tape[i][1] if i in watch_indices else None
                fills[i] = simulate(t, rows, times, rule, controls.lot_step, watch=watch)
                last, end = i, i + t.bars_held - 1
        if reason and i >= start:
            blocked[reason] += 1
    return fills, dict(blocked)


def original_barriers(t, rows):
    """Post-run diagnostic only: ignore pre-TP1 trails; keep the initial SL and timeout."""
    import backtest as bt

    for high, low, _, op in rows[t.bar_idx:t.bar_idx + bt.MAX_BARS_HELD]:
        target = high >= t.tp1_price if t.side == "BUY" else low <= t.tp1_price
        stop = low <= t.stop_price if t.side == "BUY" else high >= t.stop_price
        if target or stop:
            return bool(target and (not stop or abs(t.tp1_price-op) < abs(t.stop_price-op)))
    return False if t.bar_idx + bt.MAX_BARS_HELD <= len(rows) else None


def _distance_band(distance):
    return "<2" if distance < 2 else "2-3" if distance < 3 else "3+"


class HitHistory:
    """Expanding, single-slot control only. Never learn from an open position."""

    def __init__(self):
        self.counts, self.hits = Counter(), Counter()
        self.last_exit = None

    def observe(self, fill):
        t = fill.trade
        if t.closed and not fill.marked:
            band = _distance_band(distance_atr(t))
            self.counts[band] += 1
            self.hits[band] += int(t.tp1_hit)
            self.last_exit = t.exit_date

    def forecast(self, t):
        if self.last_exit is not None and self.last_exit >= t.entry_date:
            raise ValueError("An earlier outcome was not known at this open")
        distance = distance_atr(t)
        band = _distance_band(distance)
        n, local = sum(self.counts.values()), self.counts[band]
        base = estimate = None
        if n >= MIN_PAST:
            base = (1 + sum(self.hits.values())) / (2 + n)
            estimate = (self.hits[band] + PRIOR_WEIGHT * base) / (local + PRIOR_WEIGHT)
        return dict(distance_atr=distance, history_n=n, bucket_n=local,
                    prior_rate=base, tp1_probability=estimate)


def _mean(seq):
    values = list(seq)
    return math.fsum(values) / len(values) if values else None


def _rate(hits, n):
    return hits / n if n else None


def _reach(group):
    # A banked TP1 is observed even when the runner is still open. A live
    # position without TP1 is censored, NOT a failure.
    known = [f for f in group if f.first_bar or not f.marked]
    ages = [f.first_bar for f in known if f.first_bar]
    hits, n = len(ages), len(known)
    out = dict(fills=len(group), observed=n, censored=len(group)-n, hits=hits,
               rate=_rate(hits, n), median_bars=median(ages) if ages else None)
    if n:
        z, p = 1.96, hits/n
        denom = 1 + z*z/n
        mid = (p+z*z/(2*n))/denom
        half = z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/denom
        out["wilson95"] = [max(0., mid-half), min(1., mid+half)]
    return out


def probability_study(history, start, rows):
    """Calibration is diagnostic only. No subsequent trading decision reads it."""
    past = HitHistory()
    forecasts, validation, samples = {}, [], []
    for i in sorted(history):
        f = history[i]
        if i >= start:
            samples.append(f)
            pred = past.forecast(f.trade)
            forecasts[i] = dict(**pred, original_hit=original_barriers(f.trade, rows))
            if pred["tp1_probability"] is not None and not f.marked:
                validation.append((pred["tp1_probability"], pred["prior_rate"], f.trade.tp1_hit))
        past.observe(f)
    original = [p["original_hit"] for p in forecasts.values() if p["original_hit"] is not None]
    data = {**_reach(samples), "original_hits": sum(original), "original_observed": len(original),
            "original_rate": _rate(sum(original), len(original)),
            "ambiguous": sum(f.contested_stop is not None for f in samples),
            "stop_first_hits": sum(f.trade.tp1_hit and f.contested_stop is None for f in samples),
            "validation": dict(n=len(validation), brier=_mean((p-y)**2 for p, _, y in validation),
                               prior_brier=_mean((base-y)**2 for _, base, y in validation),
                               predicted=_mean(p for p, _, _ in validation),
                               observed=_mean(y for _, _, y in validation)),
            "horizons": {}, "distance_atr": {}, "net_rr": {}}
    for h in HORIZONS:
        observed = [f for f in samples if f.first_bar or not f.marked or f.trade.bars_held >= h]
        hits = sum(f.first_bar is not None and f.first_bar <= h for f in observed)
        data["horizons"][str(h)] = dict(hits=hits, n=len(observed), rate=_rate(hits, len(observed)))
    bands = {"distance_atr": {}, "net_rr": {}}
    for f in samples:
        rr = f.terms["rr_tp1_net"]
        label = "1-1.5" if rr < 1.5 else "1.5-2" if rr < 2 else "2+"
        bands["net_rr"].setdefault(label, []).append(f)
        bands["distance_atr"].setdefault(_distance_band(distance_atr(f.trade)), []).append(f)
    for key, groups in bands.items():
        for label, members in groups.items():
            data[key][label] = {**_reach(members),
                                "mean_planned_r": _mean(f.planned_r for f in members if not f.marked)}
    return data, forecasts


def _closed(fills):
    return {i: f.trade for i, f in fills.items() if not f.marked}


def _paired(control, fixed):
    pairs = [(f, fixed[i]) for i, f in control.items() if not f.marked and not fixed[i].marked]
    delta = [b.trade.rr_achieved - a.trade.rr_achieved for a, b in pairs]
    return dict(n=len(pairs), excluded=len(control)-len(pairs),
                better=sum(d > 1e-9 for d in delta), worse=sum(d < -1e-9 for d in delta),
                lost_tp1=sum(a.trade.tp1_hit and not b.trade.tp1_hit for a, b in pairs),
                gained_tp1=sum(b.trade.tp1_hit and not a.trade.tp1_hit for a, b in pairs),
                delta_r=math.fsum(delta),
                delta_usd=math.fsum(b.trade.total_pnl-a.trade.total_pnl for a, b in pairs))


def _stats(fills, step):
    closed = [f for f in fills.values() if not f.marked]
    hits = [f.trade for f in closed if f.trade.tp1_hit]
    misses = [f.trade for f in closed if not f.trade.tp1_hit]
    def payoff(field):
        a = _mean(getattr(t, field) for t in hits)
        b = _mean(getattr(t, field) for t in misses)
        return a, b, -b/(a-b) if a is not None and b is not None and a > 0 > b else None

    a, b, need = payoff("rr_achieved")
    cash_hit, cash_miss, cash_need = payoff("total_pnl")
    bank = math.fsum(t.pnl_tp1/(abs(t.entry_price-t.stop_price)*t.position_size*CONTRACT_MULTIPLIER)
                     for t in hits)
    return {
        **wf.score([f.trade for f in fills.values()]),
        **replay.settlement_stats([f.trade for f in closed]),
        "fills": len(fills), "on_grid": sum(f.on_grid(step) for f in fills.values()),
        "tp1_rate": _rate(len(hits), len(closed)), "mean_hit_r": a, "mean_miss_r": b,
        "break_even_hit_rate": need, "tp1_banked_r": bank,
        "mean_hit_usd": cash_hit, "mean_miss_usd": cash_miss, "break_even_hit_rate_usd": cash_need,
        "after_tp1_r": math.fsum(t.rr_achieved for t in hits) - bank,
        "miss_r": math.fsum(t.rr_achieved for t in misses),
        "initial_stops": sum(t.exit_reason == "Stop loss" for t in misses),
        "pre_tp1_trails": sum(t.exit_reason == "Trailing stop" for t in misses),
        "be_stop_exits": sum(f.be_exit for f in closed),
        "be_gap_losses": sum(f.be_exit and abs(f.trade.exit_price-f.trade.entry_price) > 1e-8 for f in closed),
        "planned_one": sum(f.planned_r >= 1-1e-9 for f in closed),
        "mean_planned_r": _mean(f.planned_r for f in closed),
        "stop_first_r": math.fsum(f.stop_first_r for f in closed) if closed else None,
        "stress_usd": round(math.fsum(f.trade.total_pnl - replay.EXTRA_COST*CONTRACT_MULTIPLIER
                                      * f.trade.position_size for f in closed), 2) if closed else None,
    }


def _record(f, times, step):
    t = f.trade
    return {**t.to_dict(), "bar_idx": t.bar_idx, "entry": t.entry_price, "exit": t.exit_price,
            "rr": t.rr_achieved, "pnl": t.total_pnl, "atr": t.atr, "planned_r": f.planned_r,
            "weights": f.weights, "on_grid": f.on_grid(step), "be_exit": f.be_exit,
            "tp1_hit": t.tp1_hit, "tp2_hit": t.tp2_hit, "tp1_bar": f.first_bar,
            "tp1_date": str(times[t.bar_idx+f.first_bar-1]) if f.first_bar else None,
            "tp1_pnl": t.pnl_tp1 if t.tp1_hit else 0., "tp2_pnl": t.pnl_tp2 if t.tp2_hit else 0.,
            "contested_stop": f.contested_stop, "stop_first_r": f.stop_first_r, **f.terms}


def compare(bars, starts, gross, controls, *, details=True):
    """Run one R9 source/bracket tape; include warm-up exposure and all vetoes."""
    import backtest as bt

    replay._check_settings()
    if bt.MAX_BARS_HELD != HORIZONS[-1] or bt.TRADE_COOLDOWN != 6:
        raise ValueError("Expected R9 holding period and cooldown")
    start, times = starts[0], bars.index
    tape = {i: pair for i, pair in gross.items() if brackets._terms(pair[0])["net_pass"]}
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy(dtype=float)
    windows = [{"first": str(times[a]), "last": str(times[b-1]), "test": {}}
               for a, b in zip(starts, starts[1:] + [len(bars)])]
    results = {}
    for rule in RULES:
        path, blocked = portfolio(tape, rows, times, start, controls, rule)
        fills = {i: f for i, f in path.items() if i >= start}
        stats = _stats(fills, controls.lot_step)
        stats["portfolio_vetoes"] = blocked
        if rule == "hybrid":
            control = fills
            probability, predictions = probability_study(path, start, rows)
        else:
            # Only forced entries missing from the independent book need replay.
            missing = control.keys() - fills.keys()
            extra, _ = portfolio(tape, rows, times, start, controls, rule, fixed=missing)
            fixed = {**fills, **extra}
            stats["same_entries"] = _paired(control, fixed)
            stats["vs_hybrid"] = brackets._difference(_closed(control), _closed(fills))
            if details:
                stats["forced_only"] = [_record(f, times, controls.lot_step) for f in extra.values() if not f.marked]
        if details:
            stats["trades"] = [_record(f, times, controls.lot_step) for f in fills.values() if not f.marked]
            if rule == "hybrid":
                for row in stats["trades"]:
                    row.update(predictions[row["bar_idx"]])
        results[rule] = stats
        for w, a, b in zip(windows, starts, starts[1:] + [len(bars)]):
            trades = [f.trade for i, f in fills.items() if a <= i < b]
            w["test"][rule] = {**wf.score(trades), **replay.settlement_stats(wf.realized(trades))}
    return {"inputs": dict(first_test=str(times[start]), last=str(times[-1]), test_bars=len(bars)-start,
                           eligible=sum(i >= start for i in tape), entry_controls=controls.metadata(),
                           lot_step=controls.lot_step, slippage_per_side=SLIPPAGE_TICKS, extra_cost=replay.EXTRA_COST,
                           min_history=MIN_PAST, prior_weight=PRIOR_WEIGHT, exit_model="hybrid", max_concurrent=1),
            "probability": probability, "strategies": results, "folds": windows}


def study(bars, daily, first_day, folds=5, *, controls=EntryControls(), source="fresh",
          bracket="both", details=True):
    """With no first day, shadow only the last OPEN. Never simulate its high, low or close."""
    start = len(bars)-1
    name = f"{source}.{bracket}_net"
    if first_day is not None:
        starts = replay.study_starts(bars, daily, first_day, folds, sources=True)
        tapes, _ = brackets.observe(bars, daily, starts[0])
        result = compare(bars, starts, tapes[source, bracket], controls, details=details)
        result["inputs"]["entry_model"] = name
        return result

    snap = brackets.observe(bars, daily, start, preview=True, controls=controls)
    signal = snap["signals"][source]
    plan = signal["brackets"][bracket] if isinstance(signal, dict) else {"net_status": signal}
    if plan["net_status"] == "eligible_before_exposure":
        tapes, _ = brackets.observe(bars, daily, start)
        gross = tapes[source, bracket]
        tape = {i: pair for i, pair in gross.items() if i < start and brackets._terms(pair[0])["net_pass"]}
        rows = bars[["High", "Low", "Close", "Open"]].iloc[:start].to_numpy(dtype=float)
        history, _ = portfolio(tape, rows, bars.index, start, controls, "hybrid")
        past = HitHistory()
        for f in history.values():
            past.observe(f)
        plan.update(past.forecast(gross[start][0]))
    return dict(as_of_open=str(bars.index[-1]), entry_model=name, shadow_only=True, plan=plan)


def main():
    parser = replay.cli_parser(__doc__)
    parser.add_argument("--source", choices=entry.SOURCES, default="fresh")
    parser.add_argument("--bracket", choices=("both", "stop"), default="both")
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        try:
            bars, daily, controls = replay.cli_inputs(args)
            result = study(bars, daily, args.start, args.folds, controls=controls,
                           source=args.source, bracket=args.bracket, details=args.json)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.preview or args.json:
        print(json.dumps(result, allow_nan=False, ensure_ascii=False))
        return
    p = result["probability"]
    print(f"{result['inputs']['entry_model']} | hybrid TP1 {p['hits']}/{p['observed']} "
          f"| 未決 {p['censored']} | 原止損前 {p['original_hits']}/{p['original_observed']}")
    for name, s in result["strategies"].items():
        if not s["n"]:
            print(f"{name}: 無已平倉交易")
            continue
        print(f"{name}: {s['n']} 筆 | TP1 {s['tp1_rate']:.1%} | 達一份計劃風險 {s['planned_one']} 筆 "
              f"| {s['net_r']:+.2f}R | 加費 {s['stress_r']:+.2f}R | 回撤 {s['max_drawdown_r']:.2f}R "
              f"| US${s['net_usd']:+.2f} | 手數可拆 {s['on_grid']}/{s['fills']}")


if __name__ == "__main__":
    main()
