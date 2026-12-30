#!/usr/bin/env python3
"""Offline M30 test: does stale training history hurt TP1 and payoff forecasts?

Keep R13's fresh.both_net tape, two executable legs, early BE and stress gate.
Compare forecasts before exposure; replay the accepted orders independently.
"""

from __future__ import annotations

from collections import Counter
from contextlib import redirect_stdout
from dataclasses import dataclass
import json
import math
import sys

import numpy as np
import pandas as pd

import replay_brackets as brackets
import replay_entries as replay
import replay_selection as selection
import replay_tp1 as tp
import walkforward_entry as wf
from xauusd_accounting import CONTRACT_MULTIPLIER, EntryControls, SLIPPAGE_TICKS
from xauusd_diagnostics import TREND_THRESHOLD


MODELS = ("full", "roll36", "roll60", "state", "roll36_state")
PAIRS = (("roll36", "full"), ("roll60", "full"), ("state", "full"),
         ("roll36_state", "roll36"), ("roll36_state", "full"))
VOL_BARS = 960
DRAWS, SEED = 10_000, 20261230


def market_state(bars, i, efficiency):
    """Use only bars BEFORE the signal at i-1. No full-sample quantiles."""
    k = i - 2
    if k < VOL_BARS or not math.isfinite(efficiency):
        return None
    window = bars.iloc[k-VOL_BARS:k+1]
    relative = (window.ATR / window.Close).to_numpy(dtype=float)
    if not (np.isfinite(relative) & (relative > 0)).all():
        return None
    # R11 efficiency is the signed pre-signal ER20 in trade direction.
    trend = "trend" if abs(efficiency) >= TREND_THRESHOLD else "range"
    vol = "high" if relative[-1] > np.median(relative[:-1]) else "low"
    return f"{trend}.{vol}"


@dataclass(frozen=True)
class Observation:
    index: int
    time: pd.Timestamp
    vector: tuple
    state: str | None
    fill: tp.Fill


def _value(p, hit, miss, extra):
    return p * hit + (1 - p) * miss - extra


def _estimate(history, vector, state, ev, *, adapt=False):
    """Same ridge and payoff units as R12. State effects shrink to the pool."""
    if len(history) < tp.MIN_PAST:
        return None
    pooled, local = selection.PayoffHistory(), selection.PayoffHistory()
    match = []
    for obs in history:
        pooled.observe(obs.fill)
        match.append(state is not None and obs.state == state)
        if adapt and match[-1]:
            local.observe(obs.fill)
    if min(pooled.hits, pooled.misses) < selection.MIN_PER_OUTCOME:
        return None
    x = np.asarray([o.vector for o in history], dtype=float)
    y = np.asarray([o.fill.trade.tp1_hit for o in history], dtype=float)
    capture = pooled.second_capture / pooled.hits
    miss_r = pooled.miss_r / pooled.misses
    active = adapt and 0 < sum(match) < len(history)
    if active:
        # A single penalized same-state offset, not four independent small fits.
        x = np.column_stack((x, match))
        vector = (*vector, 1.)
        weight = tp.PRIOR_WEIGHT
        capture = (local.second_capture + weight * capture) / (local.hits + weight)
        miss_r = (local.miss_r + weight * miss_r) / (local.misses + weight)
    p = selection._fit_predict(x, y, vector, x.shape[1])
    hit = ev["tp1_net_usd"] + capture * ev["tp2_net_usd"]
    miss = miss_r * ev["stop_usd"]
    return dict(train_n=len(history), first_idx=history[0].index, last_idx=history[-1].index,
                hits=pooled.hits, matches=sum(match), adapted=active, p=p, hit_usd=hit, miss_usd=miss,
                stress_usd=_value(p, hit, miss, ev["extra_cost_usd"]))


