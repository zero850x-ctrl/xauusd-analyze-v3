"""Offline tests for fixed S3, path measurements and chronological entry controls."""

import io
import json
import os
import sys
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import analyze_v3 as av
import backtest as bt
import paper_trade as pt
import walkforward_entry as wf
import xauusd_diagnostics as diag
import xauusd_report as report
from test_execution_controls import BEAR, BULL, NOW, Sandbox, bar, quote, setup, signal


def trade(sell=False):
    sign = -1 if sell else 1
    return bt.Trade(0, NOW, "SELL" if sell else "BUY", "Flag", 3600, 3600 - sign * 10,
                    3600 + sign * 10, 3600 + sign * 20, 10, .02, True, "HIGH", "1:1")


class FixedSizeTests(Sandbox):
    # Capture the real import-time default, before Sandbox pins the old controls.
    default = pt.MART_FIXED_LOT

    def test_fixed_default_resets_old_level_and_records_only_distinct_spot_marks(self):
        self.assertTrue(self.default)
        pt.MART_FIXED_LOT = self.default
        pt.save_martingale_state(dict(pt._martingale_fresh_state(), level=2))
        start = NOW - timedelta(minutes=10)
        st = pt.run_martingale_cycle(quote(setup(), at=start, rebound_martingale=signal(start)))
        self.assertEqual((st["level"], st["open"]["lot"], st["open"]["sizing"]), (0, .01, "fixed"))
        mid = NOW - timedelta(minutes=5)
        pt.run_martingale_cycle(quote(at=mid, price=3602))
        pt.run_martingale_cycle(quote(at=mid, price=3690))  # duplicate report clock
        pt.run_martingale_cycle(quote(at=NOW, price=3550, intraday_source="gc_f"))
        st = pt.run_martingale_cycle(quote(price=3599))
        closed, = st["trades"]
        self.assertEqual((st["level"], st["n_losses"], closed["pnl_usd"]), (0, 1, -1.30))
        path = closed["quote_path"]
        self.assertEqual((path["samples"], path["mfe_usd"], path["mae_usd"]), (2, 2., 1.))
        self.assertIn("固定 0.01 lot 紙倉: 1 筆", report.build_status(quote()))

    def test_damaged_quote_measurements_cannot_strand_a_close(self):
        start = NOW - timedelta(minutes=10)
        for shadow in (False, True):
            pt.save_martingale_state(pt._martingale_fresh_state())
            d = quote(at=start, setups=[] if shadow else [setup()], rebound_martingale=signal(start))
            st = pt.run_martingale_cycle(d)
            position = st["shadow"][0] if shadow else st["open"]
            position["quote_path"].update(samples=None, mfe_usd="invalid")
            pt.save_martingale_state(st)
            st = pt.run_martingale_cycle(quote(price=3601))
            closed, = st["shadow_trades" if shadow else "trades"]
            self.assertIsNone(closed["quote_path"])
            self.assertEqual(closed["pnl_usd"], .70)

    def test_switch_does_not_resize_an_open_position_or_relabel_past_trades(self):
        start = NOW - timedelta(minutes=10)
        st = pt._martingale_fresh_state()
        st.update(level=2, open=dict(entry=3600., lot=.04, level=2, open_time=start.isoformat()))
        pt.save_martingale_state(st)
        with patch.object(pt, "MART_FIXED_LOT", True):
            mid = pt.run_martingale_cycle(quote(at=start + timedelta(minutes=2)))
            self.assertEqual(mid["open"]["lot"], .04)
            out = pt.run_martingale_cycle(quote(setup(), price=3599, rebound_martingale=signal()))
        self.assertEqual(out["trades"][0]["pnl_usd"], -5.20)
        self.assertEqual((out["open"]["lot"], out["open"]["sizing"]), (.01, "fixed"))
        self.assertEqual(report.martingale_stats()["fixed_actual"]["n"], 0)
        end = NOW + timedelta(minutes=10)
        with patch.object(pt, "_mart_now", return_value=end):
            switched = pt.run_martingale_cycle(quote(at=end, price=3598))
        self.assertEqual(switched["level"], 0)  # a fixed loss cannot trigger progression on restart
        self.assertEqual(report.martingale_stats()["fixed_actual"]["booked_usd"], -1.30)


