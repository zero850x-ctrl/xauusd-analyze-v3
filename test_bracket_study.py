"""Fixed brackets, entry-time net reward and charged hybrid fills. Synthetic M30 only."""
from dataclasses import replace
import json
import sys
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import backtest as bt
import replay_brackets as study
import replay_entries as reference
import xauusd_entry as signals
from test_range_entries import K, PRICES, days, market
from test_signal_sources import HybridCase, sample
from xauusd_accounting import EntryControls


class StructureTests(unittest.TestCase):
    def test_one_mill_and_one_round_trip_on_each_side_of_the_ratio(self):
        for side, sign in (("BUY", 1), ("SELL", -1)):
            def terms(gain):
                return study.economics(side, 3600, 3600-sign*10, 3600+sign*gain, 3600+sign*20)

            edge = terms(10.6)
            self.assertEqual((edge["loss_per_oz"], edge["gain_per_oz"]), (10.3, 10.3))
            self.assertEqual((edge["rr_tp1_net"], edge["margin_per_oz"], edge["net_pass"]), (1, 0, True))
            self.assertAlmostEqual(edge["tp1_then_be"], 1/3)
            self.assertAlmostEqual(edge["tp2_then_be"], (1+19.7/10.3)/3)
            short = terms(10.599)
            self.assertEqual(short["margin_per_oz"], -.001)
            self.assertFalse(short["net_pass"])
            self.assertFalse(terms(11.199)["stress_pass"])
            self.assertTrue(terms(11.2)["stress_pass"])
            with self.assertRaises(ValueError):
                terms(-1)

    def test_opposing_pivot_requires_right_confirmation_and_survives_until_breached(self):
        bars = market()
        event = next(signals.range_breaks(bars))
        idx = bars.index
        bars.loc[idx[[K-61, K-40, K-30]], "High"] = [3604, 3640, 3621.123]
        levels = study.structure(bars, event)
        self.assertEqual((levels.objective, levels.obstacle, levels.room_tp2), (3660, 3621.123, 3620.123))
        self.assertEqual(levels.room_tp1, 3612.436)
        bars.loc[idx[K-26], "High"] = 3630
        self.assertEqual(study.structure(bars, event).obstacle, 3630)
        # A high with only one right neighbour before the signal is not confirmed.
        reclaim = sample("sweep_reclaim")
        ev = next(signals.reclaims(reclaim))
        reclaim.loc[idx[K-2], "High"] = 3601
        self.assertEqual(study.structure(reclaim, ev).obstacle, 3640)
        reclaim.loc[idx[K-3], "High"] = 3602
        self.assertEqual(study.structure(reclaim, ev).obstacle, 3602)
        with self.assertRaises(ValueError):
            study.structure(bars, replace(event, index=59))

    def test_stop_padding_floor_and_targets_round_conservatively_both_directions(self):
        self.assertEqual(signals.stop_floor(1.5), 1.2)
        self.assertEqual(signals.stop_floor(1.50001), 1.201)
        for sell in (False, True):
            bars = market(sell)
            ev = next(signals.range_breaks(bars))
            sign = ev.sign
            padded = study.structure(bars, replace(ev, atr=10.0001))
            self.assertEqual(padded.local_stop, 3600-sign*13.001)
            self.assertEqual(padded.room_tp2, 3600+sign*58.999)
            self.assertEqual(padded.room_tp1, 3600+sign*36.461)
            floor = study.structure(bars, replace(ev, atr=30))
            self.assertEqual(floor.local_stop, 3600-sign*19)
            self.assertEqual(signals.opening_veto(
                replace(ev, atr=.2), "fresh", 3600+sign, 3600, 3600+sign*1.3, 3600+sign*2),
                "invalid_targets")


