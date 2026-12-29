#!/usr/bin/env python3
"""Offline M30 TP1 selection. Keep the R9 price gates and R10 hybrid controls.

Estimate whether a completed signal adds information beyond barrier geometry.
Score every executable opportunity, including those missed due to exposure.
Only independent single-position books count as portfolio returns.
"""

import copy
import json
import math
import sys
from collections import Counter, deque
from contextlib import redirect_stdout
from decimal import Decimal

import numpy as np

import replay_brackets as brackets
import replay_entries as replay
import replay_tp1 as tp
import walkforward_entry as wf
import xauusd_entry as entry
from xauusd_accounting import EntryControls, PRICE_SCALE, SLIPPAGE_TICKS, price_units


GATES = ("all", "ready", "geometry", "signal")
EXITS = {"two": "two", "early": "two_early"}
EMBARGO = 100  # observed bars; even a fast hit waits the full holding period
RIDGE = 5.
FEATURES = ("log_odds", "log_distance", "close_location", "efficiency", "extension")


def features(bars, trade, event):
    """Nothing from the fill candle except the already quoted entry."""
    j, sign = event.index, event.sign
    if j < 21 or j+1 != trade.bar_idx or trade.side != event.order:
        raise ValueError("Expected the preceding signal candle and 21 earlier closes")
    high, low = float(bars.High.iat[j]), float(bars.Low.iat[j])
    location = sign * (2*event.close-high-low)/(high-low) if high > low else 0.
    closes = bars.Close.iloc[j-21:j].to_numpy(dtype=float)
    travel = float(np.abs(np.diff(closes)).sum())
    drift = sign * float(closes[-1]-closes[0])/travel if travel else 0.
    q, sl, target = map(price_units, (trade.quoted_entry, trade.stop_price, trade.tp1_price))
    loss, gain = sign*(q-sl), sign*(target-q)
    if loss <= 0 or gain <= 0 or trade.atr <= 0:
        raise ValueError("Invalid barrier geometry")
    # Driftless first-passage odds are a starting point, not a win forecast.
    distance = math.log(gain / PRICE_SCALE / trade.atr / 2)
    extension = event.distance(trade.quoted_entry)
    if not all(map(math.isfinite, (distance, location, drift, extension, travel))):
        raise ValueError("Non-finite signal feature")
    return (math.log(loss/gain), max(-1., min(1., distance)), location, drift, min(1., extension))


def _fit_predict(x, y, current, width):
    """Penalized Bernoulli likelihood with fixed log-odds offset and no tuning."""
    design = np.ones((len(x), width))
    design[:, 1:] = x[:, 1:width]
    penalty = np.eye(width)*RIDGE
    penalty[0, 0] = 1.
    beta = np.zeros(width)
    for _ in range(60):
        z = x[:, 0] + design @ beta
        p = np.exp(-np.logaddexp(0., -z))
        gradient = design.T @ (p-y) + penalty @ beta
        hessian = design.T @ ((p*(1-p))[:, None]*design) + penalty
        step = np.linalg.solve(hessian, gradient)
        # Limit Newton steps in log-odds space, particularly on one-sided histories.
        beta -= step / max(1., float(np.abs(design @ step).max()))
        if np.abs(step).max() < 1e-10:
            break
    else:
        raise ValueError("TP1 model did not converge")
    z = current[0] + beta[0] + np.dot(current[1:width], beta[1:])
    return float(np.exp(-np.logaddexp(0., -z)))


def forecast(vector, past, labels):
    """Apply the SAME historical hit-rate hurdle to price-only and full forecasts."""
    n = len(labels)
    if n < tp.MIN_PAST:
        return dict(train_n=n, prior=None, geometry=None, signal=None, gates=["all"])
    x, y = np.asarray(past, dtype=float), np.asarray(labels, dtype=float)
    prior = (sum(labels)+1)/(n+2)
    estimates = {"geometry": _fit_predict(x, y, vector, 2),
                 "signal": _fit_predict(x, y, vector, len(FEATURES))}
    gates = ["all", "ready"] + [k for k, value in estimates.items() if value >= prior]
    return dict(train_n=n, prior=prior, **estimates, gates=gates)