class ContextTests(Sandbox):
    def test_regime_excludes_signal_candle_and_handles_missing_history(self):
        history = list(range(3580, 3601))
        for last in (3600, 3200, float("nan")):
            self.assertEqual(diag.market_regime(history + [last]),
                             {"market_regime": "UPTREND", "efficiency_20": 1.0})
        self.assertEqual(diag.market_regime(history[::-1] + [3700])["market_regime"], "DOWNTREND")
        self.assertEqual(diag.market_regime([3600, 3601] * 11)["market_regime"], "RANGE")
        self.assertEqual(diag.market_regime([3600] * 22)["efficiency_20"], 0)
        for seq in (None, history, history[:-1] + [float("nan"), 3600]):
            self.assertEqual(diag.market_regime(seq)["market_regime"], diag.UNKNOWN)
        for closes in (history + [3600], [3600] * 22):
            s = setup()
            av._inject_push_metadata([s], BULL, BULL, current_price=3600, bar_time=NOW,
                                     time_quality_override="normal", points=[], atr=10, closes=closes)
            self.assertEqual(s["market_regime"], diag.market_regime(closes)["market_regime"])
            self.assertTrue(av.push_eligible(s))  # metadata is not a real push veto

    def test_unrounded_breach_distance_on_each_side(self):
        for side, trend, sign in (("BULLISH", BULL, 1), ("BEARISH", BEAR, -1)):
            for distance, expected in ((5., True), (5.01, False), (-2., True)):
                level = 3600 - sign * distance
                # Give the synthetic break enough structural space to reach 1R.
                # A cached eligibility flag must not admit the 0.618R fallback.
                pattern = {"type": "Test", "target": 3600 + sign * 30}
                s, _ = av._emit_breakout(side, pattern, 3600, 10, trend, trend,
                                         av.trail_stop_text(10), level, True, .02,
                                         {"price": 3610}, {"price": 3590}, [])
                self.assertAlmostEqual(s["breakout_distance_atr"], distance / 10)
                self.assertEqual(s["rr_tp1"], 1)
                s.update(cron_push_eligible=True, push_suppressed=False)
                t, = bt.setups_to_trades([s], 3600, 10, 0, NOW, trend, trend)
                self.assertEqual(wf.accepts("no_chase", t), expected)
            t.breakout_distance_atr = None
            self.assertFalse(wf.accepts("no_chase", t))
            self.assertFalse(wf.accepts("trend", t))
            t.market_regime = "UPTREND" if sign > 0 else "DOWNTREND"
            self.assertTrue(wf.accepts("trend", t))

    def test_session_boundaries_and_separate_verified_books(self):
        for hour, expected in ((0, "08-15 HKT"), (8, "16-20 HKT"), (13, "21-04 HKT"),
                               (20, "21-04 HKT"), (21, "05-07 HKT")):
            self.assertEqual(diag.entry_session(NOW.replace(hour=hour)), expected)
        self.assertEqual(diag.entry_session("2026-12-23T16:00:00+08:00"), "16-20 HKT")
        self.assertEqual(diag.entry_session("2026-12-23"), diag.UNKNOWN)
        row = dict(id="1", status="CLOSED", direction="🟢 BUY", pattern="Flag", pnl_r=1.5,
                   market_regime="UPTREND", seeded_time=NOW.isoformat(), mfe_r=2., mae_r=.25)
        log = {"history": [row, {"id": "old", "pnl_r": -1.}, dict(row, id="flat", pnl_r=0),
                           dict(row, id="exp", pnl_r=-2, push_suppressed=True),
                           dict(row, id="bad", verified=False, pnl_r=50)],
               "trades": [row, dict(row, id="live", status="LIVE")]}
        profiles = diag.paper_breakdown(log)
        mirror = profiles["live_mirror"]
        stats = mirror["overall"]
        self.assertEqual((stats["n"], stats["net_r"], stats["expectancy_r"]), (3, .5, .1667))
        self.assertEqual((stats["excursion_n"], stats["mean_mfe_r"], stats["mean_mae_r"]), (2, 2., .25))
        for dim, key in (("direction", "BUY"), ("session", "16-20 HKT"),
                         ("pattern", "Flag"), ("regime", "UPTREND")):
            self.assertEqual(mirror[dim][key]["expectancy_r"], .75)
            self.assertIsNone(mirror[dim]["UNKNOWN"]["mean_mae_r"])
        self.assertEqual(profiles["experimental"]["overall"]["net_r"], -2)
        self.assertIsNone(diag.entry_breakdown([])["overall"]["expectancy_r"])
        json.dumps(profiles, allow_nan=False)


