"""Causal single-slot replay and structural hybrid alternatives. No broker or ledger."""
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
import replay_wait as rw
import xauusd_accounting as acct


def candles(n=18):
    index = pd.date_range("2026-01-01 23:00", periods=n, freq="30min", tz="UTC")
    return pd.DataFrame(dict(Open=3600., High=3601., Low=3599.9, Close=3600., ATR=10.), index=index)


def signal(bars, i, side="BUY", risk=10., room=10.6):
    sign = 1 if side == "BUY" else -1
    q = float(bars.Close.iat[i])
    order = bt.Trade(i, bars.index[i], side, "Test", acct.entry_fill(q, side),
                     q-sign*risk, q+sign*risk, q+sign*2*risk, 10., .02, True, "HIGH", "1:1 RR")
    order.quoted_entry = q
    order.breakout_level = q-sign
    order.structure_target = acct.quote_price(q + sign*room)
    return order


def play(bars, tape, rule, start=2, controls=acct.EntryControls()):
    rows = bars[["High", "Low", "Close", "ATR", "Open"]].to_numpy()
    return rw.portfolio(rows, bars.index, tape, start, controls, rule)


class WaitTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, BT_DAILY_MODE="partial", LIMIT_MODE_PUSH="0"))
        hybrid = dict(MOMENTUM_HOLD_EXIT=True, HYBRID_EXIT=True, TRAIL_STOP_ATR=1.5,
                      TRAIL_PROFIT_ATR=2, BROKER_UTC_OFFSET_HOURS=-3)
        stack.enter_context(patch.multiple(av, **hybrid, BASIS_CRON_BLOCKED=False))
        stack.enter_context(patch.multiple(bt, **hybrid, WARMUP_BARS=1, TRADE_COOLDOWN=6,
                                           BT_PAPER_INPUTS=True, BT_MAX_CONCURRENT=1,
                                           BT_REQUIRE_TREND=False, BT_DELAY_TRAIL=False))

    def test_original_quote_and_repriced_stop_must_both_qualify(self):
        bars = candles()
        t = signal(bars, 2)
        t.tp1_price = 3609.999  # would become >1R on the better price
        self.assertEqual(play(bars, {2: t}, rw.Rule(wait=3))[2].state, "invalid_bracket")
        t = signal(bars, 2, risk=8.1)
        self.assertEqual(play(bars, {2: t}, rw.Rule())[2].state, "live")
        self.assertEqual(play(bars, {2: t}, rw.Rule(wait=3))[2].state, "limit_too_close")
        # A budget veto is known at placement and cannot turn into a missed fill.
        controls = acct.EntryControls(risk_usd=10.2)
        t = signal(bars, 2)
        d = play(bars, {2: t}, rw.Rule(wait=3), controls=controls)[2]
        self.assertEqual(d.state, "below minimum lot")
        self.assertIsNone(d.order)
        rejected = rw.study(bars, {2: t}, bars.index[2].date(), folds=1, risk_usd=10.2)
        self.assertFalse(rejected["missed"])
        self.assertEqual(rejected["wait"]["3"]["placed"], 0)

    def test_quotes_not_slipped_fills_last_allowed_bar_and_no_duplicate_charge(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            bars = candles(7)
            bars["High"] = 3600.1
            wick = "Low" if sign == 1 else "High"
            bars.loc[bars.index[2], wick] = 3600-sign*25  # pre-decision wick
            bars.loc[bars.index[3:5], wick] = 3600-sign*.299
            bars.loc[bars.index[5], wick] = 3600-sign*.3
            t = signal(bars, 2, side)
            saved = vars(t).copy()
            self.assertEqual(play(bars, {2: t}, rw.Rule(wait=2))[2].state, "expired")
            d = play(bars, {2: t}, rw.Rule(wait=3), controls=acct.EntryControls(risk_usd=20))[2]
            self.assertEqual((d.state, d.resolved_at), ("live", 5))
            self.assertAlmostEqual(d.order.quoted_entry, 3600-sign*.3)
            self.assertAlmostEqual(d.order.entry_price, 3600-sign*.15)
            self.assertEqual((d.order.signal_date, d.order.entry_date), (bars.index[2], bars.index[5]))
            self.assertEqual((d.order.position_size, d.order.planned_loss_usd), (.01, 10.))
            for field in ("stop_price", "tp1_price", "tp2_price", "atr"):
                self.assertEqual(getattr(t, field), getattr(d.order, field))
            self.assertEqual(vars(t), saved)

    def test_fill_bar_stop_gap_and_no_same_bar_take_profit_both_sides(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            bars = candles(4)
            t = signal(bars, 2, side)
            bars.loc[bars.index[3], ["High", "Low"]] = [3622, 3578]
            bars.loc[bars.index[3], "Open"] = 3600-sign*15
            d = play(bars, {2: t}, rw.Rule(wait=1))[2]
            self.assertEqual((d.state, d.order.bars_held, d.order.tp1_hit), ("closed", 1, False))
            self.assertAlmostEqual(d.order.exit_price, 3600-sign*15.15)
            self.assertAlmostEqual(d.order.total_pnl, -30.)
            self.assertLess(d.order.rr_achieved, -1)
            bars.loc[bars.index[3], "Open"] = 3600
            bars.loc[bars.index[3], "Low" if sign == 1 else "High"] = 3600-sign
            d = play(bars, {2: t}, rw.Rule(wait=1))[2]
            self.assertEqual((d.state, d.fill_bar_tp1, d.order.tp1_hit), ("live", True, False))
            self.assertIsNone(d.order.exit_date)

    def test_spent_target_gap_and_truncated_end_are_not_expiry(self):
        bars = candles(7)
        t = signal(bars, 2)
        bars.loc[bars.index[3], "High"] = 3611
        bars.loc[bars.index[4], "Low"] = 3599
        self.assertEqual(play(bars, {2: t}, rw.Rule(wait=3))[2].state, "spent_tp1")
        spent = rw.study(bars, {2: t}, bars.index[2].date(), folds=1, horizons=(3,))
        self.assertEqual(spent["missed"], {"h3:spent_tp1": 1})
        bars.loc[bars.index[3], ["Open", "Low"]] = [3611, 3599]
        self.assertEqual(play(bars, {2: t}, rw.Rule(wait=3))[2].state, "spent_tp1")
        self.assertEqual(play(bars.drop(bars.index[3]), {2: t}, rw.Rule(wait=3))[2].state, "gap")
        late = signal(bars, 5)
        r = rw.study(bars, {5: late}, bars.index[2].date(), folds=1, details=True)
        self.assertEqual(r["wait"]["3"]["states"], {"pending": 1})
        self.assertIsNone(r["wait"]["3"]["fill_rate"])
        self.assertEqual((r["immediate"]["marks_excluded"], r["immediate"]["n"]), (1, 0))
        self.assertNotIn("rr", r["decisions"]["immediate"][0])
        self.assertEqual(r["immediate"]["forward_r"]["1"]["n"], 1)
        self.assertEqual(r["immediate"]["forward_r"]["3"]["n"], 0)
        self.assertIsNone(r["immediate"]["stress_r"])
        self.assertEqual(r["missed"], {"h1:expired": 1})  # only the 1-bar wait ran its full course
        json.dumps(r, allow_nan=False)

    def test_warmup_reservation_then_actual_fill_cooldown_across_period_boundary(self):
        bars = candles()
        bars.loc[bars.index[4], "Low"] = 3599
        bars.loc[bars.index[6], "Low"] = 3588
        tape = {i: signal(bars, i) for i in (1, 2, 4, 5, 6, 9, 10)}
        events = play(bars, tape, rw.Rule(wait=3))
        self.assertNotIn(1, events)
        self.assertEqual([d.state for d in events.values()],
                         ["pending_order", "open_position", "open_position", "cooldown", "cooldown", "expired"])

    def test_net_remaining_space_is_anchored_at_trigger_not_chased_quote(self):
        for side, trend, sign in (("BUY", "BULLISH", 1), ("SELL", "BEARISH", -1)):
            bars = candles()
            t = signal(bars, 2, side)
            self.assertEqual(rw.room_margin(t), 0)
            self.assertEqual(play(bars, {2: t}, rw.Rule(room=True))[2].state, "live")
            t.structure_target = acct.quote_price(t.structure_target-sign*.001)
            self.assertEqual(rw.room_margin(t), -.001)
            self.assertEqual(play(bars, {2: t}, rw.Rule(room=True))[2].state, "insufficient_room")
            t.structure_target = None
            self.assertEqual(play(bars, {2: t}, rw.Rule(room=True))[2].state, "insufficient_room")
            context = {"trend": trend}
            pattern = dict(type="Test", support=3550., resistance=3650.)
            for extension in (1., 4.):
                s, _ = av._emit_breakout(trend, pattern, 3600+sign*extension, 10, context, context,
                                         av.trail_stop_text(10), 3600, True, .02,
                                         {"price": 3610}, {"price": 3590}, [])
                self.assertAlmostEqual(s["structure_target"], 3600+sign*61.8)
                s.update(cron_push_eligible=True, push_suppressed=False)
                out, = bt.setups_to_trades([s], s["entry_price"], 10, 2, bars.index[2], context, context)
                self.assertEqual((out.breakout_level, out.structure_target), (3600, s["structure_target"]))

    def test_failure_exits_at_next_open_not_signal_close_or_future_wick(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            bars = candles(5)
            t = signal(bars, 2, side)
            bars.loc[bars.index[3], ["High", "Low", "Close"]] = [3603, 3597, 3600-sign*2]
            cut = play(bars.iloc[:4], {2: t}, rw.Rule(fail=True))[2]
            self.assertTrue(cut.exit_next_open and not cut.order.closed)
            bars.loc[bars.index[4], ["Open", "High", "Low"]] = [3600-sign*4, 3700, 3500]
            order = play(bars, {2: t}, rw.Rule(fail=True))[2].order
            self.assertEqual((order.exit_date, order.exit_reason), (bars.index[4], rw.FAILED_EXIT))
            self.assertAlmostEqual(order.total_pnl, -8.60)
            self.assertLess(order.max_adverse, 5)
            bars.loc[bars.index[4], "Open"] = 3600-sign*15
            gap = play(bars, {2: t}, rw.Rule(fail=True))[2].order
            self.assertEqual(gap.exit_reason, "Stop loss")
            self.assertAlmostEqual(gap.total_pnl, -30.60)
            bars.loc[bars.index[3], "High" if sign == 1 else "Low"] = 3600+sign*11
            paid = play(bars.iloc[:4], {2: t}, rw.Rule(fail=True))[2]
            self.assertTrue(paid.order.tp1_hit)
            self.assertFalse(paid.exit_next_open)

    def test_runner_waits_for_tp2_but_keeps_breakeven_and_banked_thirds(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            bars = candles(6)
            t = signal(bars, 2, side)

            def move(i, op, a, b, c):
                x, y = sorted((3600+sign*a, 3600+sign*b))
                bars.loc[bars.index[i], ["Open", "Low", "High", "Close"]] = [3600+sign*op, x, y, 3600+sign*c]

            move(3, 0, -2, 19, 18)
            move(4, 18, 2, 26, 25)
            move(5, 25, 9, 33, 30)
            base = play(bars, {2: t}, rw.Rule())[2].order
            runner = play(bars, {2: t}, rw.Rule(tp2=True))[2].order
            self.assertEqual(base.exit_date, bars.index[4])
            self.assertFalse(base.tp2_hit)
            self.assertEqual(runner.exit_date, bars.index[5])
            self.assertTrue(runner.tp1_hit and runner.tp2_hit)
            self.assertAlmostEqual(runner.exit_price, 3600+sign*9.85)
            self.assertAlmostEqual(runner.total_pnl, 2*(9.7+19.7+9.7)/3)
            move(4, 18, -1, 26, 25)
            scratch = play(bars, {2: t}, rw.Rule(tp2=True))[2].order
            self.assertFalse(scratch.tp2_hit)
            self.assertAlmostEqual(scratch.total_pnl, 2*9.7/3)

    def test_reconciliation_separates_misses_blocks_vetoes_and_new_opportunities(self):
        def trade(r):
            t = signal(candles(), 2)
            t.close_remaining(t.entry_price + r*(t.entry_price-t.stop_price), t.entry_date, "Test")
            return rw.Decision("closed", t)

        a = {0: trade(1), 1: trade(-1), 2: trade(2), 3: trade(.5), 4: trade(-.5),
             5: rw.Decision("open_position"), 6: trade(1)}
        b = {0: trade(1.5), 1: rw.Decision("expired"), 2: rw.Decision("spent_tp1"),
             3: rw.Decision("pending_order"), 4: rw.Decision("insufficient_room"),
             5: trade(3), 6: rw.Decision("live")}
        diff = rw.compare(a, b)
        costs = diff["baseline_only"]
        self.assertEqual((costs["unfilled"]["lost_profit_r"], costs["unfilled"]["avoided_loss_r"]), (2, 1))
        self.assertEqual([costs[k]["contribution_r"] for k in ("blocked", "vetoed", "unresolved")],
                         [-.5, .5, -1])
        self.assertEqual((diff["matched_delta_r"], diff["added_r"], diff["delta_r"]), (.5, 3, 1.5))

    def test_saved_loss_is_not_portfolio_profit_and_cost_is_not_paid_twice(self):
        bars = candles(12)
        bars.loc[bars.index[3], ["Low", "Close"]] = 3598
        bars.loc[bars.index[4], ["Low", "Open"]] = [3598, 3598.5]
        bars.loc[bars.index[9], "Low"] = 3589
        # The failed break frees the slot for a second loss at i=8. The
        # counterfactual on the original fill alone would look better.
        tape = {i: signal(bars, i) for i in (2, 8)}
        result = rw.study(bars, tape, bars.index[2].date(), folds=1, structure=True, details=True)
        base = result["immediate"]
        self.assertEqual((base["n"], base["net_r"]), (1, round(-10.3/10.15, 4)))
        self.assertEqual((base["before_cost_r"], base["slippage_r"], base["stress_r"]),
                         tuple(round(v/10.15, 4) for v in (-10., .30, -10.60)))
        self.assertEqual(result["structure"]["fail"]["n"], 2)
        fixed = result["same_entry_exits"]["fail"]
        self.assertEqual((fixed["reference"], fixed["n"], fixed["better"]), ("immediate", 1, 1))
        self.assertEqual(fixed["delta_r"], round(8.50/10.15, 6))
        self.assertEqual(result["same_entry_exits"]["room_fail"]["reference"], "room")
        self.assertLess(result["comparisons"]["fail"]["delta_r"], 0)
        self.assertEqual(result["comparisons"]["fail"]["added"], 1)
        record = result["decisions"]["immediate"][0]
        self.assertEqual((record["rr_tp1"], record["planned_loss_usd"]), (1., 10.30))
        self.assertAlmostEqual(record["rr_tp1_net"], 9.70/10.30)
        self.assertFalse(result["missed"])

    def test_fold_continuity_finite_json_and_invalid_runs(self):
        bars = candles(58)
        bars.loc[bars.index[[4, 51, 55]], "Low"] = 3587
        tape = {i: signal(bars, i) for i in (2, 3, 49, 50, 51, 55)}
        result = rw.study(bars, tape, bars.index[2].date(), folds=2, structure=True, details=True)
        self.assertEqual(len(result["structure"]), 7)
        self.assertEqual(result["decisions"]["immediate"][3]["state"], "open_position")
        self.assertEqual(sum(w["test"]["immediate"]["n"] for w in result["folds"]), result["immediate"]["n"])
        self.assertTrue(all(not t.closed and t.position_size == .02 for t in tape.values()))
        json.dumps(result, allow_nan=False)
        for horizons in ((), (1, 1), (0,), (-1,), (True,)):
            with self.assertRaises(ValueError):
                rw.study(bars, tape, bars.index[2].date(), folds=2, horizons=horizons)
        with patch.object(bt, "HYBRID_EXIT", False), self.assertRaises(ValueError):
            rw.study(bars, tape, bars.index[2].date(), folds=2)
        bars.loc[bars.index[2], "Close"] = 3599.99
        with self.assertRaises(ValueError):
            rw.study(bars, tape, bars.index[2].date(), folds=2)
        bars.loc[bars.index[2], "Close"] = 3600.
        bars.loc[bars.index[3], "High"] = 3599.
        with self.assertRaisesRegex(ValueError, "Candle range"):
            rw.study(bars, tape, bars.index[2].date(), folds=2)


if __name__ == "__main__":
    unittest.main()