def forecasts(history, now, vector, state, ev):
    """The equally sized older block is a diagnostic, never a trading rule."""
    left = now - pd.DateOffset(months=36)
    wide = now - pd.DateOffset(months=60)
    recent = [o for o in history if o.time >= left]
    five = [o for o in history if o.time >= wide]
    n = len(recent)
    old = history[-2*n:-n] if n and len(history) >= 2*n else []
    out = {}
    for name, rows, adapt in (("full", history, False), ("roll36", recent, False),
                              ("roll60", five, False), ("state", history, True),
                              ("roll36_state", recent, True), ("older_equal", old, False)):
        out[name] = _estimate(rows, vector, state, ev, adapt=adapt)
    return out, n


def opportunities(bars, tape, controls, *, preview=False):
    plans, shadow = selection.opportunities(bars, tape, controls, preview=preview, net_ev=True)
    # R12 releases a prefix in entry order. Never inspect a later fill to decide
    # whether it should enter a training set, even if it is already a quick win.
    order, history = iter(shadow), []
    for i, d in plans.items():
        if d["veto"]:
            continue
        while len(history) < d["train_n"]:
            j = next(order)
            if j + selection.EMBARGO > i:
                raise ValueError("Premature release of an outcome")
            f, prev = shadow[j], plans[j]
            if f.marked or f.trade.exit_date >= bars.index[i]:
                raise ValueError("Unsettled training observation")
            history.append(Observation(j, bars.index[j], tuple(prev["features"][k] for k in selection.FEATURES),
                                       prev["state"], f))
        if (history[-1].index if history else None) != d["latest_train_idx"]:
            raise ValueError("Training prefix diverged from R13")
        vector = tuple(d["features"][k] for k in selection.FEATURES)
        d["state"] = market_state(bars, i, d["features"]["efficiency"])
        models, n = forecasts(history, bars.index[i], vector, d["state"], d["ev"])
        full = models["full"]
        if ((full is not None) != ("ev_ready" in d["gates"]) or
                full and (full["p"] != d["signal"] or full["stress_usd"] != d["ev"]["stress_usd"])):
            raise ValueError("Expanding prediction diverged from R13")
        d.update(models=models, recent_n=n, older_n=len(history)-n)
        d["accepted"] = [k for k in MODELS if models[k] and models[k]["stress_usd"] > 1e-9]
        if ("full" in d["accepted"]) != ("stress_ev" in d["gates"]):
            raise ValueError("Expanding gate diverged from R13")
        if "full" in d["accepted"] and models["roll36"] is not None:
            d["accepted"].append("shared_full")
    return plans, shadow


def _paired_errors(quarters, loss, pairs):
    """Resample whole entry quarters. Divide by the sampled opportunity count."""
    offsets = np.asarray(quarters) - min(quarters)
    counts = np.bincount(offsets)
    draws = None
    if np.count_nonzero(counts) >= 4:
        draws = np.random.default_rng(SEED).integers(len(counts), size=(DRAWS, len(counts)))
        sizes = counts[draws].sum(axis=1)
        keep = sizes > 0
    comparisons = {}
    for a, b in pairs:
        result = {}
        for metric in ("brier", "mse_planned_r"):
            delta = loss[a][metric] - loss[b][metric]
            interval = None
            if draws is not None:
                sums = np.bincount(offsets, weights=delta)[draws].sum(axis=1)
                interval = np.quantile(sums[keep] / sizes[keep], [.025, .975]).tolist()
            result[metric] = dict(delta=float(delta.mean()), ci95=interval)
        comparisons[a + "-" + b] = result
    return comparisons