class ExcursionTests(Sandbox):
    def test_stop_bar_cannot_invent_excursions_after_exit(self):
        for sell in (False, True):
            sign = -1 if sell else 1
            for op, expected in ((3600, (0., 1.)), (3600 + 9 * sign, (1., 1.)),
                                 (3600 - 14 * sign, (0., 1.4))):
                with self.subTest(sell=sell, op=op):
                    t = trade(sell)
                    bt.simulate_trade_on_bar(t, 3700, 3500, 3601, 10, bar_open=op)
                    sim = pt._simulate_staged_exit(pd.DataFrame([bar(NOW, op, 3700, 3500, 3601)]),
                                                   3600, t.stop_price, t.tp1_price, t.tp2_price, t.side, 10)
                    for recorded in (sim, t.to_dict()):
                        self.assertEqual((recorded["mfe_r"], recorded["mae_r"]), expected)

    def test_live_path_persists_across_truncated_replay_and_does_not_leak_backwards(self):
        self.assertTrue(pt.seed_trades(quote(setup(market_regime="UPTREND"))))
        log = pt.load_log()
        log["trades"][0]["seeded_time"] = pt._iso_z(NOW - timedelta(minutes=110))
        pt.save_log(log)
        first = pd.DataFrame([bar(NOW - timedelta(minutes=80), 3600, 3618, 3597, 3614)])
        second = pd.DataFrame([bar(NOW - timedelta(minutes=50), 3612, 3690, 3550, 3601)])
        with patch.object(pt, "_fetch_m30", side_effect=[(first, "tv"), (second, "tv")]):
            pt.check_outcomes(quote())
            live, = pt.load_log()["trades"]
            self.assertEqual(live["sim_state"]["mfe_r"], 1.8)
            pt.check_outcomes(quote(market_regime="RANGE"))
        log = pt.load_log()
        settled, = log["history"]
        self.assertEqual((settled["mfe_r"], settled["mae_r"], settled["market_regime"]), (1.8, .3, "UPTREND"))
        as_of, = pt._ledger_as_of(log, NOW - timedelta(minutes=5))["trades"]
        self.assertFalse({"mfe", "mae", "mfe_r", "mae_r", "sim_state"} & as_of.keys())
        old = pt._simulate_staged_exit(second, 3600, 3590, 3610, 3620, "BUY", 10, init_state={"bars_held": 4})
        self.assertIsNone(old["mfe_r"])

    def test_limit_context_pins_signal_regime_but_uses_fill_session(self):
        start = NOW.replace(hour=7, minute=55)
        fill = start + timedelta(minutes=5)
        s = setup(entry_mode="boundary", seedable=False, push_suppressed=True, market_regime="RANGE")
        pt.seed_trades(quote(s, price=3605))
        log = pt.load_log()
        log["pending"][0]["placed_time"] = pt._iso_z(start)
        bars = pd.DataFrame([bar(fill, 3585, 3650, 3550, 3590)])
        pt._process_pending_orders(log, bars, quote(market_regime="UPTREND"), "tv", now=NOW)
        closed, = log["history"]
        self.assertEqual((closed["market_regime"], closed["entry_session"]), ("RANGE", "16-20 HKT"))
        self.assertEqual((closed["mfe_r"], closed["mae_r"]), (0, 1.5))
        t = trade()
        t.signal_date = t.entry_date = start
        t.limit_order = True
        bt.process_pending_orders([(t, 0)], 1, 3650, 3550, [], [], bar_open=3585, bar_date=fill)
        self.assertEqual((t.signal_date, t.entry_date, t.exit_date, t.bar_idx), (start, fill, fill, 1))
        self.assertEqual((t.to_dict()["mfe_r"], t.to_dict()["mae_r"]), (0, 1.5))
        self.assertEqual(t.to_dict()["entry_session"], "16-20 HKT")


