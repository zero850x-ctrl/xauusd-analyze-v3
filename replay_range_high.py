#!/usr/bin/env python3
"""Offline M30 study of high-volatility ranges on the fixed R14 breakout tape.

Keep all training opportunities. Change admission ONLY in range.high, then
rematch each single-position book. The global R14 state book is a reference.
"""

from collections import Counter
from contextlib import redirect_stdout
import json
import math
import sys

import numpy as np

import replay_adaptive as adaptive
import replay_brackets as brackets
import replay_entries as replay
import replay_selection as selection
import replay_tp1 as tp
import stress_ev_study as stress
from xauusd_accounting import EntryControls, SLIPPAGE_TICKS
from xauusd_entry import WAIT_BARS


FOCUS = "range.high"
BOOKS = ("full", "adjust", "skip", "state")
MODELS = ("full", "state")


def admissions(plan):
    """Open-time information only. Unknown regimes retain the expanding gate."""
    if plan["veto"]:
        return []
    inside = plan["state"] == FOCUS
    base, state = (name in plan["accepted"] for name in MODELS)
    flags = (base, state if inside else base, base and not inside, state)
    return [k for k, passed in zip(BOOKS, flags) if passed]


def _quarter(stamp):
    return stamp.year * 4 + (stamp.month-1)//3


def _intervals(quarters, columns, *, span=None):
    """Resample whole UTC entry quarters together. Means for labels, sums for books."""
    if len(set(quarters)) < 4:
        return {k: None for k in columns}
    lo, hi = span or (min(quarters), max(quarters))
    width = hi-lo+1
    offsets = np.asarray(quarters) - lo
    draws = np.random.default_rng(adaptive.SEED).integers(width, size=(adaptive.DRAWS, width))
    if span is None:
        sizes = np.bincount(offsets, minlength=width)[draws].sum(axis=1)
        keep = sizes > 0
    result = {}
    for k, values in columns.items():
        totals = np.bincount(offsets, weights=values, minlength=width)[draws].sum(axis=1)
        if span is None:
            totals = totals[keep] / sizes[keep]
        result[k] = np.quantile(totals, [.025, .975]).tolist()
    return result


def _calibration(group):
    """Split forecast minus realized P&L exactly; identical extra fees cancel."""
    scores = adaptive._score(group, MODELS, (("state", "full"),))
    if not group:
        return scores
    risk = np.array([d["ev"]["stop_usd"] for d, _ in group])
    extra = np.array([d["ev"]["extra_cost_usd"] for d, _ in group])
    net = np.array([f.trade.total_pnl for _, f in group])
    y = np.array([f.trade.tp1_hit for _, f in group], dtype=float)
    quarters = [_quarter(f.trade.entry_date) for _, f in group]
    scores.update(hits=int(y.sum()), mean_stop_usd=float(risk.mean()),
                  realized_planned_r=float(np.mean((net-extra)/risk)))
    for name in MODELS:
        forecasts = [d["models"][name] for d, _ in group]
        p, hit, miss = (np.array([m[k] for m in forecasts]) for k in ("p", "hit_usd", "miss_usd"))
        forecast = p*hit + (1-p)*miss
        parts = dict(probability=(p-y)*(hit-miss), on_hit=y*(hit-net), on_miss=(1-y)*(miss-net))
        bias = {k: float(v.mean()) for k, v in parts.items()}
        m = scores["models"][name]
        if not math.isclose(sum(bias.values()), m["bias_usd"], abs_tol=1e-8):
            raise ValueError("EV attribution does not reconcile")
        m.update(bias_parts_usd=bias, predicted_planned_r=float(np.mean((forecast-extra)/risk)),
                 bias_ci95=_intervals(quarters, dict(p=p-y, usd=forecast-net)))
    # Switch just one component on the very same opportunities; no additional books.
    scores["component_mse"] = {}
    for key, a, b in (("probability", "state", "full"), ("payoffs", "full", "state")):
        predicted = np.array([adaptive._value(d["models"][a]["p"], d["models"][b]["hit_usd"],
                                              d["models"][b]["miss_usd"], 0.) for d, _ in group])
        scores["component_mse"][key] = float(np.mean(((predicted-net)/risk)**2))
    return scores


def _path(pair, f, rows):
    """Post-run only: never treat a close on the TP1/exit bar as an earlier warning."""
    t, event = pair
    end = f.first_bar or f.trade.bars_held
    back = next((age for age in range(1, min(end, WAIT_BARS+1))
                 if event.sign * (rows[t.bar_idx+age-1, 2]-event.level) <= 0), None)
    return dict(exit_reason=f.trade.exit_reason, bars=f.trade.bars_held, first_bar=f.first_bar,
                contested=f.contested_stop is not None, back_close_bar=back,
                original_tp1=tp.original_barriers(t, rows))