def _plan(t, controls):
    """Size a fresh order before filtering. Never round up to two steps."""
    reason = t.prepare_entry(controls)
    if reason:
        return {"veto": reason}
    units = tp.lot_units(t.position_size, controls.lot_step)
    if units is None or units < 2:
        return {"veto": "off_grid" if units is None else "one_step", "lots": t.position_size}
    first, second, _ = tp.two_stage_units(units)
    step = Decimal(str(controls.lot_step))
    return dict(veto="", lots=t.position_size, tp1_lots=float(step*first), tp2_lots=float(step*second))


def opportunities(bars, tape, controls, *, preview=False):
    """Shadow labels may overlap. They are not tradable portfolio P&L.

    Every price- and size-qualified candidate trains both models, regardless of
    any filter, current position or cooldown. Release labels in entry order,
    after 100 candles, not in the order in which winners/losers resolve.
    """
    import backtest as bt

    replay._check_settings()
    if bt.MAX_BARS_HELD != EMBARGO or bt.TRADE_COOLDOWN != 6:
        raise ValueError("Expected the R10 hold limit and cooldown")
    end = len(bars)-int(preview)
    rows = bars[["High", "Low", "Close", "Open"]].iloc[:end].to_numpy(dtype=float)
    decisions, shadow = {}, {}
    queue, past, labels = deque(), [], []
    latest = None
    for i in sorted(tape):
        template, event = tape[i]
        if template.bar_idx != i or template.entry_date != bars.index[i]:
            raise ValueError("Candidate does not match its opening bar")
        t = copy.copy(template)
        plan = _plan(t, controls)
        decisions[i] = plan
        if plan["veto"]:
            continue
        while queue and queue[0][0]+EMBARGO <= i:
            latest, vector = queue.popleft()
            f = shadow[latest]
            if f.marked or f.trade.exit_date >= bars.index[i]:
                raise ValueError("An outcome is unavailable at the forecast open")
            past.append(vector)
            labels.append(int(f.trade.tp1_hit))
        vector = features(bars, t, event)
        plan.update(forecast(vector, past, labels), latest_train_idx=latest,
                    features=dict(zip(FEATURES, vector)))
        if i < end:
            shadow[i] = tp.simulate(t, rows, bars.index, "two_early", controls.lot_step)
            queue.append((i, vector))
    return decisions, shadow


def _validation(decisions, shadow, start):
    """Compare on identical pre-exposure observations, not selected fills."""
    scored = {i: f for i, f in shadow.items() if i >= start and "ready" in decisions[i]["gates"]}
    known = [i for i, f in scored.items() if f.first_bar or not f.marked]
    scores = {}
    for name in ("prior", "geometry", "signal"):
        scores[name] = {
            "brier": tp._mean((decisions[i][name] - int(scored[i].trade.tp1_hit))**2 for i in known),
            "predicted": tp._mean(decisions[i][name] for i in known),
        }
    groups = {}
    for gate in ("ready", "geometry", "signal"):
        group = [f for i, f in scored.items() if gate in decisions[i]["gates"]]
        groups[gate] = {**tp._reach(group),
                        "mean_net_tp1": tp._mean(f.terms["rr_tp1_net"] for f in group),
                        "mean_planned_r": tp._mean(f.planned_r for f in group if not f.marked)}
    overlap = {"both": [], "signal_only": [], "geometry_only": [], "neither": []}
    for i, f in scored.items():
        gates = decisions[i]["gates"]
        if "signal" in gates:
            overlap["both" if "geometry" in gates else "signal_only"].append(f)
        else:
            overlap["geometry_only" if "geometry" in gates else "neither"].append(f)
    groups.update({name: tp._reach(members) for name, members in overlap.items()})
    return {"observed": len(known), "forecasts": scores, "opportunities": groups}


