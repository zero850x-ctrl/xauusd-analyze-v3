#!/usr/bin/env python3
"""Independent, single-position M30 portfolios. No live orders or policy selection.

Use the first eligible breakout at every close, before exposure. A reservation
occupies the slot until filled or cancelled. Score by original decision time,
including signals skipped because a different order occupied the slot.
"""
import argparse
import copy
import json
import math
import os
import sys
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import date
from itertools import product
from typing import TYPE_CHECKING, Optional

import numpy as np
import pandas as pd

import replay_controls as rc
import replay_entries
import walkforward_entry as wf
from xauusd_accounting import (DEFAULT_LOT_STEP, PRICE_SCALE, SLIPPAGE_TICKS, EntryControls,
                               SetupPrices, entry_fill, price_units, quote_price)
from xauusd_entry import BAR, STOP_FLOOR_ATR

if TYPE_CHECKING:
    from backtest import Trade

WAIT_IMPROVE = 0.30
HORIZONS = (1, 3, 6)
EXTRA_COST = 0.30  # separate, fixed-path round-trip fee stress (USD/oz)
FAILED_EXIT = "Failed breakout (next open)"
UNFILLED = ("expired", "spent_tp1", "gap")
BLOCKED = ("pending_order", "open_position", "cooldown")


@dataclass(frozen=True)
class Rule:
    wait: int = 0
    room: bool = False
    fail: bool = False
    tp2: bool = False


@dataclass
class Decision:
    state: str
    order: Optional["Trade"] = None
    exit_next_open: bool = False
    fill_bar_tp1: bool = False
    resolved_at: Optional[int] = None


def room_margin(trade):
    """Surplus USD/oz at the original measured move, not at a re-anchored TP.

    To cover a stopped loss net of costs, G - cost >= L + cost. This is
    a test of available space, never a promise or a change to the order TP1.
    """
    target = trade.structure_target
    if target is None or not math.isfinite(target) or target <= 0:
        return None
    sign = 1 if trade.side == "BUY" else -1
    q, sl, end = map(price_units, (trade.quoted_entry, trade.stop_price, target))
    cost = 2 * price_units(SLIPPAGE_TICKS)
    return (sign * ((end - q) - (q - sl)) - 2 * cost) / PRICE_SCALE


def _place(candidate, controls, rule):
    """Preflight the original quote first. A wait cannot rescue a rejected order."""
    t = copy.copy(candidate)
    sign = 1 if t.side == "BUY" else -1
    p = SetupPrices.at(t.side, t.quoted_entry, t.stop_price, t.tp1_price, t.tp2_price)
    if not p.eligible:
        return Decision("invalid_bracket")
    if p.risk < STOP_FLOOR_ATR * t.atr:
        return Decision("stop_too_close")
    blocked = t.prepare_entry(controls)
    if blocked:
        return Decision(blocked)
    if rule.room or rule.fail:
        level = t.breakout_level
        if level is None or not math.isfinite(level) or level <= 0 or sign * (p.entry - level) <= 0:
            return Decision("invalid_break")
    if rule.room:
        margin = room_margin(t)
        if margin is None or margin < 0:
            return Decision("insufficient_room")
    if not rule.wait:
        return Decision("live", t)

    better = SetupPrices.at(t.side, p.entry - sign * WAIT_IMPROVE, p.stop, p.tp1, p.tp2)
    if not better.eligible or better.risk < STOP_FLOOR_ATR * t.atr:
        return Decision("limit_too_close")
    t.limit_order = True
    t.quoted_entry = better.entry
    t.entry_price = entry_fill(better.entry, t.side)
    # Re-price the plan against the new risk but never grow the original size.
    blocked = t.prepare_entry(controls)
    return Decision(blocked) if blocked else Decision("pending", t)


