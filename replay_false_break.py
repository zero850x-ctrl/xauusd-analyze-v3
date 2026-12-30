#!/usr/bin/env python3
"""R16: early failed-break warnings. Offline only; no orders or ledger writes.

The unmodified R15 shadow supplies both training labels and counterfactuals.
Price-only observations from a short, independent feed are never trade P&L.
See references/false-breakout-2026-12-30.md for the locked experiment.
"""

import argparse
from collections import Counter
from contextlib import redirect_stdout
from datetime import date
from hashlib import sha256
from itertools import islice
import json
import math
from pathlib import Path
from statistics import median
import sys

import numpy as np
import pandas as pd

import replay_adaptive as adaptive
import replay_brackets as brackets
import replay_entries as replay
import replay_range_high as r15
import replay_selection as selection
import replay_tp1 as tp
import stress_ev_study as stress
import xauusd_entry as entry
from xauusd_accounting import DEFAULT_LOT_STEP, SLIPPAGE_TICKS, EntryControls


PRICE_HORIZON = 12
HOLDOUT = date(2026, 12, 23)
FORWARD = date(2026, 12, 31)
# Never label a different data export or a hand-picked subperiod as the original holdout.
PRICE_SNAPSHOTS = {
    (HOLDOUT, date(2026, 12, 27)): "faaf2bafba5aa8be59d9fd5584536d8397d8abfadd964c76e9beab3d1e7d2b5e",
    (date(2026, 12, 28), date(2026, 12, 29)): "b5a788c2bd797f42c2edda611b18df55e02b2ee53518bbab1f11c230f6080de3",
}
# Original R15 prefix plus the verified Nov 30 bridge and Dec 1–10 extension.
FROZEN_ROWS = 226701
FROZEN_SHA = "f2d4d80f76d7b3b12e00b7a63aee00686d866f0897db57df62ea724f86177658"


def detection(records):
    """Score against the untouched path. An unresolved warning is not a false alarm."""
    known = [r for r in records if r["result"] in ("failure", "success")]
    warned = [r for r in known if r["warning_bar"]]
    caught = [r for r in warned if r["result"] == "failure"]
    failures = sum(r["result"] == "failure" for r in known)
    if any(r["warning_bar"] >= r["event_bar"] for r in warned):
        raise ValueError("A warning must precede the resolving candle")

    # At close k compare only paths still alive and not previously warned.
    # A control may itself warn later. Do not count repeated controls as new trades.
    by_age, comparable, matched = [], [], 0.
    for k in range(1, entry.WAIT_BARS + 1):
        alerts = [r for r in warned if r["warning_bar"] == k]
        controls = [r for r in known if r["event_bar"] > k and
                    (not r["warning_bar"] or r["warning_bar"] > k)]
        misses = sum(r["result"] == "failure" for r in controls)
        if controls and alerts:
            comparable.extend(alerts)
            matched += len(alerts) * misses / len(controls)
        by_age.append(dict(bar=k, warnings=len(alerts), caught=sum(r["result"] == "failure" for r in alerts),
                           controls=len(controls), control_failures=misses))
    return dict(total=len(records), outcomes=dict(Counter(r["result"] for r in records)), n=len(known),
                warnings=len(warned), unscored_warnings=sum(bool(r["warning_bar"]) for r in records)-len(warned),
                caught=len(caught), false_alarms=len(warned)-len(caught), missed=failures-len(caught),
                precision=tp._rate(len(caught), len(warned)), recall=tp._rate(len(caught), failures),
                median_lead_bars=median(r["event_bar"]-r["warning_bar"] for r in caught) if caught else None,
                comparable=len(comparable), matched_precision=tp._mean(r["result"] == "failure" for r in comparable),
                matched_control_failure=tp._rate(matched, len(comparable)), by_age=by_age)


def _warning_time(times, i, age):
    # The index labels the open, not the time at which its close becomes known.
    return str(times[i+age-1] + entry.BAR) if age else None


