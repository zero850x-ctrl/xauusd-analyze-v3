#!/usr/bin/env python3
"""
Walk-forward analysis (claude-fable-5-1 recommendation, 2026-09-08):
- 2 years H1 data (~730d) split train/test
- Per entry_mode: expectancy, PF, max drawdown, win rate, fill rate
- Real spread in backtest (SLIPPAGE_TICKS=0.15/side, 0.30 round-trip = live MART_COST_PER_OZ)
- Limit-fill verification ON: boundary/pullback/fib fill only on bar-touch

Default run_backtest mirrors the current push gate and drops limit modes.
Set LIMIT_MODE_PUSH=1 before running if this study needs those modes.

Daily window follows backtest.daily_mode() (default partial = live-equivalent).
BT_DAILY_MODE=legacy reproduces the 2026-09-08 look-ahead numbers.
`--json PATH` writes per-segment stats + run metadata.
"""
import sys, os, statistics, math
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backtest import (fetch_backtest_data, run_backtest, daily_mode, exit_model_name,
                      MOMENTUM_HOLD_EXIT, HYBRID_EXIT,
                      SLIPPAGE_TICKS, COMMISSION_PER_TRADE, LIMIT_ORDER_MAX_BARS)

def mode_stats(trades):
    groups = {}
    for t in trades:
        groups.setdefault(t.entry_mode, []).append(t)
    out = {}
    for m, ts in sorted(groups.items()):
        pnls = [t.total_pnl for t in ts]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gross_win = sum(wins); gross_loss = abs(sum(losses))
        pf = gross_win / gross_loss if gross_loss > 0 else float('inf')
        eq = 0.0; peak = 0.0; maxdd = 0.0
        for p in pnls:
            eq += p; peak = max(peak, eq); maxdd = max(maxdd, peak - eq)
        rr = [t.rr_achieved for t in ts]
        t_r = (statistics.mean(rr) / (statistics.stdev(rr) / math.sqrt(len(rr)))
               if len(rr) > 1 and statistics.stdev(rr) > 0 else 0.0)
        out[m] = {
            'trades': len(ts), 'win_rate': round(sum(1 for t in ts if t.total_pnl > 0)/len(ts)*100, 1),
            'expectancy_R': round(statistics.mean(rr) if rr else 0.0, 3),
            't_R': round(t_r, 2),
            'expectancy_$': round(statistics.mean(pnls), 2),
            'pf': round(pf, 2) if pf != float('inf') else 'inf',
            'max_dd_$': round(maxdd, 2), 'net_$': round(sum(pnls), 2),
            'avg_win_$': round(statistics.mean(wins), 2) if wins else 0,
            'avg_loss_$': round(statistics.mean(losses), 2) if losses else 0,
        }
    return out

def run_segment(bars, day, label, warmup=120):
    seg = bars.iloc[warmup:]
    trades = run_backtest(seg, day, verbose=False)
    print(f"\n{'='*72}\n{label}: {len(trades)} closed trades | spread {SLIPPAGE_TICKS}/side ({SLIPPAGE_TICKS*2} round-trip)"
          f" | limit expiry {LIMIT_ORDER_MAX_BARS} bars")
    if not trades:
        print("(no trades)")
        return trades, {}
    stats = mode_stats(trades)
    for m, s in sorted(stats.items(), key=lambda x: -x[1]['net_$']):
        ev = s['expectancy_R']
        verdict = '✅ 兩段都正' if ev > 0 else ('❌ 負 expectancy' if ev <= 0 else '')
        print(f"  {m:10s} n={s['trades']:3d} win={s['win_rate']:5.1f}% "
              f"E(R)={s['expectancy_R']:+.3f} (t {s['t_R']:+.2f}) E($)={s['expectancy_$']:+7.2f} "
              f"PF={str(s['pf']):>5s} maxDD=${s['max_dd_$']:7.2f} net=${s['net_$']:+8.2f} "
              f"avgW=${s['avg_win_$']:6.2f} avgL=${s['avg_loss_$']:6.2f}")
    return trades, stats

def report_fill_rate(bars, day):
    """Count pending limit orders vs fills vs expiries (needs engine internals)."""
    # Lightweight approach: reuse run_backtest verbose output is not accessible here;
    # instead expose fill rate via a dedicated trace in run_backtest verbose mode.
    print("\n(Fill-rate breakdown 見 run_backtest verbose log — [PEND]/[FILL]/[EXP] tags)")

def _span(bars):
    return f"{bars.index[0]:%Y-%m-%d} → {bars.index[-1]:%Y-%m-%d}"


def _git_head():
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        head = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                       cwd=here, text=True).strip()
        dirty = subprocess.check_output(["git", "status", "--porcelain"],
                                        cwd=here, text=True).strip()
        return head + ("-dirty" if dirty else "")
    except Exception:
        return None


if __name__ == '__main__':
    import argparse, json, time
    ap = argparse.ArgumentParser(description="2y H1 walk-forward per entry mode")
    ap.add_argument('--json', help='write per-segment stats + run metadata to this path')
    args = ap.parse_args()
    git_head = _git_head()  # before the long run, so later edits don't mark it dirty

    dm = daily_mode()
    exit_model = exit_model_name(MOMENTUM_HOLD_EXIT, HYBRID_EXIT)
    print(f"Fetching 2y H1 data... (daily mode: {dm}, exit model: {exit_model})")
    bars, day = fetch_backtest_data(730)
    n = len(bars); mid = n // 2
    result = {}
    for key, seg in (('train', bars.iloc[:mid]), ('test', bars.iloc[mid:])):
        _, stats = run_segment(seg, day, f"{key.upper()} ({_span(seg)})")
        result[key] = {'span': _span(seg), 'bars': len(seg), 'modes': stats}
    if args.json:
        result['_meta'] = {
            'harness': 'walkforward_mode_analysis.py',
            'git_head': git_head,
            'daily_mode': dm,
            'exit_model': exit_model,
            'bars': n,
            'period': f"{bars.index[0]} .. {bars.index[-1]}",
            'spread_per_side': SLIPPAGE_TICKS,
            'generated_utc': time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"\nwrote {args.json}")