def _pending(d, i, times, row, horizon):
    """First touch wins over expiry. No favorable wick is credited on the fill bar."""
    import backtest as bt

    t = d.order
    high, low, _, _, op = map(float, row)
    buy = t.side == "BUY"
    touched = low <= t.quoted_entry if buy else high >= t.quoted_entry
    spent = high >= t.tp1_price if buy else low <= t.tp1_price
    spent_at_open = op >= t.tp1_price if buy else op <= t.tp1_price
    if times[i] - times[i-1] != BAR:
        d.state = "gap"
    elif spent_at_open:
        d.state = "spent_tp1"  # known to precede an intrabar retracement
    elif touched:
        # Shared fill-bar rule: pay the stop immediately, including an opening
        # gap through it. Never run the full hybrid engine again on this bar.
        bt.process_pending_orders([(t, t.bar_idx)], i, high, low, [], [], bar_open=op, bar_date=times[i])
        d.fill_bar_tp1 = spent
        d.state = "closed" if t.closed else "live"
    elif spent:
        d.state = "spent_tp1"
    elif i - t.bar_idx >= horizon:
        d.state = "expired"
    if d.state != "pending":
        d.resolved_at = i


def close_failed_break(t, op, stamp):
    """An exit committed at the previous close gets the next open, even across a gap."""
    sign = 1 if t.side == "BUY" else -1
    t.bars_held += 1
    move = sign * (op - t.entry_price)
    t.max_favorable = max(t.max_favorable, move)
    t.max_adverse = max(t.max_adverse, -move)
    stop = t.trail_stop if t.trail_active else t.stop_price
    reason = FAILED_EXIT
    if sign * (op - stop) <= 0:
        reason = "Trailing stop" if t.trail_active else "Stop loss"
    t.close_remaining(quote_price(op - sign * SLIPPAGE_TICKS), stamp, reason)


def _manage(d, row, stamp, rule):
    import backtest as bt

    t = d.order
    high, low, close, atr, op = map(float, row)
    sign = 1 if t.side == "BUY" else -1
    if d.exit_next_open:
        close_failed_break(t, op, stamp)
    else:
        bt.simulate_trade_on_bar(t, high, low, close, atr, op, exit_date=stamp, trail_after_tp2=rule.tp2)
        if rule.fail and not t.closed and not t.tp1_hit and sign * (close - t.breakout_level) <= 0:
            d.exit_next_open = True
    if t.closed:
        d.state = "closed"


def portfolio(rows, times, tape, start, controls, rule):
    """Chronological single slot. Warm-up positions, reservations and cooldown carry over."""
    import backtest as bt

    events = {}
    slot = None
    last_fill = -bt.TRADE_COOLDOWN
    for i in range(bt.WARMUP_BARS, len(rows)):
        if slot is not None:
            if slot.state == "pending":
                _pending(slot, i, times, rows[i], rule.wait)
                if slot.state in ("live", "closed"):
                    last_fill = i
            else:
                _manage(slot, rows[i], times[i], rule)
            if slot.state not in ("pending", "live"):
                slot = None
        # Signals are known at the close, after this bar's existing exits.
        if i not in tape:
            continue
        if slot is not None:
            d = Decision("pending_order" if slot.state == "pending" else "open_position")
        elif i - last_fill < bt.TRADE_COOLDOWN:
            d = Decision("cooldown")
        else:
            d = _place(tape[i], controls, rule)
            if d.order is not None:
                slot = d
                if d.state == "live":
                    last_fill = i
                    d.resolved_at = i
        if i >= start:
            events[i] = d
    return events


def _score(events):
    """Realized results; vary fees on the identical fills, risk units and exposure."""
    states = Counter(d.state for d in events.values())
    fills = [d.order for d in events.values() if d.state in ("closed", "live")]
    closed = wf.realized(fills)
    returns = [t.rr_achieved for t in closed]
    wins = [r for r in returns if r > 0]
    losses = [r for r in returns if r < 0]
    resolved = len(fills) + sum(states[k] for k in UNFILLED)
    net = math.fsum(returns)
    # Each third pays its own exit slippage; together they cost one full exit.
    r_per_dollar = math.fsum(1 / abs(t.entry_price - t.stop_price) for t in closed)
    slip = 2 * SLIPPAGE_TICKS * r_per_dollar
    return {
        **wf.score(fills), "candidates": len(events), "states": dict(states),
        "placed": resolved + states["pending"], "fills": len(fills),
        "fill_rate": round(len(fills) / resolved, 5) if resolved else None,
        "wins": len(wins), "losses": len(losses),
        "avg_win_r": round(math.fsum(wins) / len(wins), 4) if wins else None,
        "avg_loss_r": round(math.fsum(losses) / len(losses), 4) if losses else None,
        "r_per_candidate": round(net / len(events), 6) if events else None,
        "tp1_hits": sum(t.tp1_hit for t in closed), "tp2_hits": sum(t.tp2_hit for t in closed),
        "failed_exits": sum(t.exit_reason == FAILED_EXIT for t in closed),
        "fill_bar_tp1": sum(d.fill_bar_tp1 for d in events.values()),
        "fill_bar_stops": sum(t.exit_reason == "Stop loss (same bar as fill)" for t in closed),
        "slippage_r": round(slip, 4) if closed else None,
        "before_cost_r": round(net + slip, 4) if closed else None,
        "stress_r": round(net - EXTRA_COST * r_per_dollar, 4) if closed else None,
    }