def _summary(group):
    """An overlapping set of executable labels has a mean, not a cash total."""
    return dict(n=len(group), hits=sum(f.trade.tp1_hit for _, f in group),
                hit_rate=tp._mean(int(f.trade.tp1_hit) for _, f in group),
                predicted_usd=tp._mean(d["models"]["full"]["stress_usd"] for d, _ in group),
                realized_usd=tp._mean(f.trade.total_pnl-d["ev"]["extra_cost_usd"] for d, f in group),
                planned_r=tp._mean((f.trade.total_pnl-d["ev"]["extra_cost_usd"])/d["ev"]["stop_usd"]
                                   for d, f in group))


def _validation(scored, shadow, paths):
    sized = {i: d for i, d in scored.items() if not d["veto"]}
    ready = {i: d for i, d in sized.items() if d["models"]["full"] is not None}
    closed = {i: (d, shadow[i]) for i, d in ready.items() if not shadow[i].marked}
    group = [closed[i] for i in paths]
    misses = [f for _, f in group if not f.trade.tp1_hit]
    known = [i for i, x in paths.items() if x["original_tp1"] is not None]
    gates = {}
    for base, local in ((True, True), (True, False), (False, True), (False, False)):
        label = ("both" if local else "full_only") if base else ("adjust_only" if local else "neither")
        gates[label] = _summary([(d, f) for d, f in group if ("full" in d["accepted"]) == base
                                 and ("state" in d["accepted"]) == local])
    by_state = {label: adaptive._score([(d, f) for d, f in closed.values() if (d["state"] or "unknown") == label],
                                       MODELS)
                for label in sorted({d["state"] or "unknown" for d, _ in closed.values()})}
    stale = [(d, f) for d, f in group if d["older_n"] and all(d["models"][k] for k in adaptive.MODELS)]
    return dict(
        sized=len(sized), unknown=sum(d["state"] is None for d in sized.values()),
        ready=len(ready), pending=len(ready)-len(closed),
        focus_cold=sum(d["state"] == FOCUS and i not in ready for i, d in sized.items()),
        focus_pending=sum(d["state"] == FOCUS and shadow[i].marked for i, d in ready.items()),
        focus=_calibration(group), r14_stale_subset=_summary(stale), by_state=by_state, gates=gates,
        by_side={side: _summary([(d, f) for d, f in group if f.trade.side == side]) for side in ("BUY", "SELL")},
        paths=dict(miss_exits=dict(Counter(f.trade.exit_reason for f in misses)),
                   misses_within_six=sum(f.trade.bars_held <= WAIT_BARS for f in misses),
                   back_before_tp1_or_exit=_summary([closed[i] for i, x in paths.items() if x["back_close_bar"]]),
                   contested=sum(x["contested"] for x in paths.values()),
                   original_known=len(known), original_hits=sum(paths[i]["original_tp1"] for i in known),
                   actual_hits_on_known=sum(shadow[i].trade.tp1_hit for i in known),
                   recovered_without_trail=sum(paths[i]["original_tp1"] and not shadow[i].trade.tp1_hit
                                               for i in known)))


def _comparison(base, other, focus, span):
    """Separate intended exclusions from reallocated slots and cost them once."""
    result = stress._difference(base, other)
    # Shared orders on the same tape have identical outcomes (checked by _difference).
    changed = sorted(base.keys() ^ other.keys())
    values = [(other[i] if i in other else base[i]) for i in changed]
    signs = [1 if i in other else -1 for i in changed]
    cash = [s*t.usd for s, t in zip(signs, values)]
    units = [s*t.r for s, t in zip(signs, values)]
    quarters = [t.quarter for t in values]
    delta = math.fsum(cash)
    if not math.isclose(delta, result["delta_usd"], abs_tol=1e-8):
        raise ValueError("Single-slot delta does not reconcile")
    avoided = max((i for i in changed if i in base and base[i].usd < 0),
                  key=lambda i: -base[i].usd, default=None)
    result.update(delta_r=math.fsum(units), changed_quarters=len(set(quarters)),
                  delta_focus_usd=math.fsum(x for i, x in zip(changed, cash) if i in focus),
                  delta_other_usd=math.fsum(x for i, x in zip(changed, cash) if i not in focus),
                  ci95=_intervals(quarters, dict(usd=cash, r=units), span=span),
                  largest_avoided_idx=avoided,
                  delta_without_largest_avoided_usd=delta+base[avoided].usd if avoided is not None else None,
                  stop_first_delta_usd=math.fsum(s*t.stop_first_usd for s, t in zip(signs, values)))
    return result


