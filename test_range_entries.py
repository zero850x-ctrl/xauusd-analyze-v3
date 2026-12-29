"""Causality and execution tests for the M30 entry experiment. Synthetic prices only."""

import json
import os
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import analyze_v3 as av
import backtest as bt
import replay_entries as replay
import xauusd_entry as entry
from xauusd_accounting import EntryControls


K = 40 * 48 + 27  # 13:30 UTC. The first eligible OPEN is 14:00.
PRICES = ["Open", "High", "Low", "Close"]


def market(sell=False):
    index = pd.date_range("2025-01-01", periods=K + 28, freq="30min", tz="UTC")
    bars = pd.DataFrame(dict(Open=3590., High=3592., Low=3588., Close=3590., Volume=10., ATR=10.),
                        index=index)
    bars.loc[index[K - 14], ["High", "Low"]] = [3600, 3540]
    bars.loc[index[K:K + 5], PRICES] = [
        [3590, 3605.5, 3589.5, 3605],       # closes above the old 3600 high
        [3600.625, 3604, 3599, 3603.5],     # first retest; not a fill at 3600
        [3603.625, 3606, 3601, 3604],
        [3604, 3667, 3603, 3650],           # TP1 and TP2, trail only effective next bar
        [3650, 3652, 3625, 3627],
    ]
    if sell:
        bars[PRICES] = 7200 - bars[["Open", "Low", "High", "Close"]].to_numpy()
    return bars


def days(bars):
    return bars.resample("1D").agg(dict(Open="first", High="max", Low="min", Close="last", Volume="sum"))


class RangeTests(unittest.TestCase):
    def test_only_closed_first_cross_uses_prior_range_and_previous_atr(self):
        bars = market().iloc[:K + 2].copy()
        self.assertFalse(list(entry.range_breaks(bars.iloc[:-1])))  # still forming
        bars.loc[bars.index[K], "ATR"] = 75
        event, = entry.range_breaks(bars)
        self.assertEqual((event.index, event.level, event.lower, event.atr), (K, 3600, 3540, 75))
        for col, value in [("Open", 3600.1), ("Close", 3601), ("Close", 3599), ("ATR", float("nan"))]:
            invalid = bars.copy()
            invalid.loc[invalid.index[K], col] = value
            self.assertFalse(list(entry.range_breaks(invalid)), col)
        self.assertFalse(list(entry.range_breaks(bars.drop(bars.index[K - 1]))))

    def test_record_highs_do_not_restart_or_extend_the_watch(self):
        bars = market().iloc[:K + 11].copy()
        for n in range(1, 11):
            p = 3605 + 2 * n
            bars.loc[bars.index[K + n], PRICES] = [p - 2, p, p - 2, p]
        event, = entry.range_breaks(bars)
        self.assertEqual(entry.first_retest(bars, event, 3575, 3635), (None, "expired"))
        self.assertFalse(list(entry.range_breaks(bars, latest=True)))

    def test_first_touch_is_final_even_when_the_next_one_qualifies(self):
        for sell in (False, True):
            bars = market(sell)
            event = next(entry.range_breaks(bars))
            sl, tp1 = (3625, 3565) if sell else (3575, 3635)
            self.assertEqual(entry.first_retest(bars, event, sl, tp1), (K + 1, "confirmed"))
            bars.loc[bars.index[K + 2], PRICES] = bars.loc[bars.index[K + 1], PRICES].to_numpy()
            for bad, state in [
                ([3601, 3603, 3599, 3599], "failed_first_touch"),
                ([3603, 3604, 3601, 3602], "failed_first_touch"),
                ([3601, 3610, 3600, 3606], "failed_first_touch"),
                ([3601, 3635, 3599, 3603], "spent_bracket"),
                ([3601, 3604, 3575, 3603], "spent_bracket"),
            ]:
                op, hi, lo, cl = bad
                row = [7200-op, 7200-lo, 7200-hi, 7200-cl] if sell else bad
                bars.loc[bars.index[K + 1], PRICES] = row
                self.assertEqual(entry.first_retest(bars, event, sl, tp1), (None, state))
            gap = bars.drop(bars.index[K + 1])
            self.assertEqual(entry.first_retest(gap, event, sl, tp1), (None, "gap"))

    def test_exact_sixth_bar_is_allowed_only_once_closed(self):
        bars = market()
        event = next(entry.range_breaks(bars))
        bars.loc[bars.index[K+1:K+6], PRICES] = [3605, 3609, 3602, 3604]
        bars.loc[bars.index[K+6], PRICES] = [3601, 3607, 3601, 3605]
        self.assertEqual(entry.first_retest(bars.iloc[:K+7], event, 3575, 3635), (None, "waiting"))
        self.assertEqual(entry.first_retest(bars.iloc[:K+8], event, 3575, 3635), (K+6, "confirmed"))

    def test_bad_quotes_invalid_brackets_and_chasing_fail_closed(self):
        event = next(entry.range_breaks(market()))
        for quote, stop, tp1, tp2 in [(3600, 3575, 3635, 3665), (3605.01, 3575, 3635, 3665),
                                      (3603, 3596, 3635, 3665), (3603, 3575, 3603.2, 3665),
                                      (3603, 3575, 3635, 3635), (float("nan"), 3575, 3635, 3665)]:
            self.assertTrue(entry.opening_veto(event, "first_retest", quote, stop, tp1, tp2))
        self.assertIsNone(entry.opening_veto(event, "first_retest", 3605, 3597, 3635, 3665))

    def test_utc_hour_must_be_complete_and_today_is_never_in_daily(self):
        bars = market()
        history = entry.ClosedHistory(bars, days(bars))
        for i in (K + 1, K + 2):
            m30, h1, d1 = history.before(i)
            self.assertEqual(m30.index[-1], bars.index[i-1])
            self.assertEqual(h1.index[-1], bars.index[K + 1])
            self.assertEqual(h1.Close.iat[-1], 3605)
            self.assertEqual(d1.Close.iat[-1], 3590)
            self.assertLess(d1.index[-1], bars.index[i].normalize())
        partial = bars.drop(bars.index[K-1])
        self.assertIsNone(entry.ClosedHistory(partial, days(partial)).before(K))
        for bad in (bars.iloc[::2], bars[::-1], bars.tz_localize(None), bars.shift(freq="1min"),
                    pd.concat([bars, bars.iloc[-1:]])):
            with self.assertRaises(ValueError):
                entry.ClosedHistory(bad, days(bars))


class ReplayTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, BT_DAILY_MODE="partial", LIMIT_MODE_PUSH="0"))
        hybrid = dict(MOMENTUM_HOLD_EXIT=True, HYBRID_EXIT=True, TRAIL_STOP_ATR=1.5,
                      TRAIL_PROFIT_ATR=2, BROKER_UTC_OFFSET_HOURS=-3)
        stack.enter_context(patch.multiple(av, **hybrid, SPIKE_ATR_MULT=3, BASIS_CRON_BLOCKED=False))
        stack.enter_context(patch.multiple(bt, **hybrid, BT_MAX_CONCURRENT=1, BT_PAPER_INPUTS=True,
                                           BT_REQUIRE_TREND=False, BT_DELAY_TRAIL=False))

    def test_real_gates_both_sides_same_bracket_hybrid_tp2_and_next_bar_trail(self):
        for sell in (False, True):
            bars = market(sell)
            result = replay.study(bars, days(bars), bars.index[K].date(), 2)
            json.dumps(result, allow_nan=False)
            for model, delay, op in [("fresh", 1, 3600.625), ("first_retest", 2, 3603.625)]:
                arm = result["strategies"][model]
                self.assertEqual(arm["n"], 1, arm)
                t, = arm["trades"]
                self.assertEqual(result["folds"][0]["test"][model]["n"], 1)
                self.assertEqual(t["signal_date"], str(bars.index[K + delay - 1]))
                self.assertEqual(t["entry_date"], str(bars.index[K + delay]))
                self.assertEqual(t["breakout_bar"], str(bars.index[K]))
                self.assertAlmostEqual(t["entry"], 7200 - op - .15 if sell else op + .15)
                self.assertEqual([t["stop"], t["tp1"], t["tp2"], t["atr"]],
                                 [3625, 3565, 3535, 10] if sell else [3575, 3635, 3665, 10])
                self.assertTrue(t["tp1_hit"] and t["tp2_hit"])
                self.assertEqual(t["exit_reason"], "Trailing stop")
                self.assertEqual(t["exit_date"], str(bars.index[K+4]))
                self.assertAlmostEqual(t["exit"], 3565.15 if sell else 3634.85)

    def test_opening_decision_invariant_to_every_later_price_and_fill_bar_wicks(self):
        bars = market()
        for i, model in [(K + 1, "fresh"), (K + 2, "first_retest")]:
            cut = bars.iloc[:i+1].copy()
            snap = replay.observe(cut, days(cut), i, preview=True)
            self.assertTrue(snap["shadow_only"])
            self.assertNotIn("setups", snap)
            self.assertNotIn("push_candidates", snap)
            self.assertEqual(snap["signals"][model]["quote"], bars.Open.iat[i])
            self.assertEqual(snap["signals"]["fresh" if i == K+2 else "first_retest"],
                             "consumed" if i == K+2 else "waiting")
            changed = bars.copy()
            changed.loc[changed.index[i:], ["High", "Low", "Close", "Volume", "ATR"]] = [8000, 1, 1, 0, 999]
            orders, _, _ = replay.observe(changed, days(changed), i)
            t = orders[model][i][0]
            self.assertEqual(t.quoted_entry, snap["signals"][model]["quote"])
            self.assertEqual(t.atr, 10)
            trades, _ = replay.portfolio(changed, orders[model], i, EntryControls())
            self.assertEqual(trades[0].bars_held, 1)
            self.assertEqual(trades[0].exit_reason, "Stop loss")
            self.assertAlmostEqual(trades[0].exit_price, 3574.85)
            self.assertFalse(t.closed)  # exit state never leaks into the observation pass

    def test_gaps_time_spike_and_cost_inclusive_risk_guards(self):
        def snapshot(frame, controls=EntryControls()):
            return replay.observe(frame, days(frame), K+1, preview=True, controls=controls)["signals"]["fresh"]

        bars = market().iloc[:K+2].copy()
        self.assertEqual(snapshot(bars.shift(freq="-4h")), "danger_hour")  # 10 UTC, not 09:30
        self.assertEqual(snapshot(bars, EntryControls(risk_usd=20)), "below minimum lot")
        self.assertEqual(snapshot(bars, EntryControls(risk_usd=26))["lots"], .01)
        self.assertEqual(snapshot(market(True).iloc[:K+2], EntryControls("strict_sell")), "strict_sell")
        gap = bars.copy()
        gap.index = gap.index[:-1].append(pd.DatetimeIndex([gap.index[-1] + entry.BAR]))
        self.assertEqual(snapshot(gap), "gap")
        bars.loc[bars.index[K-4], PRICES] = [3560, 3561, 3559, 3560]
        self.assertEqual(snapshot(bars), "post_spike")
        bars.loc[bars.index[-1], "Open"] = 3606
        self.assertEqual(snapshot(bars), "poor_rr")
        for module in (av, bt):
            with patch.object(module, "HYBRID_EXIT", False), self.assertRaises(ValueError):
                snapshot(bars)

    def test_warmup_exposure_exit_bar_lockout_cooldown_and_terminal_mark(self):
        bars = market().iloc[:K + 15].copy()
        bars.loc[bars.index[K:], PRICES] = [3600, 3601, 3599, 3600]
        bars.loc[bars.index[[K+6, K+7]], "Low"] = 3580

        def order(i):
            t = bt.Trade(i, bars.index[i], "BUY", "test", 3600.15, 3590, 3610, 3620,
                         10, .02, True, "MEDIUM", "1:1")
            t.quoted_entry = 3600
            return t, None

        tape = {K+n: order(K+n) for n in (0, 6, 7, 12, 13)}
        trades, blocked = replay.portfolio(bars, tape, K+1, EntryControls())
        self.assertEqual(blocked, {"open_position": 1, "cooldown": 1})
        self.assertEqual([(t.bar_idx, t.bars_held, t.exit_reason) for t in trades],
                         [(K+7, 1, "Stop loss"), (K+13, 2, "End of data")])
        self.assertEqual(replay.wf.score(trades)["n"], 1)
        self.assertEqual(replay.wf.score(trades)["marks_excluded"], 1)
        shifted, blocked = replay.legacy_openings(bars, {i: t for i, (t, _) in tape.items()}, K)
        self.assertEqual(shifted[K + 1][0].signal_date, bars.index[K])
        self.assertEqual(shifted[K + 1][0].entry_date, bars.index[K + 1])
        self.assertFalse(blocked)
        self.assertEqual(tape[K][0].entry_date, bars.index[K])


if __name__ == "__main__":
    unittest.main()