def compare(base, other):
    """Attribute actual portfolio differences by decision id. Never subtract misses twice."""
    if base.keys() != other.keys():
        raise ValueError("Both portfolios must observe the same signal tape")
    a, b = ({i: d.order.rr_achieved for i, d in events.items() if d.state == "closed"}
            for events in (base, other))
    matched = a.keys() & b.keys()
    common = math.fsum(b[i] - a[i] for i in matched)
    added = math.fsum(b[i] for i in b.keys() - a.keys())
    groups = {"unfilled": [], "blocked": [], "vetoed": [], "unresolved": []}
    reasons = Counter()
    for i in a.keys() - b.keys():
        state = other[i].state
        reasons[state] += 1
        if state in UNFILLED:
            key = "unfilled"
        elif state in BLOCKED:
            key = "blocked"
        elif state in ("pending", "live"):
            key = "unresolved"
        else:
            key = "vetoed"
        groups[key].append(a[i])
    delta = math.fsum(b.values()) - math.fsum(a.values())
    missing = math.fsum(math.fsum(rs) for rs in groups.values())
    if not math.isclose(common + added - missing, delta, abs_tol=1e-9):
        raise ArithmeticError("Unreconciled opportunity costs")
    return {
        "delta_r": round(delta, 6), "matched": len(matched), "matched_delta_r": round(common, 6),
        "added": len(b) - len(matched), "added_r": round(added, 6),
        "baseline_only_reasons": dict(reasons),
        "baseline_only": {k: {"n": len(rs), "wins": sum(r > 0 for r in rs),
                              "lost_profit_r": round(math.fsum(r for r in rs if r > 0), 6),
                              "avoided_loss_r": round(-math.fsum(r for r in rs if r < 0), 6),
                              "contribution_r": round(-math.fsum(rs), 6)} for k, rs in groups.items()},
    }


def _fixed_exits(reference, tape, rows, times, controls, rule):
    """Hold the reference entries fixed to isolate the exit. Paths can overlap."""
    deltas = []
    excluded = 0
    for i, old in reference.items():
        if old.state != "closed":
            continue
        trial = _place(tape[i], controls, rule)
        if trial.state == "live":
            for j in range(i+1, len(rows)):
                _manage(trial, rows[j], times[j], rule)
                if trial.state == "closed":
                    break
        if trial.state != "closed":
            excluded += 1
            continue
        deltas.append(trial.order.rr_achieved - old.order.rr_achieved)
    return {"reference": "room" if rule.room else "immediate", "n": len(deltas), "excluded": excluded,
            "delta_r": round(math.fsum(deltas), 6), "better": sum(x > 1e-9 for x in deltas),
            "worse": sum(x < -1e-9 for x in deltas)}