def _score(rows, models=MODELS, pairs=()):
    """Every model in this comparison sees exactly the same settled labels."""
    if not rows:
        return {"n": 0, "models": {}, "paired": {}}
    y = np.asarray([f.trade.tp1_hit for _, f in rows], dtype=float)
    outcome = np.asarray([f.trade.total_pnl-d["ev"]["extra_cost_usd"] for d, f in rows])
    risk = np.asarray([d["ev"]["stop_usd"] for d, _ in rows])
    quarters = [f.trade.entry_date.year*4 + (f.trade.entry_date.month-1)//3 for _, f in rows]
    scores, loss = {}, {}
    for name in models:
        predictions = [d["models"][name] for d, _ in rows]
        p = np.asarray([v["p"] for v in predictions])
        cash = np.asarray([v["stress_usd"] for v in predictions])
        loss[name] = {"brier": (p-y)**2, "mse_planned_r": ((cash-outcome)/risk)**2}
        scores[name] = dict(predicted_p=float(p.mean()), predicted_usd=float(cash.mean()),
                            bias_p=float((p-y).mean()), bias_usd=float((cash-outcome).mean()),
                            mae_usd=float(np.abs(cash-outcome).mean()),
                            mean_train_n=tp._mean(v["train_n"] for v in predictions),
                            adapted=sum(v["adapted"] for v in predictions),
                            **{k: float(v.mean()) for k, v in loss[name].items()})
    # Switch just one component to separate probability error from payout error.
    if "full" in models and "roll36" in models:
        for key, a, b in (("recent_p_only", "roll36", "full"), ("recent_payoff_only", "full", "roll36")):
            cash = np.asarray([_value(d["models"][a]["p"], d["models"][b]["hit_usd"],
                                      d["models"][b]["miss_usd"], d["ev"]["extra_cost_usd"]) for d, _ in rows])
            scores[key] = dict(mse_planned_r=float(np.mean(((cash-outcome)/risk)**2)),
                               predicted_usd=float(cash.mean()))
    return dict(n=len(rows), quarters=len(set(quarters)), hit_rate=float(y.mean()),
                realized_usd=float(outcome.mean()), zero_mse=float(np.mean((outcome/risk)**2)),
                models=scores, paired=_paired_errors(quarters, loss, pairs) if pairs else {})


def validation(plans, shadow, *, fold=False):
    eligible = [(d, shadow[i]) for i, d in plans.items() if not d["veto"]]
    closed = [(d, f) for d, f in eligible if not f.marked]
    common = [(d, f) for d, f in closed if all(d["models"][k] for k in MODELS)]
    changed = [(d, f) for d, f in common if d["older_n"]]
    if fold:
        return _score(changed)
    equal = [(d, f) for d, f in changed if d["models"]["older_equal"]]
    groups = {}
    for label in sorted({d["state"] or "unknown" for d, _ in changed}):
        groups[label] = _score([(d, f) for d, f in changed if (d["state"] or "unknown") == label])
    return dict(eligible=len(eligible), pending=len(eligible)-len(closed),
                coverage={k: sum(d["models"][k] is not None for d, _ in closed) for k in MODELS},
                common=_score(common), stale_test=_score(changed, pairs=PAIRS), by_state=groups,
                equal_n=_score(equal, ("roll36", "older_equal"), (("roll36", "older_equal"),)))


def compare(bars, starts, gross, controls, *, details=True):
    start, times = starts[0], bars.index
    tape = selection._net(gross)
    plans, shadow = opportunities(bars, tape, controls)
    scored = {i: d for i, d in plans.items() if i >= start}
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy(dtype=float)
    spans = list(zip(starts, starts[1:]+[len(bars)]))
    folds = [dict(first=str(times[a]), last=str(times[b-1]), strategies={},
                  stale_test=validation({i: d for i, d in scored.items() if a <= i < b}, shadow, fold=True))
             for a, b in spans]
    portfolios, books = {}, {}
    for name in ("full", "shared_full", *MODELS[1:]):
        candidates = {i: pair for i, pair in tape.items() if name in plans[i].get("accepted", ())}
        path, blocked = tp.portfolio(candidates, rows, times, start, controls, "two_early")
        fills = portfolios[name] = {i: f for i, f in path.items() if i >= start}
        stats = books[name] = tp._stats(fills, controls.lot_step)
        stats.update(eligible=sum(i >= start for i in candidates), portfolio_vetoes=blocked)
        model = "full" if name == "shared_full" else name
        settled = [(plans[i], f) for i, f in fills.items() if not f.marked]
        stats["forecast"] = _score(settled, (model,))
        if settled:
            equity = np.cumsum([0.] + [f.trade.total_pnl-d["ev"]["extra_cost_usd"] for d, f in settled])
            stats["stress_drawdown_usd"] = float(np.max(np.maximum.accumulate(equity) - equity))
        if details:
            stats["trades"] = [tp._record(f, times, controls.lot_step) for f in fills.values() if not f.marked]
        if name != "full":
            stats["base_cost_vs_full"] = selection.difference(portfolios["full"], fills)
        for fold, (a, b) in zip(folds, spans):
            trades = [f.trade for i, f in fills.items() if a <= i < b]
            closed = wf.realized(trades)
            cash = math.fsum(t.total_pnl - replay.EXTRA_COST*CONTRACT_MULTIPLIER*t.position_size for t in closed)
            fold["strategies"][name] = {**wf.score(trades), **replay.settlement_stats(closed),
                                         "stress_usd": round(cash, 2) if closed else None}
    out = dict(inputs=dict(first_test=str(times[start]), last=str(times[-1]), test_bars=len(bars)-start,
                           entry_model="fresh.both_net", exit_model="two_early", max_concurrent=1,
                           entry_controls=controls.metadata(), lot_step=controls.lot_step,
                           slippage_per_side=SLIPPAGE_TICKS, extra_cost=replay.EXTRA_COST,
                           embargo_bars=selection.EMBARGO, min_history=tp.MIN_PAST,
                           min_per_outcome=selection.MIN_PER_OUTCOME, ridge=selection.RIDGE,
                           months=[36, 60], trend_er=TREND_THRESHOLD, volatility_bars=VOL_BARS,
                           state_prior=tp.PRIOR_WEIGHT, quarter_draws=DRAWS, seed=SEED),
               net_eligible=len(scored), size_vetoes=dict(Counter(d["veto"] for d in scored.values() if d["veto"])),
               validation=validation(scored, shadow), strategies=books, folds=folds)
    if details:
        out["opportunities"] = [selection._record(i, tape[i], d, shadow.get(i), portfolios)
                                for i, d in scored.items()]
    return out


def study(bars, daily, first_day, folds=5, *, controls=EntryControls(), details=True):
    if first_day is not None:
        starts = replay.study_starts(bars, daily, first_day, folds, sources=True)
        tapes, _ = brackets.observe(bars, daily, starts[0])
        return compare(bars, starts, tapes["fresh", "both"], controls, details=details)

    i = len(bars)-1
    snap = brackets.observe(bars, daily, i, preview=True, controls=controls)["signals"]["fresh"]
    status = snap["brackets"]["both"]["net_status"] if isinstance(snap, dict) else snap
    result = dict(as_of_open=str(bars.index[i]), shadow_only=True, status=status)
    if status == "eligible_before_exposure":
        tapes, _ = brackets.observe(bars, daily, i)
        tape = selection._net(tapes["fresh", "both"])
        plans, _ = opportunities(bars, tape, controls, preview=True)
        plan = plans[i]
        if plan["veto"]:
            status = plan["veto"]
        elif plan["models"]["full"] is None:
            status = plan["ev"]["status"]
        elif not plan["accepted"]:
            status = "nonpositive_stress_ev"
        result.update(status=status, plan=selection._record(i, tape[i], plan, None, {}))
    return result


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
    print(f"共同預測 {v['common']['n']} 筆 | 實際剔除舊紀錄 {v['stale_test']['n']} 筆 | 未平倉剔除 {v['pending']}")
    for title, key in (("三年窗口對全歷史", "stale_test"), ("近期對等量舊紀錄", "equal_n")):
        s = v[key]
        if not s["n"]:
            print(f"{title}：樣本不足")
            continue
        print(f"{title}：{s['n']} 個候選 | TP1 {s['hit_rate']:.1%} | 加費後每筆 US${s['realized_usd']:+.2f}")
        for name, m in s["models"].items():
            if "brier" in m:
                print(f"  {name}: 預測 {m['predicted_p']:.1%} | Brier {m['brier']:.5f} | "
                      f"預測 US${m['predicted_usd']:+.2f} | 計劃 R 均方誤差 {m['mse_planned_r']:.5f}")
    for name, s in result["strategies"].items():
        if s["n"]:
            print(f"{name}: {s['n']} 筆 | 加費後 {s['stress_r']:+.2f}R US${s['stress_usd']:+.2f}")
        else:
            print(f"{name}: 無已平倉交易")


if __name__ == "__main__":
    main()
