"""Third-round guards and independent replay parity. No market or real ledger access."""

import json
import os
import sys
import unittest
from contextlib import ExitStack
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import analyze_v3 as av
import backtest as bt
import paper_trade as pt
import replay_controls as study
import walkforward_entry as wf
import xauusd_report as report
from test_execution_controls import BEAR, NEUTRAL, NOW, Sandbox, annotate, bar, quote, setup
from xauusd_accounting import EntryControls, SLIPPAGE_TICKS, stop_risk_usd


def sell(**changes):
    return setup(**{"direction": "SELL", "entry_trigger": "已跌穿", "stop_loss": "$3610",
                    "tp1": "$3590 (1:1 RR)", "tp2": "$3580 (2:1 RR)",
                    "breakout_distance_atr": .5, **changes})


class BudgetTests(Sandbox):
    def test_floor_after_both_costs_never_round_up_or_raise_the_tier(self):
        controls = EntryControls(risk_usd=20)
        for side, exact, wider in [("BUY", "$3,590.30 (ATR)", 3590.29), ("SELL", 3609.70, 3609.71)]:
            at_cap = controls.plan(side, 3600, exact, .03)
            self.assertEqual((at_cap.lots, at_cap.planned_loss_usd), (.02, 20))
            small = controls.plan(side, 3600, wider, .03)
            self.assertEqual((small.lots, small.planned_loss_usd), (.01, 10.01))
            self.assertEqual(controls.plan(side, 3600, exact, .01).lots, .01)
            self.assertTrue(controls.plan(side, 3600, exact, .005).blocked)
        self.assertEqual(EntryControls(risk_usd=30).plan("BUY", 3600, 3590.3, .03).lots, .03)
        self.assertTrue(EntryControls(risk_usd=20, lot_step=.005).plan("BUY", 3600, 3550, .02).blocked)
        half_cent = EntryControls(risk_usd=22, lot_step=.005).plan("BUY", 3600, 3586.13, .02)
        self.assertEqual((half_cent.lots, half_cent.planned_loss_usd), (.015, 21.26))
        self.assertEqual(stop_risk_usd(3600, 3586.13, half_cent.lots, include_slippage=True),
                         half_cent.planned_loss_usd)
        for size in (None, True, -1, 0, "nan", float("inf")):
            self.assertTrue(controls.plan("BUY", 3600, 3590, size).blocked)
        for stop in (None, False, 3600, 3600.01, "nan", "inf", "bad", -1):
            self.assertTrue(controls.plan("BUY", 3600, stop, .01).blocked)

    def test_bad_config_blocks_new_orders_without_breaking_report_or_legacy_default(self):
        for key, values in {"XAUUSD_RISK_USD": ("nan", "", "0", "-1", "typo"),
                            "XAUUSD_LOT_STEP": ("inf", "0", "oops"),
                            "XAUUSD_ENTRY_POLICY": ("long", "")}.items():
            for value in values:
                with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                    s = annotate(setup(), 3600)
                    self.assertFalse(s["cron_push_eligible"] or av.push_eligible(s))
                    self.assertTrue(s["entry_block_reason"])
                    self.assertFalse(pt.seed_trades(quote(setup())))
        for saved in (None, {}, {"policy": "long_only"}, {"policy": "bad", "risk_usd": 20, "lot_step": .01}):
            self.assertFalse(pt.seed_trades(quote(setup(entry_controls=saved))))
        self.assertFalse(pt.seed_trades(quote(setup(recommended_volume=0))))
        legacy = annotate(setup(), 3600)
        self.assertNotIn("entry_controls", legacy)
        self.assertTrue(pt.seed_trades(quote(legacy)))
        self.assertEqual(pt.load_log()["trades"][0]["lot_size"], .02)

    def test_report_paper_and_historical_fill_share_one_budget(self):
        with patch.dict(os.environ, XAUUSD_RISK_USD="20"):
            s = annotate(setup(), 3600)
            self.assertTrue(av.push_eligible(s))
            self.assertEqual((s["recommended_volume"], s["risk_usd"], s["planned_loss_usd"]), (.01, 10, 10.3))
            self.assertIn("含雙邊滑點", report.build_format_a(quote(s), [s]))
            self.assertIn("每筆預算 US$20", report.build_status(quote(s)))
            too_wide = annotate(setup(stop_loss="$3580"), 3600)
            self.assertEqual(too_wide["recommended_volume"], 0)
            self.assertFalse(av.push_eligible(too_wide) or pt.seed_trades(quote(too_wide)))
        # Neither a raised volume nor a stale cached dollar estimate can lift the cap.
        s.update(recommended_volume=.03, risk_usd=.01, planned_loss_usd=.01)
        self.assertTrue(pt.seed_trades(quote(s)))
        row, = pt.load_log()["trades"]
        self.assertEqual((row["lot_size"], row["planned_loss_usd"]), (.01, 10.3))
        t, = bt.setups_to_trades([s], 3600, 10, 0, NOW, NEUTRAL, NEUTRAL)
        self.assertFalse(t.prepare_entry(EntryControls()))
        self.assertEqual((t.position_size, t.quoted_entry, t.entry_price), (.01, 3600, 3600.15))
        bt.simulate_trade_on_bar(t, 3601, 3588, 3595, 10, 3600)
        self.assertAlmostEqual(t.total_pnl, -10.3)
        gap, = bt.setups_to_trades([s], 3600, 10, 0, NOW, NEUTRAL, NEUTRAL)
        self.assertFalse(gap.prepare_entry(EntryControls()))
        bt.simulate_trade_on_bar(gap, 3580, 3560, 3575, 10, 3570)
        self.assertLess(gap.total_pnl, -20)  # not a guarantee or artificial loss clamp

    def test_replay_and_paper_apply_the_stricter_limit_to_a_legacy_report(self):
        at = NOW - timedelta(days=7)
        data = quote(setup(), at=at)
        bars = pd.DataFrame([bar(at + timedelta(minutes=30))])
        with patch.object(pt, "_fetch_m30", return_value=(bars, "tv")), \
                patch.object(pt, "discipline_check", wraps=pt.discipline_check) as discipline:
            with patch.dict(os.environ, XAUUSD_RISK_USD="20"):
                pt.run_backtest(data)
                self.assertEqual(discipline.call_args.args[2], .01)
            with patch.dict(os.environ, XAUUSD_RISK_USD="10"):
                pt.run_backtest(data)
                self.assertFalse(pt.seed_trades(quote(setup())))
            self.assertEqual(discipline.call_count, 1)
        with self.assertRaises(ValueError):
            EntryControls(risk_usd=20, lot_step=.01).restrict_with(
                EntryControls(risk_usd=20, lot_step=.003).metadata())
        both = EntryControls("strict_sell", 10, .005).restrict_with(EntryControls("long_only", 20).metadata())
        self.assertEqual(both, EntryControls("long_only", 10, .01))

    def test_resting_fill_keeps_the_placement_budget(self):
        with patch.dict(os.environ, XAUUSD_RISK_USD="20", XAUUSD_LOT_STEP="0.005"):
            s = annotate(setup(entry_mode="boundary", entry_trigger="等觸價", priority=3), 3605)
            self.assertFalse(pt.seed_trades(quote(s, price=3605)))
        log = pt.load_log()
        order, = log["pending"]
        self.assertEqual(order["lot_size"], .015)
        order["placed_time"] = pt._iso_z(NOW - timedelta(minutes=65))
        frame = pd.DataFrame([bar(NOW - timedelta(minutes=50), 3602, 3605, 3599, 3603)])
        with patch.dict(os.environ, XAUUSD_RISK_USD="1"):
            self.assertEqual(pt._process_pending_orders(log, frame, quote(), "tv", now=NOW), (1, 0))
        t, = log["trades"]
        self.assertEqual((t["lot_size"], t["entry_controls"]["risk_usd"], t["planned_loss_usd"]),
                         (.015, 20, 15.45))

    def test_strict_sell_requires_both_trends_and_a_small_confirmed_extension(self):
        with patch.dict(os.environ, XAUUSD_ENTRY_POLICY="strict_sell"):
            for d in (0, .5):
                self.assertTrue(av.push_eligible(annotate(sell(breakout_distance_atr=d), 3600, BEAR)))
            for d in (-.001, .50001, False, None, "nan", "inf"):
                self.assertFalse(av.push_eligible(annotate(sell(breakout_distance_atr=d), 3600, BEAR)))
            self.assertTrue(av.push_eligible(annotate(setup(), 3600)))
            for daily, hourly in ((BEAR, NEUTRAL), (NEUTRAL, BEAR), (None, BEAR)):
                self.assertFalse(pt.seed_trades(quote(sell(), daily_trend=daily, h1_trend=hourly)))
            self.assertFalse(pt.seed_trades(quote(sell(entry_mode="boundary"), daily_trend=BEAR, h1_trend=BEAR)))
            valid = annotate(sell(), 3600, BEAR)
        with patch.dict(os.environ, XAUUSD_ENTRY_POLICY="long_only"):
            self.assertFalse(av.push_eligible(annotate(sell(), 3600, BEAR)))
            self.assertFalse(av.push_eligible(annotate(setup(direction="?"), 3600)))
            self.assertFalse(pt.seed_trades(quote(valid)))
        self.assertTrue(pt.seed_trades(quote(valid)))


