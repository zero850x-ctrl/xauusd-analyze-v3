#!/usr/bin/env python3
"""Audit stress_ev.early from a full replay_selection.py --net-ev --json export.

All portfolios have already run independently. Keep their fills fixed: the
cost and concentration diagnostics below must never feed back into selection.
"""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import date
import gzip
import json
import math
import sys

import numpy as np

from xauusd_accounting import CONTRACT_MULTIPLIER


TARGET = "stress_ev.early"
REFERENCES = ("signal_ev.early", "ev_ready.early", "all.early")
DRAWS, SEED = 10_000, 20261230


def _quarter(stamp):
    day = date.fromisoformat(stamp[:10])  # UTC entry date, as in the replay folds
    return day.year * 4 + (day.month - 1) // 3


@dataclass(frozen=True)
class Settlement:
    quarter: int
    ounces: float
    r_per_dollar_per_oz: float
    usd: float
    r: float
    stop_first_usd: float


def _settle(book, extra):
    """The base fill has already paid both sides; only charge the extra once."""
    rows = {}
    for t in book["trades"]:
        i = t["bar_idx"]
        oz = t["position"] * CONTRACT_MULTIPLIER
        distance = abs(t["entry"] - t["stop"])  # engine R, not planned stop risk
        if i in rows or t["exit_reason"] == "End of data" or not (oz > 0 and distance > 0):
            raise ValueError("Expected unique closed trades with positive size and risk")
        rows[i] = Settlement(_quarter(t["entry_date"]), oz, 1 / distance,
                             t["pnl"] - extra * oz, t["rr"] - extra / distance,
                             (t["stop_first_r"] * distance - extra) * oz)
    if len(rows) != book["n"]:
        raise ValueError("Incomplete trade export")
    if rows and (round(math.fsum(t.usd for t in rows.values()), 2) != book["stress_usd"]
                 or round(math.fsum(t.r for t in rows.values()), 4) != book["stress_r"]):
        raise ValueError("Per-fill costs do not reconcile with the replay")
    return rows


def _candidates(opportunities):
    """Shadow observations overlap; report means, never portfolio sums."""
    groups = {"nonpositive": [], "marginal": [], "buffered": []}
    pending = 0
    for row in opportunities:
        gates = row.get("gates", ())
        if "ev_ready" not in gates:
            continue
        if row["shadow_pnl"] is None:
            pending += 1
            continue
        key = "buffered" if "stress_ev" in gates else "marginal" if "signal_ev" in gates else "nonpositive"
        e = row["ev"]
        groups[key].append((e["stress_usd"], row["shadow_pnl"] - e["extra_cost_usd"]))
    result = {"pending": pending}
    for key, group in groups.items():
        n = len(group)
        result[key] = dict(n=n, predicted_usd=math.fsum(p for p, _ in group)/n if n else None,
                           realized_usd=math.fsum(y for _, y in group)/n if n else None)
    return result


def _difference(base, target):
    common = base.keys() & target.keys()
    if any(base[i] != target[i] for i in common):
        raise ValueError("Matched early-BE orders must settle identically")
    added = target.keys() - base.keys()
    removed = base.keys() - target.keys()
    extra = math.fsum(target[i].usd for i in added)
    avoided = -math.fsum(min(0., base[i].usd) for i in removed)
    foregone = math.fsum(max(0., base[i].usd) for i in removed)
    return dict(matched=len(common), added=len(added), removed=len(removed),
                added_usd=extra, avoided_usd=avoided, foregone_usd=foregone,
                delta_usd=extra + avoided - foregone)