def price_path(event, rows, times):
    """Unfiltered diagnostic: independent ±1 signal ATR from the executable open."""
    i, warning = event.index + 1, None
    op = float(rows[i, 3])
    result, resolved = "timeout", None
    for age in range(1, PRICE_HORIZON + 1):
        j = i + age - 1
        if j == len(rows):
            result = "pending"
            break
        if times[j] - times[j-1] != entry.BAR:
            result = "gap"
            break
        high, low, close, _ = rows[j]
        up, down = high >= op + event.atr, low <= op - event.atr
        if up or down:
            resolved = age
            favorable = up if event.sign > 0 else down
            result = "ambiguous" if up and down else "success" if favorable else "failure"
            break
        if warning is None and tp.early_return(event, age, close):
            warning = age
    return dict(signal=str(times[i-1]), entry=str(times[i]), side=event.order, level=event.level,
                quote=op, atr=event.atr, warning_bar=warning, warning_at=_warning_time(times, i, warning),
                result=result, event_bar=resolved)


def price_study(bars, first_day):
    """Each feed warms up on its own candles. Never splice prices or pool returns."""
    import backtest as bt

    times = bars.index
    if not times.equals(times.floor("30min")) or (times[1:]-times[:-1]).min() != entry.BAR:
        raise ValueError("Expected M30 quotes")
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy(dtype=float)
    start = int(times.searchsorted(pd.Timestamp(first_day, tz="UTC")))
    first_signal = max(start, bt.WARMUP_BARS)
    if first_signal >= len(bars):
        raise ValueError("No candles after warm-up in the requested interval")
    records, rejected = [], Counter()
    for event in entry.range_breaks(bars):
        if event.index < first_signal:
            continue
        i = event.index + 1
        if times[i]-times[i-1] != entry.BAR:
            rejected["gap"] += 1
        elif event.sign * (rows[i, 3]-event.level) <= 0:
            rejected["already_back"] += 1
        else:
            records.append(price_path(event, rows, times))
    return dict(mode="price_only", first_signal_from=str(times[first_signal]), window_bars=len(bars)-start,
                extra_warmup=first_signal-start, horizon=PRICE_HORIZON, rejected=dict(rejected),
                validation=detection(records), observations=records)


def _book(fills, blocked, eligible, times, step, details):
    stats = tp._stats(fills, step)
    stats.update(eligible=eligible, portfolio_vetoes=blocked,
                 trades=[tp._record(f, times, step) for f in fills.values() if not f.marked],
                 warnings=sum(bool(f.warning_bar) for f in fills.values()),
                 awaiting_open=sum(bool(f.warning_bar) and f.marked for f in fills.values()))
    settled = stress._settle(stats, replay.EXTRA_COST)
    if not details:
        del stats["trades"]
    equity = np.cumsum([0.] + [t.usd for t in settled.values()])
    stats["stress_drawdown_usd"] = float(np.max(np.maximum.accumulate(equity)-equity)) if settled else None
    return stats, settled


def _difference(base, other, pending, alerts, span):
    """An earlier exit can alter a shared fill AND free the slot for another order."""
    indices = sorted((base.keys() | other.keys()) - pending)
    common = (base.keys() & other.keys()) - pending
    added = (other.keys() - base.keys()) - pending
    removed = (base.keys() - other.keys()) - pending

    def change(i, field):
        return getattr(other.get(i), field, 0.) - getattr(base.get(i), field, 0.)

    cash = {i: change(i, "usd") for i in indices}
    changed = [i for i in indices if abs(cash[i]) > 1e-9 or abs(change(i, "r")) > 1e-9]
    quarters = [(base.get(i) or other[i]).quarter for i in changed]
    ci = r15._intervals(quarters, dict(usd=[cash[i] for i in changed],
                                      r=[change(i, "r") for i in changed]), span=span)
    best = max(changed, key=cash.get, default=None)
    total = math.fsum(cash.values())
    return dict(matched=len(common), added=len(added), removed=len(removed), pending_indices=sorted(pending),
                improved_usd=math.fsum(max(0., cash[i]) for i in common),
                worse_usd=math.fsum(min(0., cash[i]) for i in common),
                added_usd=math.fsum(cash[i] for i in added), removed_usd=math.fsum(cash[i] for i in removed),
                delta_usd=total if indices else None,
                delta_r=math.fsum(change(i, "r") for i in indices) if indices else None,
                changed_quarters=len(set(quarters)), ci95=ci,
                alert_quarters=len({base[i].quarter for i in changed if i in common and i in alerts}),
                best_index=best if best is not None and cash[best] > 0 else None,
                without_best_usd=total-max(0., cash[best]) if best is not None else None)