def difference(base, alternative):
    """Do not count missed profit or saved losses a second time in portfolio P&L."""
    a, b = tp._closed(base), tp._closed(alternative)
    result = brackets._difference(a, b)
    removed = [a[i] for i in a.keys()-b.keys()]
    for field, unit in (("rr_achieved", "r"), ("total_pnl", "usd")):
        amounts = [getattr(t, field) for t in removed]
        result["foregone_"+unit] = math.fsum(v for v in amounts if v > 0)
        result["avoided_"+unit] = -math.fsum(v for v in amounts if v < 0)
    result["removed_tp1"] = sum(t.tp1_hit for t in removed)
    return result


def _record(i, pair, decision, f, portfolios):
    t, event = pair
    settled = f and not f.marked
    return {**decision, "bar_idx": i, "entry_date": str(t.entry_date), "side": t.side,
            "quote": t.quoted_entry, "stop": t.stop_price, "tp1": t.tp1_price,
            "tp2": t.tp2_price, "atr": t.atr, "rr_tp1_net": brackets._terms(t)["rr_tp1_net"],
            "signal_date": str(t.signal_date), "level": event.level,
            "filled_by": [name for name, fills in portfolios.items() if i in fills],
            "observed_tp1": None if f is None or (f.marked and not f.first_bar) else f.trade.tp1_hit,
            "shadow_exit": str(f.trade.exit_date) if settled else None,
            "shadow_r": f.trade.rr_achieved if settled else None,
            "shadow_pnl": f.trade.total_pnl if settled else None}


def _net(gross):
    return {i: pair for i, pair in gross.items() if brackets._terms(pair[0])["net_pass"]}


def compare(bars, starts, gross, controls, *, details=True):
    """One source and bracket, one fixed gate decision, independent exit books."""
    start, times = starts[0], bars.index
    tape = _net(gross)
    decisions, shadow = opportunities(bars, tape, controls)
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy(dtype=float)
    spans = list(zip(starts, starts[1:]+[len(bars)]))
    windows = [{"first": str(times[a]), "last": str(times[b-1]), "test": {}} for a, b in spans]
    portfolios, results = {}, {}

    def run(name, candidates, rule):
        path, blocked = tp.portfolio(candidates, rows, times, start, controls, rule)
        fills = {i: f for i, f in path.items() if i >= start}
        portfolios[name] = fills
        stats = tp._stats(fills, controls.lot_step)
        stats.update(eligible=sum(i >= start for i in candidates), portfolio_vetoes=blocked)
        if details:
            stats["trades"] = [tp._record(f, times, controls.lot_step) for f in fills.values() if not f.marked]
        for w, (a, b) in zip(windows, spans):
            trades = [f.trade for i, f in fills.items() if a <= i < b]
            w["test"][name] = {**wf.score(trades), **replay.settlement_stats(wf.realized(trades))}
        results[name] = stats

    # The two R10 references retain their original sizing and single-step fallback.
    run("hybrid", tape, "hybrid")
    run("lot_thirds", {i: t for i, t in tape.items() if decisions[i]["veto"] != "off_grid"}, "lot_thirds")
    for gate in GATES:
        candidates = {i: t for i, t in tape.items() if gate in decisions[i].get("gates", ())}
        for suffix, rule in EXITS.items():
            name = f"{gate}.{suffix}"
            run(name, candidates, rule)
            fills = portfolios[name]
            stats = results[name]
            refs = ["hybrid", "lot_thirds"]
            if gate != "all":
                refs.append("all."+suffix)
            if gate in ("geometry", "signal"):
                refs.append("ready."+suffix)
            if gate == "signal":
                refs.append("geometry."+suffix)
            if suffix == "early":
                refs.append(gate+".two")
                # Shadow outcomes force *exactly* the non-early book's entries.
                stats["same_entries"] = tp._paired(portfolios[gate+".two"], shadow)
            stats["comparisons"] = {ref: difference(portfolios[ref], fills) for ref in refs}

    scored = {i: d for i, d in decisions.items() if i >= start}
    result = {
        "inputs": dict(first_test=str(times[start]), last=str(times[-1]), test_bars=len(bars)-start,
                       entry_controls=controls.metadata(), lot_step=controls.lot_step,
                       slippage_per_side=SLIPPAGE_TICKS, extra_cost=replay.EXTRA_COST,
                       min_history=tp.MIN_PAST, embargo_bars=EMBARGO, ridge=RIDGE, max_concurrent=1),
        "net_eligible": len(scored),
        "size_vetoes": dict(Counter(d["veto"] for d in scored.values() if d["veto"])),
        "cold_start": sum(d.get("train_n", tp.MIN_PAST) < tp.MIN_PAST for d in scored.values()),
        "validation": _validation(decisions, shadow, start), "strategies": results, "folds": windows,
    }
    if details:
        result["opportunities"] = [_record(i, tape[i], d, shadow.get(i), portfolios)
                                   for i, d in scored.items()]
    return result