def analyze(report):
    meta = report["inputs"]
    if meta.get("ev_exit") != "two_early" or "opportunities" not in report:
        raise ValueError("Need a detailed --net-ev --json replay")
    books = report["strategies"]
    book = books[TARGET]
    extra = meta["extra_cost"]
    cost = 2 * meta["slippage_per_side"] + extra
    paths = {k: _settle(books[k], extra) for k in (TARGET, *REFERENCES)}
    target = paths[TARGET]
    entries = {row["bar_idx"]: row for row in report["opportunities"]}
    if len(entries) != report["net_eligible"]:
        raise ValueError("Incomplete opportunity export")
    for name, path in paths.items():
        gate = name.split(".")[0]
        for i, t in path.items():
            row = entries[i]
            if (gate not in row["gates"] or name not in row["filled_by"] or row["shadow_pnl"] is None
                    or not math.isclose(row["shadow_pnl"] - extra*t.ounces, t.usd, abs_tol=1e-8)):
                raise ValueError("Unexpected entry or disagreement with its two_early shadow")

    result = dict(inputs=meta, strategy=TARGET, cost_per_oz=cost, n=len(target),
                  pending=book["marks_excluded"], candidates=_candidates(entries.values()),
                  diagnostics=None, comparisons={}, quarters=[])
    if not target:
        return result

    # Draw the same UTC quarters for both books, including quiet quarters.
    first, last = _quarter(meta["first_test"]), _quarter(meta["last"])
    width = last - first + 1
    totals = {k: np.zeros(width) for k in paths}
    for name, path in paths.items():
        for t in path.values():
            if not first <= t.quarter <= last:
                raise ValueError("Entry outside the scoring window")
            totals[name][t.quarter-first] += t.usd
    counts = Counter(t.quarter for t in target.values())
    result["quarters"] = [
        dict(quarter=f"{q//4}-Q{q%4+1}", n=counts[q],
             stress_usd={k: float(v[q-first]) for k, v in totals.items()})
        for q in range(first, last+1)]
    draws = np.random.default_rng(SEED).integers(width, size=(DRAWS, width))

    def interval(values):
        if width < 2:
            return None
        return np.quantile(values[draws].sum(axis=1), [.025, .975]).tolist()

    quarters = totals[TARGET]
    for name in REFERENCES:
        delta = _difference(paths[name], target)
        delta["delta_usd_95"] = interval(quarters - totals[name])
        result["comparisons"][name] = delta

    usd = math.fsum(t.usd for t in target.values())
    r = math.fsum(t.r for t in target.values())
    # Solve USD(c)=0 and R(c)=0 separately: different orders have different risks.
    usd_limit = cost + usd / math.fsum(t.ounces for t in target.values())
    r_limit = cost + r / math.fsum(t.r_per_dollar_per_oz for t in target.values())
    best = max(target, key=lambda i: target[i].usd)
    best_q = int(quarters.argmax())
    result["diagnostics"] = dict(
        net_usd=book["net_usd"], net_r=book["net_r"], max_drawdown_r=book["max_drawdown_r"],
        stress_usd=usd, stress_r=r, stress_usd_95=interval(quarters), draws=DRAWS, seed=SEED,
        mean_predicted_usd=math.fsum(entries[i]["ev"]["stress_usd"] for i in target)/len(target),
        mean_realized_usd=usd/len(target), active_quarters=len(counts), positive_quarters=int((quarters > 0).sum()),
        best_entry=entries[best]["entry_date"] if target[best].usd > 0 else None,
        without_best_trade_usd=usd-max(0., target[best].usd),
        best_quarter=result["quarters"][best_q]["quarter"] if quarters[best_q] > 0 else None,
        without_best_quarter_usd=usd-max(0., float(quarters[best_q])),
        stop_first_usd=math.fsum(t.stop_first_usd for t in target.values()),
        break_even_cost_usd_per_oz=usd_limit, break_even_cost_r_per_oz=r_limit,
        headroom_per_oz=min(usd_limit, r_limit)-cost)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", nargs="?", default="-", help="R12 JSON, .json.gz, or - for stdin")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        if args.report == "-":
            report = json.load(sys.stdin)
        else:
            opener = gzip.open if args.report.endswith(".gz") else open
            with opener(args.report, "rt", encoding="utf-8-sig") as src:
                report = json.load(src)
        result = analyze(report)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"Expected replay_selection.py --net-ev --json output: {exc}")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return
    d = result["diagnostics"]
    if d is None:
        print(f"{TARGET}：無已平倉交易，未能評估")
        return
    print(f"{TARGET} | {result['n']} 筆 | 來回 US${result['cost_per_oz']:.2f}/oz "
          f"| {d['stress_r']:+.2f}R | US${d['stress_usd']:+.2f}")
    print(f"固定成交，扣除最大贏單 US${d['without_best_trade_usd']:+.2f} "
          f"| 扣除最佳季度 US${d['without_best_quarter_usd']:+.2f} "
          f"| R 同美元共同成本餘量 US${d['headroom_per_oz']:+.3f}/oz")
    for name, v in result["comparisons"].items():
        bounds = v["delta_usd_95"]
        ci = f" | 季度配對 95% [{bounds[0]:+.2f}, {bounds[1]:+.2f}]" if bounds else ""
        print(f"相對 {name} 加費後差額 US${v['delta_usd']:+.2f}{ci}")


if __name__ == "__main__":
    main()