class ReplayTests(HybridCase):
    def preview(self, bars, source="fresh", controls=EntryControls()):
        cut = bars.iloc[:K+2]
        result = study.observe(cut, days(cut), K+1, preview=True, controls=controls)
        self.assertTrue(result["shadow_only"])
        self.assertNotIn("push_candidates", result)
        json.dumps(result, allow_nan=False)
        return result["signals"][source]["brackets"]

    def run_book(self, bars, controls=EntryControls()):
        data = study.study(bars, days(bars), bars.index[K].date(), 1, controls=controls)
        json.dumps(data, allow_nan=False)
        self.assertEqual(len(data["strategies"]), 24)
        for name, r in data["strategies"].items():
            self.assertEqual(r["signals"], r["eligible"]+sum(r["signal_vetoes"].values()))
            self.assertEqual(r["eligible"], r["fills"]+sum(r["portfolio_vetoes"].values()))
            self.assertEqual(r["fills"], r["n"]+r["marks_excluded"])
            self.assertEqual(r["n"], data["folds"][0]["test"][name]["n"])
            if name.endswith("_net"):
                self.assertEqual((r["eligible"], r["n"]), (r["eligible_net_pass"], r["net_pass"]))
        return data["strategies"]

    def test_each_leg_frozen_separately_and_reference_results_unchanged(self):
        for source in signals.SOURCES:
            for sell in (False, True):
                bars = market(sell) if source == "fresh" else sample(source, sell)
                plans = self.preview(bars, source)
                for key in ("tp1", "tp2"):
                    self.assertEqual(plans["stop"][key], plans["original"][key])
                    self.assertEqual(plans["both"][key], plans["target"][key])
                self.assertEqual(plans["target"]["stop"], plans["original"]["stop"])
                self.assertEqual(plans["both"]["stop"], plans["stop"]["stop"])
                new = self.run_book(bars)
                old = reference.study(bars, days(bars), bars.index[K].date(), 1, sources=True)
                a = old["strategies"][source]
                b = new[source+".original"]
                for k in ("n", "net_r", "net_usd", "stress_r", "signal_vetoes", "portfolio_vetoes"):
                    self.assertEqual(a[k], b[k])
                t, = new[source+".both_net"]["trades"]
                self.assertEqual(t["quoted_entry"], bars.Open.iat[K+1])
                self.assertEqual((t["tp1_hit"], t["tp2_hit"], t["exit_reason"]), (True, True, "Trailing stop"))
                self.assertEqual(t["signal_date"], str(bars.index[K]))
                self.assertEqual(t["entry_date"], str(bars.index[K+1]))
                self.assertEqual(t["rr_tp1_net"], plans["both"]["rr_tp1_net"])
                self.assertGreaterEqual(t["rr_tp1_net"], 1)

    def test_reprice_open_only_never_move_bracket_or_repair_poor_signal(self):
        bars = market()
        bars.loc[bars.index[K+1], PRICES] = [3604.7, 3605, 3603, 3604]
        a = self.preview(bars)
        self.assertEqual(a["original"]["rr_tp1_net"], 1.)
        self.assertEqual(a["original"]["net_status"], "eligible_before_exposure")
        bars.loc[bars.index[K+1], "Open"] += .001
        b = self.preview(bars)
        self.assertEqual(b["original"]["net_status"], "insufficient_net_tp1")
        self.assertEqual(b["original"]["status"], "eligible_before_exposure")
        for name in study.VARIANTS:
            for k in ("stop", "tp1", "tp2"):
                self.assertEqual(a[name][k], b[name][k])
        result = self.run_book(bars)
        net = result["fresh.original_net"]
        self.assertEqual((net["n"], net["median_net_tp1"], net["stress_r"]), (0, None, None))
        self.assertEqual(net["signal_vetoes"], {"insufficient_net_tp1": 1})
        self.assertEqual(net["vs_gross"]["removed"], 1)
        self.assertAlmostEqual(net["vs_gross"]["delta_r"], -result["fresh.original"]["net_r"], places=4)
        bars = sample("ma_reclaim")
        bars.loc[bars.index[K+1], PRICES] = [3596, 3602, 3596, 3601]
        self.assertEqual(self.preview(bars, "ma_reclaim")["target"]["status"], "signal_rr")

    def test_new_brackets_are_scanned_before_the_old_rr_filter(self):
        bars = market()
        bars.loc[bars.index[K-14], "Low"] = 3555
        plans = self.preview(bars)
        self.assertEqual(plans["original"]["status"], "signal_rr")
        self.assertEqual(plans["both"]["net_status"], "eligible_before_exposure")
        r = self.run_book(bars)["fresh.both_net"]
        self.assertEqual((r["n"], r["vs_original"]["added"]), (1, 1))
        self.assertAlmostEqual(r["net_usd"], r["vs_original"]["delta_usd"], places=2)

    def test_spent_target_unclippable_stop_and_opening_gap_are_vetoes(self):
        bars = market()
        bars.loc[bars.index[K-30], "High"] = 3608
        self.assertEqual(self.preview(bars)["both"]["status"], "spent_target")
        bars = market()
        bars.loc[bars.index[K-1], "Low"] = 3560
        self.assertEqual(self.preview(bars)["stop"]["status"], "signal_stop_too_wide")
        bars = market()
        bars.loc[bars.index[K-14], "Low"] = 3500
        bars.loc[bars.index[K+1], PRICES] = [3617.001, 3618, 3617, 3618]
        self.assertEqual(self.preview(bars)["both"]["status"], "open_stop_too_wide")
        gap = market().drop(bars.index[K+1])
        self.assertEqual(self.preview(gap)["both"]["status"], "gap")

    def test_future_wicks_cannot_change_quote_and_only_real_closes_count(self):
        bars = market()
        old = self.preview(bars)
        bars.loc[bars.index[K+1:], ["High", "Low", "Close", "ATR"]] = [3800, 3400, 3401, 200]
        self.assertEqual(self.preview(bars), old)
        t, = self.run_book(bars)["fresh.both_net"]["trades"]
        self.assertEqual((t["bars_held"], t["tp1_hit"], t["exit_reason"]), (1, False, "Stop loss"))
        self.assertAlmostEqual(t["planned_r"], -1)
        self.assertLess(t["rr"], -1)
        still_live = self.run_book(market().iloc[:K+2])["fresh.both_net"]
        self.assertEqual((still_live["marks_excluded"], still_live["n"], still_live["trades"]), (1, 0, []))
        bars = market()
        bars.loc[bars.index[K+2], PRICES] = [3580, 3582, 3578, 3581]
        t, = self.run_book(bars)["fresh.both_net"]["trades"]
        self.assertLess(t["planned_r"], -1)
        self.assertEqual(t["exit"], 3579.85)

    def test_tp1_only_banks_one_third_and_net_gate_does_not_override_risk(self):
        bars = market()
        bars.loc[bars.index[K+1:K+3], PRICES] = [
            [3600.625, 3637, 3599, 3601], [3602, 3603, 3600, 3601]]
        for sell in (False, True):
            if sell:
                bars[PRICES] = 7200-bars[["Open", "Low", "High", "Close"]].to_numpy()
            t, = self.run_book(bars)["fresh.both_net"]["trades"]
            self.assertEqual((t["bars_held"], t["tp1_hit"], t["tp2_hit"]), (2, True, False))
            self.assertAlmostEqual(t["exit"], t["entry"])
            self.assertAlmostEqual(t["planned_r"], t["rr_tp1_net"]/3)
        bars = sample("sweep_reclaim")
        cap = EntryControls(risk_usd=20)
        outcome = self.run_book(bars, cap)
        self.assertEqual(outcome["sweep_reclaim.original"]["portfolio_vetoes"], {"below minimum lot": 1})
        t, = outcome["sweep_reclaim.both_net"]["trades"]
        self.assertEqual((t["position"], t["planned_loss_usd"]), (.01, 16.18))
        self.assertEqual(self.preview(bars, "sweep_reclaim", EntryControls(risk_usd=10))["both"]["net_status"],
                         "below minimum lot")
        self.assertEqual(self.preview(bars.shift(freq="-4h"), "sweep_reclaim")["both"]["status"], "danger_hour")
        with patch.object(bt, "HYBRID_EXIT", False), self.assertRaises(ValueError):
            self.preview(bars)


if __name__ == "__main__":
    unittest.main()