class ReplayTests(Sandbox):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, BT_DAILY_MODE="partial"))
        stack.enter_context(patch.multiple(bt, WARMUP_BARS=1, TRADE_COOLDOWN=3, BT_MAX_CONCURRENT=1,
                                           BT_PAPER_INPUTS=True, BT_REQUIRE_TREND=False, BT_DELAY_TRAIL=False,
                                           MOMENTUM_HOLD_EXIT=True, HYBRID_EXIT=True,
                                           TRAIL_STOP_ATR=1.5, TRAIL_PROFIT_ATR=2))

    def test_exit_overrides_change_only_the_named_leg_on_both_sides(self):
        for sign in (1, -1):
            def trade():
                return bt.Trade(0, NOW, "BUY" if sign == 1 else "SELL", "Flag", 3600, 3600-sign*10,
                                3600+sign*10, 3600+sign*20, 10, .02, True, "HIGH", "1:1")

            def run(t, a, b, close, op=0, **kwargs):
                prices = sorted((3600+sign*a, 3600+sign*b))
                return bt.simulate_trade_on_bar(t, prices[1], prices[0], 3600+sign*close, 10,
                                                bar_open=3600+sign*op, **kwargs)

            base, no_be = trade(), trade()
            self.assertFalse(run(base, -5, 11, 8))
            self.assertFalse(run(no_be, -5, 11, 8, tp1_breakeven=False))
            self.assertAlmostEqual(base.trail_stop, 3600+sign*SLIPPAGE_TICKS)
            self.assertEqual(no_be.trail_stop, 3600-sign*7)  # trail still ran
            self.assertTrue(run(base, -5, 6, 0, op=-3))
            self.assertAlmostEqual(base.exit_price, 3600-sign*3.15)
            self.assertFalse(run(no_be, -5, 6, 0, op=-3, tp1_breakeven=False))
            wick, no_tp2, delay = trade(), trade(), trade()
            run(wick, -5, 11, -4, tp1_breakeven=False)
            self.assertEqual(wick.trail_stop, wick.stop_price)
            run(no_tp2, -5, 22, 18, keep_tp2=False)
            run(delay, -5, 22, 18, delay_trail=True)
            self.assertFalse(no_tp2.tp2_hit)
            self.assertTrue(delay.tp2_hit)
            self.assertEqual(no_tp2.trail_stop, 3600+sign*3)
            self.assertAlmostEqual(delay.trail_stop, 3600+sign*SLIPPAGE_TICKS)

    def test_independent_portfolios_match_direct_engine_through_vetoes_folds_and_end_marks(self):
        times = pd.date_range("2026-12-01 22:30", periods=12, freq="30min", tz="UTC").append(
            pd.date_range("2026-12-03", periods=6, freq="30min", tz="UTC"))
        bars = pd.DataFrame(dict(Open=3600., High=3605., Low=3595., Close=3600., Volume=5., ATR=10.),
                            index=times)
        bars.loc[times[[4, 7, 10, 13]], "Low"] = 3587
        bars.loc[times[6], "High"] = 3612
        bars.loc[times[9], "Low"] = 3545
        bars.loc[times[12], ["High", "Close"]] = [3625, 3618]

        def signals(window, *args):
            i = len(window) - 1
            if i == 5:
                return [sell(), setup(pattern="do not substitute")]
            if i == 8:
                return [setup(stop_loss="$3550")]
            return [setup()] if i in (2, 3, 6, 9, 11, 12, 17) else []

        first = date(2026, 12, 2)
        with patch.multiple(bt, find_swings_ordered=lambda *a, **k: [{}] * 6,
                            detect_all_patterns=lambda *a, **kw: [{}],
                            add_volume_to_patterns=lambda p, *a: p, generate_trade_setups=signals,
                            detect_candlestick_patterns=lambda *a, **k: [],
                            _inject_kline_scores=lambda *a: None, _inject_push_metadata=lambda *a, **k: None):
            tape = study.collect_candidates(bars, None)
            result = study.compare(bars, tape, first, 2)
            strategies = result["strategies"]
            self.assertEqual(len(strategies), 9)
            for name, arm in strategies.items():
                if name in study.EXIT_TESTS:
                    continue
                env = {"XAUUSD_ENTRY_POLICY": name.removesuffix("_budget")}
                if name.endswith("_budget"):
                    env["XAUUSD_RISK_USD"] = "20"
                with patch.dict(os.environ, env):
                    direct = bt.run_backtest(bars, None, strict=True)
                expected = [(t.bar_idx, t.position_size, t.total_pnl) for t in wf.realized(direct) if t.bar_idx >= 3]
                self.assertEqual([(t["bar_idx"], t["position"], t["pnl"]) for t in arm["trades"]], expected)
                self.assertEqual(arm["marks_excluded"], 1)
                self.assertEqual(arm["n"], sum(f["test"][name]["n"] for f in result["folds"]))
            self.assertEqual([t["bar_idx"] for t in strategies["baseline"]["trades"]], [5, 8, 11])
            self.assertEqual([t["bar_idx"] for t in strategies["long_only"]["trades"]], [6, 9, 12])
            self.assertEqual(strategies["long_only"]["new_entries_vs_baseline"], 3)
            self.assertEqual(strategies["baseline_budget"]["vetoes"], {"below minimum lot": 1})
            self.assertLess(result["same_entry_diagnostics"]["no_tp2"]["delta_r"], 0)
            self.assertNotIn("do not substitute", json.dumps(result, allow_nan=False))
            self.assertTrue(all(not t.closed and not t.bars_held and t.position_size == .02 for t in tape.values()))
            with patch.dict(os.environ, XAUUSD_RISK_USD="1"), self.assertRaises(ValueError):
                study.compare(bars, tape, first, 2)
            tape[5].limit_order = True
            with self.assertRaises(ValueError):
                study.compare(bars, tape, first, 2)


if __name__ == "__main__":
    unittest.main()