class WalkForwardTests(Sandbox):
    def test_local_candles_are_checked_before_building_daily_series(self):
        header = "datetime,Open,High,Low,Close,Volume\n"
        first = "2026-11-30T23:00:00Z,3600,3601,3599,3600,25\n"
        second = "2026-11-30T23:30:00Z,3600,3603,3598,3602,0\n"
        third = "2026-12-01T00:00:00Z,3602,3605,3601,3604,50\n"
        bars, daily = wf.load_csv(io.StringIO(header + first + second + third))
        self.assertEqual(str(bars.index.tz), "UTC")
        self.assertEqual(daily.Close.tolist(), [3602, 3604])
        self.assertEqual(daily.High.tolist(), [3603, 3605])
        for bad in (first, third + second, second.replace("23:30", "23:15"),
                    second.replace("3603", "NaN"), second.replace("3603", "3601"),
                    second.replace("3598", "-1"), second.replace(",0\n", ",-1\n")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wf.load_csv(io.StringIO(header + first + bad))

    def test_training_requires_enough_already_settled_outcomes(self):
        def outcome(r, end=-1, reason="SL"):
            return SimpleNamespace(entry_date=NOW - timedelta(hours=5),
                                   exit_date=NOW + timedelta(minutes=end), closed=True,
                                   exit_reason=reason, rr_achieved=r, total_pnl=r * 20)

        n = wf.MIN_TRAIN_TRADES
        runs = {"baseline": [outcome(-1)] * n, "trend": [outcome(.2)] * (n - 1),
                "no_chase": [outcome(.5, end=1)] * n}
        runs["trend"] += [outcome(20, end=0), outcome(10, reason="End of data")]
        chosen, why, history = wf.fit_before(runs, NOW)
        self.assertEqual((chosen, why), ("baseline", "insufficient_training"))
        self.assertEqual((history["trend"]["n"], history["no_chase"]["n"]), (n - 1, 0))
        runs["trend"].append(outcome(.2))
        self.assertEqual(wf.fit_before(runs, NOW)[0], "trend")
        runs["trend"] = [outcome(-.2)] * n
        self.assertEqual(wf.fit_before(runs, NOW)[0], "baseline")
        self.assertEqual(wf.fit_before(runs, NOW + timedelta(minutes=2))[0], "no_chase")
        t = trade()
        t.closed, t.exit_reason = True, "End of data"
        self.assertEqual(bt.realized_entry_stats([t])["overall"]["n"], 0)

    def test_forward_direction_deducts_both_sides_once_and_skips_missing_labels(self):
        for sell in (False, True):
            t = trade(sell)
            sign = -1 if sell else 1
            t.entry_price += sign * .15  # adverse entry is already in the engine price
            out = wf.forward_returns([t], [3600, 3600 + sign * 5], .15, .10, 100)
            self.assertEqual(out["1"]["expectancy_r"], round((5 - .30 - .05) / 10.15, 4))
            self.assertEqual(out["3"], {"n": 0, "expectancy_r": None})

    def test_chronological_replay_vetoes_the_top_pick_without_substitution(self):
        # Per day: one losing range trade, then one profitable trend trade.
        # The no-chase arm vetoes the latter. Simulate real engine fills.
        index = pd.DatetimeIndex([pd.Timestamp("2026-12-01", tz="UTC") + pd.Timedelta(days=d, minutes=i*30)
                                  for d in range(3) for i in range(6)])
        bars = pd.DataFrame({"Open": 3600., "High": 3605., "Low": 3598., "Close": 3600.,
                             "Volume": 5., "ATR": 10.}, index=index)
        bars.loc[index[2::6], "Low"] = 3588
        bars.loc[index[4::6], ["High", "Close"]] = [3622, 3615]
        bars.loc[index[5::6], ["Open", "High"]] = [3605, 3608]

        def signals(window, *args):
            position = (len(window) - 1) % 6
            if position == 1:
                return [setup(market_regime="RANGE", breakout_distance_atr=.2),
                        setup(pattern="never substitute", market_regime="UPTREND", breakout_distance_atr=.1)]
            if position == 3:
                return [setup(market_regime="UPTREND", breakout_distance_atr=.8)]
            return []

        with patch.dict(os.environ, BT_DAILY_MODE="partial"), patch.object(wf, "MIN_TRAIN_TRADES", 1), \
                patch.multiple(bt, WARMUP_BARS=1, TRADE_COOLDOWN=1, BT_MAX_CONCURRENT=1,
                               BT_REQUIRE_TREND=False, BT_PAPER_INPUTS=True, BT_DELAY_TRAIL=False,
                               MOMENTUM_HOLD_EXIT=True, HYBRID_EXIT=True,
                               find_swings_ordered=lambda *a, **kw: [{}]*6,
                               detect_all_patterns=lambda *a, **kw: [{}],
                               add_volume_to_patterns=lambda p, *a: p,
                               generate_trade_setups=signals, detect_candlestick_patterns=lambda *a, **kw: [],
                               _inject_kline_scores=lambda *a: None, _inject_push_metadata=lambda *a, **kw: None):
            result = wf.study(bars, None, date(2026, 12, 2), 2)
        self.assertEqual([f["selected"] for f in result["folds"]], ["trend", "trend"])
        self.assertEqual([f["train"]["baseline"]["n"] for f in result["folds"]], [2, 4])
        test = result["out_of_sample"]
        self.assertEqual(test["baseline"]["n"], 4)
        self.assertEqual(test["trend"]["n"], 2)
        self.assertEqual(test["walk_forward"]["vetoed"], 2)
        self.assertGreater(test["walk_forward"]["net_r"], 0)
        self.assertLess(test["no_chase"]["net_r"], 0)
        self.assertNotIn("never substitute", json.dumps(result, allow_nan=False))
        with self.assertRaises(ValueError):
            wf.fold_starts(index[::-1], date(2026, 12, 2), 2)
        with self.assertRaises(ValueError):
            wf.fold_starts(index, date(2026, 12, 2), 3)


if __name__ == "__main__":
    unittest.main()