def _record(i, candidate, decision, times):
    t = decision.order
    filled = decision.state in ("closed", "live")
    row = dict(signal=i, signal_bar=str(times[i]), side=candidate.side, pattern=candidate.pattern_type,
               quote=candidate.quoted_entry, breakout=candidate.breakout_level, projection=candidate.structure_target,
               room_margin_usd=room_margin(candidate), atr=candidate.atr, stop=candidate.stop_price,
               tp1=candidate.tp1_price, tp2=candidate.tp2_price, state=decision.state)
    if t is not None:
        plan = SetupPrices.at(t.side, t.quoted_entry, t.stop_price, t.tp1_price, t.tp2_price)
        row.update(order_quote=t.quoted_entry, lots=t.position_size, resolved_at=decision.resolved_at,
                   rr_tp1=plan.rr1, rr_tp1_net=plan.net_rr1, planned_loss_usd=t.planned_loss_usd)
    if filled:
        row.update(fill_bar=str(t.entry_date), entry=t.entry_price, fill_bar_tp1=decision.fill_bar_tp1)
    if decision.state == "closed":
        row.update(exit_bar=str(t.exit_date), exit_price=quote_price(t.exit_price), reason=t.exit_reason,
                   tp1_hit=t.tp1_hit, tp2_hit=t.tp2_hit, bars_held=t.bars_held, pnl=t.total_pnl, rr=t.rr_achieved)
    return row


def _rules(horizons, structure):
    if not horizons or len(horizons) != len(set(horizons)) or any(
            type(h) is not int or h <= 0 for h in horizons):
        raise ValueError("Use distinct positive wait horizons")
    rules = {"immediate": Rule(), **{f"wait_{h}": Rule(wait=h) for h in horizons}}
    if structure:
        for flags in product((False, True), repeat=3):
            name = "_".join(k for k, enabled in zip(("room", "fail", "tp2"), flags) if enabled)
            if name:
                rules[name] = Rule(0, *flags)
    return rules