def _assessment(books, delta):
    a, b = books["full"], books["early"]
    if min(a["n"], b["n"]) < 30 or delta["alert_quarters"] < 4 or delta["pending_indices"]:
        return "insufficient"
    passed = (b["stress_usd"] > 0 and b["stress_r"] > 0 and
              all(v is not None and v[0] > 0 for v in delta["ci95"].values()) and
              b["stress_drawdown_usd"] <= a["stress_drawdown_usd"])
    return "criteria_met" if passed else "criteria_not_met"


def compare(bars, start, gross, controls=EntryControls(), *, details=True):
    times = bars.index
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy(dtype=float)
    tape = selection._net(gross)
    plans, shadow = adaptive.opportunities(bars, tape, controls)
    ready = {i for i, d in plans.items() if "ev_ready" in d.get("gates", ())}
    focus = {i for i in ready if plans[i]["state"] == r15.FOCUS}
    admitted = {i for i in ready if "full" in plans[i]["accepted"]}
    # Force each prospective warning path separately. No availability or alarm
    # information is passed back to the entry estimator or the baseline engine.
    watched, _ = tp.portfolio(tape, rows, times, start, controls, "two_early",
                              fixed=ready, watch_indices=ready)
    fills, books, settled = {}, {}, {}
    for name, candidates, watch in (("full", admitted, ()), ("early", admitted, focus),
                                     ("skip", admitted-focus, ()), ("all_early", admitted, admitted)):
        orders = {i: tape[i] for i in candidates}
        path, blocked = tp.portfolio(orders, rows, times, start, controls, "two_early", watch_indices=watch)
        fills[name] = {i: f for i, f in path.items() if i >= start}
        books[name], settled[name] = _book(fills[name], blocked, sum(i >= start for i in candidates),
                                           times, controls.lot_step, details)
    span = (r15._quarter(times[start]), r15._quarter(times[-1]))
    comparisons = {}
    for name in ("early", "skip", "all_early"):
        pending = {i for k in ("full", name) for i, f in fills[k].items() if f.marked}
        alerts = {i for i, f in fills[name].items() if f.warning_bar}
        comparisons[name+"-full"] = _difference(settled["full"], settled[name], pending, alerts, span)

    records = {}
    for i in sorted(ready):
        if i < start:
            continue
        f, w = shadow[i], watched[i]
        result = "pending" if f.marked else "success" if f.first_bar else "failure"
        records[i] = dict(result=result, event_bar=None if f.marked else f.first_bar or f.trade.bars_held,
                          warning_bar=w.warning_bar, warning_at=_warning_time(times, i, w.warning_bar),
                          exit_if_watched=None if w.marked else str(w.trade.exit_date),
                          delta_if_watched_usd=None if f.marked or w.marked else w.trade.total_pnl-f.trade.total_pnl)

    def score(indices):
        return detection([v for i, v in records.items() if i in indices])

    full = fills["full"].keys()
    result = dict(mode="strategy", first_test=str(times[start]), window_bars=len(times)-start,
                  validation=dict(ready=score(ready), focus=score(focus), full=score(full),
                                  full_focus=score(full & focus)),
                  strategies=books, comparisons=comparisons,
                  sample_check=_assessment(books, comparisons["early-full"]))
    if details:
        result["opportunities"] = [
            {**selection._record(i, tape[i], d, shadow.get(i), fills), "warning_test": records.get(i)}
            for i, d in plans.items() if i >= start]
    return result


def study(bars, daily, first_day, *, controls=EntryControls(), details=True):
    start = replay.study_starts(bars, daily, first_day, 1, sources=True)[0]
    if first_day >= HOLDOUT:
        start += 1  # i-1 (the breakout) must itself belong to the new period.
    if start >= len(bars):
        raise ValueError("No post-signal open in the requested window")
    tapes, _ = brackets.observe(bars, daily, start)
    return compare(bars, start, tapes["fresh", "both"], controls, details=details)


def prefix_sha(path, rows):
    """Freeze exactly the header and the scored prefix, not later dates in the file."""
    with open(path, "rb") as stream:
        return sha256(b"".join(islice(stream, rows+1))).hexdigest()