def compare(bars, starts, gross, controls, *, details=True):
    start, times = starts[0], bars.index
    tape = selection._net(gross)
    plans, shadow = adaptive.opportunities(bars, tape, controls)
    allowed = {i: admissions(d) for i, d in plans.items()}
    scored = {i: d for i, d in plans.items() if i >= start}
    focus = {i for i, d in scored.items() if d.get("state") == FOCUS}
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy(dtype=float)
    paths = {i: _path(tape[i], shadow[i], rows) for i in sorted(focus)
             if plans[i]["models"]["full"] and not shadow[i].marked}
    quarters = (_quarter(times[start]), _quarter(times[-1]))
    spans = list(zip(starts, starts[1:]+[len(bars)]))
    folds = [dict(first=str(times[a]), last=str(times[b-1]), strategies={},
                  focus=_summary([(plans[i], shadow[i]) for i in paths if a <= i < b])) for a, b in spans]
    portfolios, books, settled = {}, {}, {}
    for name in BOOKS:
        # Include warm-up orders, even the ones that occupy the first scored open.
        candidates = {i: pair for i, pair in tape.items() if name in allowed[i]}
        path, blocked = tp.portfolio(candidates, rows, times, start, controls, "two_early")
        fills = portfolios[name] = {i: f for i, f in path.items() if i >= start}
        stats = books[name] = tp._stats(fills, controls.lot_step)
        stats.update(eligible=sum(i >= start for i in candidates), portfolio_vetoes=blocked,
                     trades=[tp._record(f, times, controls.lot_step) for f in fills.values() if not f.marked])
        trades = settled[name] = stress._settle(stats, replay.EXTRA_COST)
        if not details:
            del stats["trades"]
        inside = [t for i, t in trades.items() if i in focus]
        stats.update(focus_n=len(inside), focus_hits=sum(fills[i].trade.tp1_hit for i in trades if i in focus),
                     focus_stress_usd=math.fsum(t.usd for t in inside) if inside else None)
        if trades:
            equity = np.cumsum([0.] + [t.usd for t in trades.values()])
            stats["stress_drawdown_usd"] = float(np.max(np.maximum.accumulate(equity)-equity))
        for fold, (a, b) in zip(folds, spans):
            part = [t for i, t in trades.items() if a <= i < b]
            fold["strategies"][name] = dict(n=len(part), stress_usd=math.fsum(t.usd for t in part) if part else None,
                                            stress_r=math.fsum(t.r for t in part) if part else None)
    comparisons = {f"{a}-{b}": _comparison(settled[b], settled[a], focus, quarters)
                   for a, b in (("adjust", "full"), ("skip", "full"), ("state", "full"), ("skip", "adjust"))
                   if settled[a] or settled[b]}
    out = dict(inputs=dict(first_test=str(times[start]), last=str(times[-1]), test_bars=len(bars)-start,
                           entry_model="fresh.both_net", exit_model="two_early", entry_controls=controls.metadata(),
                           lot_step=controls.lot_step, max_concurrent=1, slippage_per_side=SLIPPAGE_TICKS,
                           extra_cost=replay.EXTRA_COST, focus=FOCUS, embargo_bars=selection.EMBARGO,
                           trend_er=adaptive.TREND_THRESHOLD, volatility_bars=adaptive.VOL_BARS,
                           quarter_draws=adaptive.DRAWS, seed=adaptive.SEED),
               net_eligible=len(scored), size_vetoes=dict(Counter(d["veto"] for d in scored.values() if d["veto"])),
               validation=_validation(scored, shadow, paths), strategies=books, comparisons=comparisons, folds=folds)
    if details:
        out["opportunities"] = [selection._record(i, tape[i], {**d, "range_gates": allowed[i]}, shadow.get(i),
                                                  portfolios) for i, d in scored.items()]
        for record in out["opportunities"]:
            if record["bar_idx"] in paths:
                record["path"] = paths[record["bar_idx"]]
    return out


def study(bars, daily, first_day, folds=5, *, controls=EntryControls(), details=True):
    if first_day is None:
        snap = adaptive.study(bars, daily, None, controls=controls)
        if "plan" in snap:
            snap["plan"]["range_gates"] = admissions(snap["plan"])
        return snap
    starts = replay.study_starts(bars, daily, first_day, folds, sources=True)
    tapes, _ = brackets.observe(bars, daily, starts[0])
    return compare(bars, starts, tapes["fresh", "both"], controls, details=details)


def main():
    parser = replay.cli_parser(__doc__)
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        try:
            bars, daily, controls = replay.cli_inputs(args)
            result = study(bars, daily, args.start, args.folds, controls=controls, details=args.json)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.preview or args.json:
        print(json.dumps(result, allow_nan=False, ensure_ascii=False))
        return
    v = result["validation"]
    g = v["focus"]
    print(f"高波幅震盪：已結算候選 {g['n']} | 未夠歷史 {v['focus_cold']} | 期末未平 {v['focus_pending']}")
    if g["n"]:
        print(f"模擬 TP1 {g['hits']}/{g['n']} | 加費後每筆 US${g['realized_usd']:+.2f}")
        for name, m in g["models"].items():
            print(f"{name}: TP1 {m['predicted_p']:.2%} | Brier {m['brier']:.5f} | "
                  f"預測 US${m['predicted_usd']:+.2f} | 計劃 R 均方誤差 {m['mse_planned_r']:.5f}")
    for name, book in result["strategies"].items():
        if book["n"]:
            print(f"{name}: 單倉 {book['n']} 筆（高波幅震盪 {book['focus_n']}）| "
                  f"加費後 US${book['stress_usd']:+.2f} {book['stress_r']:+.2f}R")
        else:
            print(f"{name}: 無已平倉交易")


if __name__ == "__main__":
    main()
