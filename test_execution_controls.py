"""Offline analyzer → paper → status regressions. No external market or ledger."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None  # don't initialize a connection on import

import analyze_v3 as av
import backtest as bt
import paper_trade as pt
import xauusd_report as report
from xauusd_accounting import realized_day, stop_risk_usd


NOW = datetime(2026, 12, 23, 8, 50, tzinfo=timezone.utc)  # 16:50 HKT
TV = "TradingView (OANDA:XAUUSD)"
BULL = {"trend": "BULLISH", "strength": 2}
BEAR = {"trend": "BEARISH", "strength": 2}
NEUTRAL = {"trend": "NEUTRAL", "strength": 0}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.astimezone().replace(tzinfo=None)


def setup(**overrides):
    return {"pattern": "Double Bottom", "direction": "BUY", "entry_mode": "breakout",
            "entry_trigger": "已突破", "entry_price": 3600, "stop_loss": "$3590",
            "tp1": "$3610 (1:1 RR)", "tp2": "$3620 (2:1 RR)", "quality": "OK",
            "recommended_volume": 0.02, "priority": 2, "kline_confirmed": True,
            "seedable": True, "cron_push_eligible": True, "push_suppressed": False,
            "counter_trend_severity": "ALIGNED", **overrides}


def quote(*setups, at=NOW, **overrides):
    return {"date": at.astimezone(pt.HKT).date().isoformat(), "price": 3600,
            "generated_at": at.isoformat(), "price_bar_time": (at - timedelta(minutes=5)).isoformat(),
            "intraday_source": TV, "m15_source": TV, "data_source": TV,
            "exit_model": "hybrid", "time_quality": {"broker_utc_offset_hours": 0},
            "atr_30m": 10, "setups": list(setups), **overrides}


def signal(at=NOW):
    stamp = (at - timedelta(minutes=20)).isoformat()
    return {"signal": True, "bar_time": stamp, "bar_time_utc": stamp, "entry": 3598}


def bar(at, o=3605, h=3608, low=3600, c=3605):
    return {"datetime": pd.Timestamp(at).tz_convert("UTC").tz_localize(None),
            "open": o, "high": h, "low": low, "close": c}


def annotate(s, price, trend=BULL):
    av._inject_push_metadata([s], trend, trend, current_price=price, points=[], atr=10,
                             closes=[3600.] * 30, time_quality_override="normal", bar_time=NOW)
    return s


class Sandbox(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tmp = stack.enter_context(tempfile.TemporaryDirectory())
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.dict(os.environ, LIMIT_MODE_PUSH="0"))
        stack.enter_context(patch.multiple(
            pt, datetime=Clock, LOG_PATH=os.path.join(self.tmp, "paper_trade_log.json"),
            MARTINGALE_PATH=os.path.join(self.tmp, "paper_martingale.json"),
            _fetch_m30=Mock(side_effect=AssertionError("unexpected market fetch")),
            MAX_REPORT_AGE_MIN=10, MART_COST_PER_OZ=0.30, MART_REQUIRE_ALIGNED=True,
            MART_FIXED_LOT=False, MOMENTUM_HOLD_EXIT=True, HYBRID_EXIT=False))
        stack.enter_context(patch.multiple(
            report, datetime=Clock, REPORT_DIR=self.tmp,
            HISTORY_LOG=os.path.join(self.tmp, "push_history.json")))


class QuoteTests(Sandbox):
    def test_fallback_stale_and_invalid_quotes_cannot_open_or_consume(self):
        bad = [{"intraday_source": s} for s in ("gc_f", "Yahoo Finance GC=F", "PAXG-USD",
                                                "TradingView (OTHER:XAUUSD)", None, "")]
        bad += [{"generated_at": s} for s in (None, "", 123, "2026-12-23 08:50:00oops",
                                                (NOW - timedelta(minutes=11)).isoformat(),
                                                (NOW + timedelta(minutes=2)).isoformat())]
        bad += [{"price_bar_time": s} for s in (None, "NaT", (NOW - timedelta(minutes=41)).isoformat(),
                                                 (NOW + timedelta(minutes=2)).isoformat())]
        bad += [{"price": p} for p in (None, True, -1, 0, float("nan"), float("inf"))]
        for fields in bad:
            with self.subTest(fields=fields):
                d = quote(setup(), setup(entry_mode="boundary", seedable=False),
                          rebound_martingale=signal(), **fields)
                self.assertFalse(pt.seed_trades(d))
                state = pt.run_martingale_cycle(d)
                self.assertIsNone(state["open"])
                self.assertIsNone(state["last_signal_time"])
        self.assertFalse(os.path.exists(pt.LOG_PATH))
        d = quote(setup(), rebound_martingale=signal(), data_source=TV + "（M30/H1）| 日線: GC=F")
        del d["intraday_source"], d["price_bar_time"]  # old report
        self.assertTrue(pt.seed_trades(d))
        self.assertEqual(pt.run_martingale_cycle(d)["open"]["entry"], 3600)

    def test_cli_missing_clock_still_checks_existing_positions(self):
        path = os.path.join(self.tmp, "old.json")
        data = quote(setup())
        del data["generated_at"]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        with patch.object(pt, "_json_path", return_value=path), patch.object(pt, "check_outcomes") as check, \
                patch.object(pt, "seed_trades") as seed, patch.object(pt, "run_martingale_cycle") as s3:
            for argv in (["paper", "--seed-only"], ["paper"]):
                with patch.object(sys, "argv", argv):
                    pt.main()
            check.assert_called_once_with(data)
            seed.assert_not_called()
            s3.assert_not_called()

    def test_tv_clocks_and_m15_confirmation_are_independent(self):
        local = NOW.astimezone().replace(tzinfo=None)
        df = pd.DataFrame({"Close": [3600, float("nan")]}, index=[local, local + timedelta(minutes=30)])
        self.assertEqual(av._price_bar_time(df, TV), pt._iso_z(NOW))
        idx = pd.date_range(end=local - timedelta(minutes=5), periods=20, freq="15min")
        m15 = pd.DataFrame({"Open": 3598, "High": 3600, "Close": 3599}, index=idx)
        m15.loc[idx[-2], ["Close", "High"]] = [3601, 3602]
        with patch.object(av, "datetime", Clock):
            sig = av.detect_rebound_signal(m15, source=TV)
        self.assertTrue(sig["signal"])
        self.assertEqual(sig["bar_time"], str(idx[-2]))
        self.assertEqual(sig["bar_time_utc"], pt._iso_z(NOW - timedelta(minutes=20)))
        d = quote(setup(), rebound_martingale=sig)
        for bad in (dict(d, m15_source="paxg"), dict(d, m15_source=None),
                    *(dict(d, rebound_martingale=dict(sig, bar_time_utc=pt._iso_z(NOW - timedelta(minutes=m))))
                      for m in (10, 30, 300))):
            st = pt.run_martingale_cycle(bad)
            self.assertIsNone(st["last_signal_time"])
            self.assertFalse(st["shadow"])
        self.assertIsNotNone(pt.run_martingale_cycle(d)["open"])

    def test_s3_and_shadow_require_another_fresh_spot_quote_to_settle(self):
        at = NOW - timedelta(minutes=10)
        for shadow in (False, True):
            with self.subTest(shadow=shadow):
                pt.save_martingale_state(pt._martingale_fresh_state())
                d = quote(at=at, setups=[] if shadow else [setup()], rebound_martingale=signal(at))
                before = pt.run_martingale_cycle(d)
                self.assertTrue(before["shadow"] if shadow else before["open"])
                for bad in (d, quote(price=3625, intraday_source="gc_f"),
                            quote(price=3575, price_bar_time="2026-12-22T08:30:00Z")):
                    self.assertEqual(pt.run_martingale_cycle(bad), before)
                # A valid price can close even when the signal payload is missing.
                closed = pt.run_martingale_cycle(quote(price=3601))
                row, = closed["shadow_trades" if shadow else "trades"]
                self.assertEqual((row["entry_data_source"], row["close_data_source"]), ("tv", "tv"))
                self.assertEqual(row["pnl_usd"], 0.70)
                self.assertEqual(closed["n_wins"], 0 if shadow else 1)

    def test_explicitly_mismatched_entry_never_settles_against_spot(self):
        at = NOW - timedelta(minutes=10)
        st = pt.run_martingale_cycle(quote(setup(), at=at, rebound_martingale=signal(at)))
        st["open"]["entry_data_source"] = "gc_f"
        pt.save_martingale_state(st)
        self.assertEqual(pt.run_martingale_cycle(quote(price=3575)), st)
        self.assertTrue(pt.seed_trades(quote(setup())))
        log = pt.load_log()
        log["trades"][0].update(entry_data_source="gc_f", seeded_time=pt._iso_z(at))
        pt.save_log(log)
        with patch.object(pt, "_fetch_m30", return_value=(pd.DataFrame([bar(NOW, low=3580)]), "tv")):
            pt.check_outcomes(quote())
        self.assertIn("venue_warning", pt.load_log()["trades"][0])

    def test_s3_fixed_size_matches_repricing_the_same_fills_net_of_cost(self):
        def replay(fixed):
            pt.save_martingale_state(pt._martingale_fresh_state())
            with patch.object(pt, "MART_FIXED_LOT", fixed):
                for i, move in enumerate((-1, -1, -1, 1)):
                    at = NOW + timedelta(minutes=15*i)
                    with patch.object(pt, "_mart_now", return_value=at):
                        pt.run_martingale_cycle(quote(setup(), at=at, rebound_martingale=signal(at)))
                    end = at + timedelta(minutes=10)
                    with patch.object(pt, "_mart_now", return_value=end):
                        st = pt.run_martingale_cycle(quote(at=end, price=3600 + move))
            return st["trades"]

        sized = replay(False)
        self.assertEqual([t["lot"] for t in sized], [.01, .02, .04, .01])
        self.assertIn("固定 0.01 lot", report.build_status(quote()))
        fixed = replay(True)
        self.assertEqual([t["lot"] for t in fixed], [.01] * 4)
        invalid = [dict(sized[0], **kw) for kw in ({"lot": 0}, {"cost_usd": None},
                   {"verified": False}, {"entry_data_source": "gc_f"}, {"pnl_usd": float("nan")})]
        comp = report._fixed_lot_comparison(sized + invalid)
        self.assertEqual(comp, {"n": 4, "booked_usd": -8.40, "fixed_usd": -3.20, "unknown_source": 0})
        self.assertAlmostEqual(comp["fixed_usd"], sum(t["pnl_usd"] for t in fixed))
        legacy = dict(sized[0], entry_data_source=None)
        self.assertEqual(report._fixed_lot_comparison([legacy])["unknown_source"], 1)


class AccountingTests(Sandbox):
    def test_overnight_loss_counts_on_hkt_close_day_and_stops_only_its_book(self):
        midnight = datetime(2026, 12, 22, 16, tzinfo=timezone.utc)
        rows = [{"id": str(i), "status": "CLOSED", "pnl_r": r, "pattern": "Flag",
                 "closed_time": pt._iso_z(midnight + timedelta(minutes=i)),
                 "seeded_date": "2026-12-22" if i == 0 else "2026-12-23"}
                for i, r in enumerate((-1, -1, -1, .5, -1))]
        rows += [dict(rows[0], id="yesterday", closed_time="2026-12-22T15:59:59Z"),
                 dict(rows[0], id="unverified", pnl_r=10, verified=False),
                 dict(rows[0], id="experiment", pnl_r=5, push_suppressed=True)]
        log = {"trades": [rows[0].copy(), {"status": "CANCELLED"}], "history": rows}
        pt.save_log(log)
        stats = report.paper_stats()
        self.assertEqual((stats["n"], stats["open_live"], len(stats["lines"])), (6, 0, 6))
        self.assertEqual((stats["today_r"], stats["sum_r"], stats["exp_sum_r"]), (-3.5, -4.5, 5))
        self.assertIn("Today: -3.5R", report.build_status(quote()))
        mirror = pt._book_view(log, False)
        self.assertEqual(pt._daily_loss_r(mirror), stats["today_r"])
        self.assertIn("Daily loss limit", pt.discipline_check(mirror, "BUY", .01, 3590, 3600, 10)[1])
        self.assertFalse(pt.seed_trades(quote(setup())))
        self.assertTrue(pt.seed_trades(quote(setup(), setup(entry_mode="fib", push_suppressed=True))))
        self.assertEqual((report.paper_stats()["open_live"], report.paper_stats()["exp_live"]), (0, 1))
        self.assertEqual(realized_day({"close_time": "2026-12-22 16:00:00"}), "2026-12-23")
        self.assertEqual(realized_day({"seeded_date": "2026-12-20"}), "2026-12-20")

    def test_model_comes_from_report_and_survives_later_model_change(self):
        self.assertIs(pt._report_exit_pin({}), True)
        self.assertFalse(pt.seed_trades(quote(setup(), exit_model="typo")))
        for model, pin in (("hybrid", "hybrid"), ("fixed-tp2", False), ("momentum-hold", True)):
            with self.subTest(model=model):
                pt.save_log({"trades": [], "history": []})
                self.assertTrue(pt.seed_trades(quote(setup(), exit_model=model)))
                log = pt.load_log()
                trade, = log["trades"]
                self.assertEqual(trade["exit_model"], pin)
                self.assertEqual((trade["risk_amount"], trade["risk_usd"]), (10, 20))
                trade["seeded_time"] = pt._iso_z(NOW - timedelta(minutes=110))
                pt.save_log(log)
                bars = pd.DataFrame([bar(NOW - timedelta(minutes=80), 3600, 3621, 3595, 3605),
                                     bar(NOW - timedelta(minutes=50), 3605, 3606, 3599, 3600)])
                with patch.object(pt, "_fetch_m30", return_value=(bars, "tv")):
                    pt.check_outcomes(quote(exit_model="fixed-tp2"))
                if model != "fixed-tp2":
                    closed, = pt.load_log()["history"]
                    self.assertEqual(closed["pnl_r"], .99 if model == "hybrid" else .33)
                else:
                    self.assertEqual(len(pt.load_log()["trades"]), 1)  # no break-even stop

    def test_historical_report_uses_its_clock_and_model(self):
        at = NOW - timedelta(days=7)
        bars = pd.DataFrame([bar(at + timedelta(minutes=30))])
        with patch.object(pt, "_fetch_m30", return_value=(bars, "tv")), \
                patch.object(pt, "_simulate_staged_exit", wraps=pt._simulate_staged_exit) as sim:
            pt.run_backtest(quote(setup(), at=at))
            self.assertEqual(sim.call_args.kwargs["exit_model"], "hybrid")
            self.assertEqual(sim.call_args.kwargs["seed_dt"], at)
            pt.run_backtest(quote(setup(), at=at, intraday_source="gc_f"))
            pt.run_backtest(quote(setup(), at=at.replace(hour=7)))
            self.assertEqual(sim.call_count, 1)

    def test_risk_is_sized_from_the_quoted_stop_and_recommended_lots(self):
        s = annotate(setup(risk_amount=10), 3600)
        self.assertEqual((s["risk_amount"], s["recommended_volume"], s["risk_usd"]), (10, .02, 20))
        self.assertIn("US$20.00（0.02 lot", report.build_format_a(quote(), [s]))
        self.assertEqual(stop_risk_usd("$3,600", "$3,610", .03), 30)
        for bad in (0, None, True, "nan", -1):
            self.assertIsNone(stop_risk_usd(3600, 3590, bad))
        self.assertIn("未確認", report.build_format_a(quote(), [dict(s, recommended_volume=None)]))

    def test_status_sign_and_analyzer_output_paths(self):
        for result, pnl, text in (("Timeout (100 bars)", .3, "✅ F Timeout +0.3R"),
                                  ("SL", .2, "✅ F SL +0.2R"), ("TP", -.2, "❌ F TP -0.2R"),
                                  ("Trail", 0, "➖ F TP +0R")):
            self.assertEqual(report._format_c_line(dict(pattern="F", result=result, pnl_r=pnl)), text)
        for path in ("quote.md", "quote.json"):
            self.assertEqual(av._report_output_paths(path, True), ("quote.md", "quote.json"))
        self.assertEqual(av._report_output_paths("note.md", False), ("note.md", None))

    def test_invalid_numeric_settings_warn_and_use_defaults(self):
        for raw, expected in (("8", 8), ("+14", 14), ("-12", -12), ("15", -3), ("nan", -3), ("3.5", -3)):
            with patch.dict(os.environ, BROKER_UTC_OFFSET_HOURS=raw):
                for module in (av, pt):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        val = module._env_int("BROKER_UTC_OFFSET_HOURS", -3, "test", -12, 14)
                    self.assertEqual(val, expected)
                    self.assertEqual(bool(buf.getvalue()), expected == -3)
        with patch.dict(os.environ, SPIKE_ATR_MULT="inf", MART_COST_PER_OZ="nan"):
            self.assertEqual(av._env_float("SPIKE_ATR_MULT", 3, "test"), 3)
            self.assertEqual(pt._env_float("MART_COST_PER_OZ", .30, "test", allow_zero=True), .30)


class ResearchTests(Sandbox):
    def test_trend_gate_only_changes_the_opt_in_run(self):
        def trades(day, hour):
            return bt.setups_to_trades([setup()], 3600, 10, 0, NOW, day, hour)

        with patch.object(bt, "BT_REQUIRE_TREND", False):
            self.assertEqual(len(trades(NEUTRAL, NEUTRAL)), 1)
        with patch.object(bt, "BT_REQUIRE_TREND", True):
            self.assertFalse(trades(NEUTRAL, NEUTRAL))
            self.assertFalse(trades(BULL, BEAR))
            self.assertEqual(len(trades(NEUTRAL, BULL)), 1)

    def test_pinned_atr_and_delayed_trail_keep_tp1_break_even(self):
        for pinned, delay, expected in ((False, False, 3613.5), (True, False, 3603), (True, True, 3600.15)):
            with patch.multiple(bt, BT_PAPER_INPUTS=pinned, BT_DELAY_TRAIL=delay, MOMENTUM_HOLD_EXIT=True,
                                HYBRID_EXIT=True, TRAIL_PROFIT_ATR=2, TRAIL_STOP_ATR=1.5):
                t = bt.Trade(0, NOW, "BUY", "Flag", 3600, 3590, 3610, 3630, 10, .02, True, "HIGH", "1:1")
                bt.simulate_trade_on_bar(t, 3619, 3595, 3618, 3, bar_open=3600)
                self.assertTrue(t.tp1_hit and t.trail_active)
                self.assertAlmostEqual(t.trail_stop, expected)
                if delay:
                    bt.simulate_trade_on_bar(t, 3622, 3616, 3621, 3, bar_open=3618)
                    self.assertAlmostEqual(t.trail_stop, 3606)


class LimitTests(Sandbox):
    first = NOW - timedelta(minutes=50)  # 08:00 UTC; next bar is still forming

    def place(self, *, mode="boundary", sell=False, first=None):
        price = 3595 if sell else 3605
        s = setup(entry_mode=mode, entry_trigger="等觸價", priority=3)
        if sell:
            s.update(direction="SELL", stop_loss="$3610", tp1="$3590", tp2="$3580")
        annotate(s, price, BEAR if sell else BULL)
        self.assertTrue(s["cron_push_eligible"] and s["push_suppressed"])
        self.assertFalse(s["seedable"] or av.push_eligible(s))
        self.assertFalse(pt.seed_trades(quote(s, price=price)))  # placed, not filled
        log = pt.load_log()
        order, = log["pending"]
        order["placed_time"] = pt._iso_z((first or self.first) - timedelta(minutes=5))
        pt.save_log(log)
        return log

    def test_pullback_and_bullish_fib_decide_by_price_not_status_text(self):
        pattern = dict(type="Bear Flag", retrace_pct=.3, flag_range=10, flag_high=3610,
                       flag_low=3600, pole_start_price=3700, pole_end_price=3600)
        price = 3604.996
        s = av._emit_pullback("BEARISH", pattern, price, 10, BEAR, BEAR,
                              av.trail_stop_text(10), False, .02, 3600, True)
        s["kline_confirmed"] = True
        annotate(s, price, BEAR)
        self.assertEqual(s["entry_price"], 3604.996)
        self.assertTrue(s["seedable"] and s["cron_push_eligible"] and s["push_suppressed"])
        self.assertFalse(av.push_eligible(s))
        self.assertTrue(pt.seed_trades(quote(s, price=price)))
        self.assertEqual(pt.load_log()["trades"][0]["entry"], 3604.996)
        for mode, spot, expected in (("fib", 3600, True), ("fib", 3601, False),
                                     ("pullback", 3601, False), ("breakout", 3600, False)):
            candidate = annotate(setup(entry_mode=mode, entry_status="⏳ 等待突破 0.618 Fib"), spot)
            self.assertEqual(candidate["seedable"], expected)
            self.assertEqual(candidate["cron_push_eligible"], expected)

    def test_boundary_rounding_and_fib_targets_do_not_bypass_quality(self):
        for side, direction, sign in (("BULLISH", "BUY", 1), ("BEARISH", "SELL", -1)):
            for entry in (3600, 3600.125, 3600.996):
                atr = 10.006
                stop = av._boundary_entry_sl(dict(support=entry, resistance=entry), direction, atr, 3605)
                self.assertGreaterEqual((entry - stop) * sign,
                                        pt.SL_MIN_ATR_MULT * round(atr, 2))
            tp1, _, tp2, _ = av._fib_targets(side, 3600, 10, 3600 + sign * 30, 3600 + sign * 5, "Fib")
            self.assertEqual((tp1, tp2), (3600 + sign * 10, 3600 + sign * 20))
            near, *_ = av._fib_targets(side, 3600, 10, 3600 + sign * 6, tp2, "Fib")
            self.assertEqual(av._quality_from_rr(av._rr(3600, near, 10)), "POOR_RR")
        self.assertEqual(av._quality_from_rr(av._rr(3600, 3600.1, .1)), "OK")

    def test_repeated_setup_fills_original_order_with_original_model_and_size(self):
        self.place()
        s = setup(entry_mode="boundary", push_suppressed=True, entry_price=3599,
                  stop_loss="$3589", recommended_volume=.01)
        self.assertFalse(pt.seed_trades(quote(dict(s, seedable=False), price=3604)))
        self.assertFalse(pt.seed_trades(quote(s, price=3599, intraday_source="gc_f")))
        self.assertEqual(report.paper_stats()["resting"], 1)
        self.assertTrue(pt.seed_trades(quote(s, price=3599, exit_model="momentum-hold")))
        log = pt.load_log()
        self.assertFalse(log["pending"])
        t, = log["trades"]
        self.assertEqual((t["entry"], t["stop_loss"], t["lot_size"], t["exit_model"]), (3600, 3590, .02, "hybrid"))
        self.assertEqual(log["pending_history"][0]["trade_id"], t["id"])
        self.assertEqual(report.paper_stats()["exp_live"], 1)

    def test_sell_fill_skips_forming_and_non_spot_bars(self):
        self.place(mode="fib0786", sell=True)
        bars = pd.DataFrame([bar(self.first, 3595, 3600, 3592, 3597)])
        for venue, lag in (("gc_f", 50), ("tv", 95), ("tv", 20), ("tv", 50)):
            with patch.object(pt, "_fetch_m30", return_value=(bars, venue)), \
                    patch.object(pt, "_series_lag_minutes", return_value=lag):
                if lag == 20:
                    bars.loc[0, "datetime"] += pd.Timedelta(minutes=30)
                pt.check_outcomes(quote())
                if lag == 20:
                    bars.loc[0, "datetime"] -= pd.Timedelta(minutes=30)
            if venue != "tv" or lag != 50:
                self.assertEqual(pt.load_log()["pending"][0]["bars_waited"], 0)
        t, = pt.load_log()["trades"]
        self.assertEqual((t["direction"], t["seeded_time"], t["entry_fill_model"]),
                         ("SELL", pt._iso_z(self.first), "limit_touch"))

    def test_same_bar_stop_is_gap_aware_and_counts_only_in_experiment(self):
        self.place()
        frame = pd.DataFrame([bar(self.first, 3585, 3605, 3580, 3587)])
        with patch.object(pt, "_fetch_m30", return_value=(frame, "tv")):
            pt.check_outcomes(quote())
        log = pt.load_log()
        self.assertFalse(log["pending"] or log["trades"])
        t, = log["history"]
        self.assertEqual((t["result"], t["close_price"], t["verified"]), ("SL", 3584.85, True))
        self.assertLess(t["pnl_r"], -1)
        self.assertEqual(pt._daily_loss_r(pt._book_view(log, False)), 0)
        self.assertEqual(report.paper_stats()["exp_sum_r"], t["pnl_r"])
        self.assertTrue(pt.seed_trades(quote(setup())))  # no experimental cooldown

    def test_blocked_touch_waits_until_an_allowed_bar(self):
        danger = self.first - timedelta(minutes=30)  # 07:30 broker
        log = self.place(first=danger)
        pt._process_pending_orders(log, pd.DataFrame([bar(danger)]), quote(), "tv")
        self.assertIn("Danger hour", log["pending"][0]["last_block"])
        log["trades"].append({"status": "LIVE", "direction": "SELL", "push_suppressed": True})
        pt._process_pending_orders(log, pd.DataFrame([bar(self.first)]), quote(), "tv")
        self.assertIn("Opposite", log["pending"][0]["last_block"])
        log["trades"][0]["push_suppressed"] = False  # opposite position belongs to mirror
        third = pd.DataFrame([bar(self.first + timedelta(minutes=30))])
        filled = pt._process_pending_orders(log, third, quote(), "tv", now=NOW + timedelta(minutes=15))
        self.assertEqual(filled, (1, 0))
        self.assertEqual(log["pending_history"][0]["bars_waited"], 3)

    def test_expiry_counts_unique_completed_bars_not_cron_calls(self):
        self.assertEqual(pt.PENDING_MAX_BARS, bt.LIMIT_ORDER_MAX_BARS)
        first = self.first - timedelta(minutes=47 * 30)
        log = self.place(first=first)
        rows = [bar(first + timedelta(minutes=i * 30), low=3601) for i in range(48)]
        partial = pd.DataFrame([rows[0]] + rows[:47])
        for _ in range(2):
            self.assertEqual(pt._process_pending_orders(log, partial, quote(), "tv"), (0, 0))
            self.assertEqual(log["pending"][0]["bars_waited"], 47)
        self.assertEqual(pt._process_pending_orders(log, pd.DataFrame(rows), quote(), "tv"), (0, 1))
        self.assertEqual(log["pending_history"][0]["status"], "EXPIRED")
        self.assertFalse(log["trades"] or log["history"])

    def test_missing_fill_window_cancels_instead_of_guessing(self):
        log = self.place(first=self.first - timedelta(hours=1))
        pt._process_pending_orders(log, pd.DataFrame([bar(self.first)]), quote(), "tv")
        self.assertEqual(log["pending_history"][0]["status"], "CANCELLED")
        self.assertFalse(log["pending"] or log["trades"])


if __name__ == "__main__":
    unittest.main()