def study(bars, tape, first_day, folds=5, risk_usd=20., lot_step=DEFAULT_LOT_STEP,
          horizons=HORIZONS, *, structure=False, details=False):
    import backtest as bt

    replay_entries._check_settings()
    rules = _rules(horizons, structure)
    controls = EntryControls("baseline", risk_usd, lot_step)
    times = bars.index
    starts = wf.fold_starts(times, first_day, folds)
    if starts[0] <= bt.WARMUP_BARS or str(times.tz) != "UTC" or not times.floor("30min").equals(times):
        raise ValueError("Require UTC M30 candles and history before the test")
    rc._validate(bars, tape)
    rows = bars[["High", "Low", "Close", "ATR", "Open"]].to_numpy(dtype=float)
    sample = rows[bt.WARMUP_BARS:]
    if not np.isfinite(sample).all() or (sample <= 0).any():
        raise ValueError("Expected positive, finite prices and ATR after warm-up")
    high, low, close, _, op = sample.T
    if (low > np.minimum(op, close)).any() or (high < np.maximum(op, close)).any():
        raise ValueError("Candle range must contain its open and close")
    for i, t in tape.items():
        if t.quoted_entry != quote_price(rows[i, 2]) or t.atr != rows[i, 3]:
            raise ValueError(f"Candidate at {i} does not match signal close and ATR")

    windows = [{"first": str(times[a]), "last": str(times[b-1]), "test": {}}
               for a, b in zip(starts, starts[1:] + [len(rows)])]
    stats, comparisons, records, references, fixed = {}, {}, {}, {}, {}
    for name, rule in rules.items():
        events = portfolio(rows, times, tape, starts[0], controls, rule)
        stats[name] = _score(events)
        if name in ("immediate", "room"):
            references[name] = events
            # Include still-live fills with a known future close at horizon h.
            # An exit decision must not select the entry diagnostic sample.
            fills = [d.order for d in events.values() if d.state in ("closed", "live")]
            stats[name]["forward_r"] = wf.forward_returns(
                fills, rows[:, 2], SLIPPAGE_TICKS, bt.COMMISSION_PER_TRADE, bt.CONTRACT_MULTIPLIER)
        if name != "immediate":
            comparisons[name] = compare(references["immediate"], events)
        if rule.fail or rule.tp2:
            ref = references["room" if rule.room else "immediate"]
            fixed[name] = _fixed_exits(ref, tape, rows, times, controls, rule)
        for window, a, b in zip(windows, starts, starts[1:] + [len(rows)]):
            window["test"][name] = _score({i: d for i, d in events.items() if a <= i < b})
        if details:
            records[name] = [_record(i, tape[i], d, times) for i, d in events.items()]

    waits = {str(h): stats[f"wait_{h}"] for h in horizons}
    return {
        "inputs": {"wait_improve_usd": WAIT_IMPROVE, "horizons": list(horizons),
                   "first_test": str(times[starts[0]]), "last": str(times[-1]), "test_bars": len(rows)-starts[0],
                   "exit_model": "hybrid", "max_concurrent": 1, "cooldown_bars": bt.TRADE_COOLDOWN,
                   "slippage_per_side": SLIPPAGE_TICKS, "extra_cost": EXTRA_COST,
                   "risk_usd": risk_usd, "lot_step": lot_step, "min_stop_atr": STOP_FLOOR_ATR,
                   "daily": bt.daily_mode(), "broker_utc_offset": bt.BROKER_UTC_OFFSET_HOURS},
        "immediate": stats["immediate"], "wait": waits,
        "missed": {f"h{h}:{k}": v for h, arm in waits.items() for k, v in arm["states"].items()
                   if k in UNFILLED},
        "structure": {k: v for k, v in stats.items() if k != "immediate" and not rules[k].wait},
        "comparisons": comparisons, "same_entry_exits": fixed, "folds": windows,
        **({"decisions": records} if details else {}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--through", type=date.fromisoformat)
    parser.add_argument("--folds", type=int, default=5)
    size = parser.add_mutually_exclusive_group()
    size.add_argument("--risk-usd", type=float, default=20.0)
    size.add_argument("--uncapped", action="store_true", help="Use original tier lots")
    parser.add_argument("--lot-step", type=float, default=DEFAULT_LOT_STEP)
    parser.add_argument("--horizons", default="1,3,6")
    parser.add_argument("--structure", action="store_true", help="Also test room, failed breaks and TP2 trail")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    wf.configure_study("hybrid")
    os.environ.update(BROKER_UTC_OFFSET_HOURS="-3", TRAIL_STOP_ATR="1.5", TRAIL_PROFIT_ATR="2",
                      SPIKE_ATR_MULT="3")
    sys.modules["tvDatafeed"] = None
    with redirect_stdout(sys.stderr):
        import backtest as bt

        try:
            horizons = tuple(int(x) for x in args.horizons.split(","))
            _rules(horizons, args.structure)
            risk = None if args.uncapped else args.risk_usd
            EntryControls("baseline", risk, args.lot_step)
            today = pd.Timestamp.now(tz="UTC").normalize()
            if args.through and args.through >= today.date():
                raise ValueError("--through must be a completed UTC day")
            cutoff = args.through or (today - pd.Timedelta(days=1)).date()
            bars, daily = wf.load_csv(args.csv)
            bars, daily = bars.loc[:str(cutoff)], daily.loc[:str(cutoff)]
            if wf.fold_starts(bars.index, args.start, args.folds)[0] <= bt.WARMUP_BARS:
                raise ValueError("Insufficient pre-test history")
            rc._validate(bars, {})
            bars = bt.add_indicators(bars.copy())
            tape = rc.collect_candidates(bars, daily)
            result = study(bars, tape, args.start, args.folds, risk, args.lot_step, horizons,
                           structure=args.structure, details=args.json)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    print(f"{result['inputs']['first_test']} → {result['inputs']['last']} | hybrid | 單倉 | 按訊號歸期")
    arms = {"immediate": result["immediate"], **{f"wait_{h}": s for h, s in result["wait"].items()},
            **result["structure"]}
    for name, stats in arms.items():
        extra = ""
        if stats["stress_r"] is not None:
            extra = f" | 額外 US${EXTRA_COST:.2f}/oz 後 {stats['stress_r']:+.2f}R"
        if name.startswith("wait_"):
            miss = result["comparisons"][name]["baseline_only"]["unfilled"]
            extra += f" | 未成交錯失 {miss['lost_profit_r']:.2f}R，避損 {miss['avoided_loss_r']:.2f}R"
        print(f"{name}: 已平 {stats['n']} | 淨 {stats['net_r']:+.2f}R "
              f"| 最大回撤 {stats['max_drawdown_r']:.2f}R{extra}")


if __name__ == "__main__":
    main()