def check_forward(path, times, previous=None):
    """A date alone cannot turn a revised, abbreviated or recycled sample into a forward run."""
    if len(times) <= FROZEN_ROWS or times[-1].date() < FORWARD or prefix_sha(path, FROZEN_ROWS) != FROZEN_SHA:
        raise ValueError("Need the locked same-source history extended through the forward window")
    extension = times[FROZEN_ROWS-1:]
    if (extension[1:] - extension[:-1] > pd.Timedelta(days=4)).any():
        raise ValueError("Unverified gap in appended history")
    if previous is not None:
        old = previous["inputs"]
        if (old["phase"] != "forward" or not FROZEN_ROWS < old["rows"] < len(times)
                or str(times[old["rows"]-1]) != old["last"]
                or times[old["rows"]-1].date() >= times[-1].date()
                or old["prefix_sha256"] != prefix_sha(path, old["rows"])):
            raise ValueError("No new candles or changed prior forward history")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, type=Path, help="UTC M30 candle starts from one source")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--start", type=date.fromisoformat, help="Replay only; first scored UTC day")
    mode.add_argument("--forward", action="store_true", help=f"Locked prospective cohort from {FORWARD}")
    parser.add_argument("--through", required=True, type=date.fromisoformat, help="Last complete UTC date")
    parser.add_argument("--previous", type=Path, help="Prior cumulative --forward --json report to extend")
    parser.add_argument("--price-only", action="store_true", help="Independent ±1 ATR diagnostic, no trading")
    parser.add_argument("--risk-usd", type=float, choices=(20.,), help="Development sizing sensitivity only")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(preview=False, policy="baseline", lot_step=DEFAULT_LOT_STEP)
    args = parser.parse_args()
    first = FORWARD if args.forward else args.start
    if first > args.through or (args.previous and not args.forward):
        parser.error("Invalid dates or --previous without --forward")
    if (args.forward and args.price_only) or (args.risk_usd and (args.price_only or args.forward)):
        parser.error("The forward test requires the frozen strategy and tier sizes")
    with redirect_stdout(sys.stderr):
        try:
            bars, daily, controls = replay.cli_inputs(args)
            if bars.index[-1].date() != args.through:
                raise ValueError("The requested final date is not present")
            digest = prefix_sha(args.csv, len(bars))
            phase = "replay"
            if args.forward:
                prev = json.loads(args.previous.read_text(encoding="utf-8-sig")) if args.previous else None
                if args.previous and not isinstance(prev, dict):
                    raise ValueError("Expected a previous forward report")
                check_forward(args.csv, bars.index, prev)
                phase = "forward"
            elif args.price_only and PRICE_SNAPSHOTS.get((first, args.through)) == digest:
                phase = "historical_holdout"
            result = (price_study(bars, first) if args.price_only else
                      study(bars, daily, first, controls=controls, details=args.json))
            result["inputs"] = dict(phase=phase, first=str(first), last=str(bars.index[-1]), rows=len(bars),
                                    prefix_sha256=digest, warning_bars=entry.WAIT_BARS,
                                    risk_usd=args.risk_usd, cost_per_oz=None if args.price_only else
                                    2*SLIPPAGE_TICKS+replay.EXTRA_COST)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            parser.error(str(exc))
    if args.json:
        print(json.dumps(result, allow_nan=False, ensure_ascii=False))
        return
    print(f"{phase} | {first} → {args.through} | {result['mode']}")
    v = result["validation"] if args.price_only else result["validation"]["full_focus"]
    print(f"可評分 {v['n']}/{v['total']} | 預警 {v['warnings']} | 捉到 {v['caught']} | "
          f"誤報 {v['false_alarms']} | 漏報 {v['missed']} | 未評分預警 {v['unscored_warnings']}")
    if not args.price_only:
        for name, book in result["strategies"].items():
            pnl = f"US${book['stress_usd']:+.2f} {book['stress_r']:+.2f}R" if book["n"] else "未能評估"
            print(f"{name}: 已平倉 {book['n']} | 加費後 {pnl} | 待下一開市 {book['awaiting_open']}")
        label = "前瞻驗收" if args.forward else "歷史數值檢查（唔屬前瞻驗證）"
        print(f"{label}：{result['sample_check']}")


if __name__ == "__main__":
    main()