def study(bars, daily, first_day, folds=5, *, controls=EntryControls(), source="fresh",
          bracket="both", details=True):
    name = f"{source}.{bracket}_net"
    if first_day is not None:
        starts = replay.study_starts(bars, daily, first_day, folds, sources=True)
        tapes, _ = brackets.observe(bars, daily, starts[0])
        result = compare(bars, starts, tapes[source, bracket], controls, details=details)
        result["inputs"]["entry_model"] = name
        return result

    # Shadow only. Do not use any high, low or close of the current candle.
    i = len(bars)-1
    snap = brackets.observe(bars, daily, i, preview=True, controls=controls)
    signal = snap["signals"][source]
    plan = signal["brackets"][bracket] if isinstance(signal, dict) else {"net_status": signal}
    if isinstance(signal, dict):
        plan.update({key: signal[key] for key in ("side", "signal_bar", "level", "atr")})
    status = plan["net_status"]
    # The R9 BE examples assume thirds, which do not apply to this plan.
    for key in ("tp1_then_be", "tp2_then_be"):
        plan.pop(key, None)
    if status == "eligible_before_exposure":
        tapes, _ = brackets.observe(bars, daily, i)
        tape = _net(tapes[source, bracket])
        decisions, _ = opportunities(bars, tape, controls, preview=True)
        d = decisions[i]
        plan.update(d)
        if d["veto"]:
            status = d["veto"]
        else:
            t = tape[i][0]
            sign = 1 if t.side == "BUY" else -1
            trigger = price_units(t.quoted_entry) + sign * (brackets.ROUND_TRIP + price_units(plan["loss_per_oz"]))
            plan["early_be_close"] = trigger / PRICE_SCALE
            plan["be_trigger"] = (price_units(t.quoted_entry) + sign*brackets.ROUND_TRIP) / PRICE_SCALE
            if "ready" not in d["gates"]:
                status = "insufficient_history"
            elif "signal" not in d["gates"]:
                status = "below_prior_rate"
    return dict(as_of_open=str(bars.index[i]), entry_model=name, shadow_only=True,
                signal_early_status=status, plan=plan)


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
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    v = result["validation"]
    print(f"{result['inputs']['entry_model']} | 開市淨比過關 {result['net_eligible']} "
          f"| 手數拒單 {sum(result['size_vetoes'].values())} | 歷史不足 {result['cold_start']}")
    if v["observed"]:
        print(f"逐次驗證 {v['observed']} 筆 | Brier（越低越好）",
              " / ".join(f"{k} {s['brier']:.4f}" for k, s in v["forecasts"].items()))
    for name, s in result["strategies"].items():
        if not s["n"]:
            print(f"{name}: 無已平倉交易")
            continue
        print(f"{name}: TP1 {s['tp1_hits']}/{s['n']} ({s['tp1_rate']:.1%}) | {s['net_r']:+.2f}R "
              f"| US${s['net_usd']:+.2f} | 加費 {s['stress_r']:+.2f}R | 回撤 {s['max_drawdown_r']:.2f}R")


if __name__ == "__main__":
    main()
