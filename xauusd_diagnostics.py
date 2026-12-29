"""Entry-time features and realized trade diagnostics shared by paper and replay.

No market client, ledger writes or strategy selection. Run with --paper LOG for
a read-only breakdown of the two staged-exit books, not the separate S3 book.
"""

import argparse
import json
import math
import os
from collections import defaultdict
from datetime import datetime, timezone

from xauusd_accounting import HKT, is_experimental, trusted_closes


ER_PERIOD = 20
TREND_THRESHOLD = 0.30
UNKNOWN = "UNKNOWN"
REGIME_LABELS = {"UPTREND": "上升趨勢", "DOWNTREND": "下降趨勢", "RANGE": "震盪",
                 UNKNOWN: "未確認"}


def market_regime(closes):
    """Kaufman efficiency ratio on 20 changes *before* the signal candle.

    Never let the forming candle or the breakout being examined define its
    own trend. Bad history is unknown, not evidence of a ranging market.
    """
    unknown = {"market_regime": UNKNOWN, "efficiency_20": None}
    try:
        prices = [float(p) for p in closes[-ER_PERIOD - 2:-1]]
    except (TypeError, ValueError, OverflowError):
        return unknown
    if len(prices) != ER_PERIOD + 1 or not all(math.isfinite(p) and p > 0 for p in prices):
        return unknown
    change = prices[-1] - prices[0]
    path = math.fsum(abs(b - a) for a, b in zip(prices, prices[1:]))
    efficiency = abs(change) / path if path else 0.0
    regime = "RANGE"
    if efficiency >= TREND_THRESHOLD:
        regime = "UPTREND" if change > 0 else "DOWNTREND"
    return {"market_regime": regime, "efficiency_20": round(efficiency, 6)}


def entry_session(stamp):
    """Fixed, mutually exclusive HKT buckets, not DST-adjusted exchange hours."""
    if isinstance(stamp, str):
        if ":" not in stamp:
            return UNKNOWN
        try:
            stamp = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
        except ValueError:
            return UNKNOWN
    if not isinstance(stamp, datetime) or stamp != stamp:  # includes NaT
        return UNKNOWN
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    hour = stamp.astimezone(HKT).hour
    if 8 <= hour < 16:
        return "08-15 HKT"
    if 16 <= hour < 21:
        return "16-20 HKT"
    if hour >= 21 or hour < 5:
        return "21-04 HKT"
    return "05-07 HKT"


def update_excursions(previous, entry, is_sell, high, low, *, bar_open=None,
                      stop_hit=None, tp_first=None, fill_bar=False):
    """Update positive MFE/MAE distances in price units, before exit costs.

    A stop candle's full wicks can be AFTER the exit. Count only the open,
    any TP the fill model actually reached first and the stop (or gap open).
    On a limit fill + stop, the open may precede entry: count only the stop.
    """
    if previous is None:  # resumed an old position with no earlier measurements
        return None
    mfe, mae = previous
    if stop_hit is not None:
        op = bar_open if bar_open is not None and low <= bar_open <= high else None
        price = min(high, max(low, stop_hit))
        if op is not None:
            price = max(price, op) if is_sell else min(price, op)
        observed = [price]
        if not fill_bar and op is not None:
            observed.append(op)
        if tp_first is not None:
            observed.append(min(high, max(low, tp_first)))
        high, low = max(observed), min(observed)
    favorable, adverse = (entry - low, high - entry) if is_sell else (high - entry, entry - low)
    return max(mfe, favorable), max(mae, adverse)


def excursion_fields(distances, risk):
    """Always divide by initial risk, never the moving tail stop or remaining size."""
    if distances is None or risk <= 0 or not math.isfinite(risk):
        return dict(mfe=None, mae=None, mfe_r=None, mae_r=None)
    mfe, mae = distances
    return dict(mfe=round(mfe, 4), mae=round(mae, 4),
                mfe_r=round(mfe / risk, 4), mae_r=round(mae / risk, 4))


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def summarize(rows):
    """Equal weight per realized trade, including scratches. Unknown is not zero."""
    rs = [r["pnl_r"] for r in rows]
    n = len(rs)
    observed = [r for r in rows if all(_number(r.get(k)) and r[k] >= 0 for k in ("mfe_r", "mae_r"))]
    m = len(observed)
    total = math.fsum(rs)
    return {
        "n": n, "net_r": round(total, 4),
        "expectancy_r": round(total / n, 4) if n else None,
        "win_rate_pct": round(100 * sum(r > 0 for r in rs) / n, 1) if n else None,
        "excursion_n": m,
        "mean_mfe_r": round(math.fsum(r["mfe_r"] for r in observed) / m, 4) if m else None,
        "mean_mae_r": round(math.fsum(r["mae_r"] for r in observed) / m, 4) if m else None,
        "reached_1r_pct": round(100 * sum(r["mfe_r"] >= 1 for r in observed) / m, 1) if m else None,
    }


def entry_breakdown(rows):
    """Group realized outcomes by one dimension at a time, not mined combinations."""
    groups = {key: defaultdict(list) for key in ("pattern", "session", "direction", "regime")}
    valid = []
    for row in rows:
        if not _number(row.get("pnl_r")):
            continue
        valid.append(row)
        pattern = row.get("pattern") or UNKNOWN
        if row.get("entry_mode") in ("fib", "fib0786"):
            pattern = row["entry_mode"]  # price-labelled Fib swings are not unique patterns
        session = row.get("entry_session") or entry_session(row.get("seeded_time"))
        side = str(row.get("direction") or "").upper().split()
        direction = side[-1] if side and side[-1] in ("BUY", "SELL") else UNKNOWN
        groups["pattern"][pattern].append(row)
        groups["session"][session].append(row)
        groups["direction"][direction].append(row)
        groups["regime"][row.get("market_regime") or UNKNOWN].append(row)
    return {"overall": summarize(valid),
            **{key: {label: summarize(items) for label, items in sorted(group.items())}
               for key, group in groups.items()}}


def paper_breakdown(log):
    closed = list(trusted_closes(log))
    return {name: entry_breakdown(r for r in closed if is_experimental(r) == exp)
            for name, exp in (("live_mirror", False), ("experimental", True))}


def format_breakdown(profile):
    def line(label, stats):
        if not stats["n"]:
            return f"{label}: 無已平倉樣本"
        text = (f"{label}: n={stats['n']}  勝率 {stats['win_rate_pct']}%  "
                f"合計 {stats['net_r']:+.2f}R  每筆 {stats['expectancy_r']:+.3f}R")
        if stats["excursion_n"]:
            text += (f"  平均 MFE/MAE {stats['mean_mfe_r']:.2f}/{stats['mean_mae_r']:.2f}R"
                     f"  曾達 +1R {stats['reached_1r_pct']}% (n={stats['excursion_n']})")
        return text

    lines = [line("總計", profile["overall"])]
    for key, label in (("pattern", "形態"), ("session", "時段"), ("direction", "方向"), ("regime", "市況")):
        for group, stats in profile[key].items():
            lines.append(line(f"  {label} {group}", stats))
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only paper entry diagnostics")
    parser.add_argument("--paper", required=True, help="Path to paper_trade_log.json")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    with open(os.path.expanduser(args.paper), encoding="utf-8") as f:
        books = paper_breakdown(json.load(f))
    if args.json:
        print(json.dumps(books, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        for name, profile in books.items():
            print(f"[{name}]\n{format_breakdown(profile)}")
