"""R16: decisions before labels, executable failure exits and independent price feeds."""
from datetime import date
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

if __name__ == "__main__":
    sys.modules["tvDatafeed"] = None

import replay_false_break as study
from replay_wait import FAILED_EXIT
from test_range_entries import K, market
from test_signal_sources import HybridCase
from test_tp1_selection import LOSS, WIN, tape
from test_tp1_study import FLAT, RETURN, candles


BACK = (3600, 3602, 3595, 3599)  # exactly the old high; sell tests are mirrored


def scenario(path, sell=False, *, gap=False, price=False):
    bars = candles([FLAT]*30+path, sell)
    if gap:
        bars.index = bars.index[:31].append(bars.index[31:]+pd.Timedelta(days=2))
    t, event = tape(bars, [30], sell)[30]
    rows = bars[["High", "Low", "Close", "Open"]].to_numpy()
    if price:
        return study.price_path(event, rows, bars.index)
    return study.tp.simulate(t, rows, bars.index, "two_early", .01, watch=event)


class WarningTests(HybridCase):
    def test_first_close_not_wick_and_exit_open_not_its_high_low_or_close(self):
        for sell in (False, True):
            for row in ((3597, 3650, 3500, 3640), (3597, 3597, 3597, 3597)):
                f = scenario([FLAT, BACK, row], sell)
                self.assertEqual((f.warning_bar, f.first_bar, f.trade.bars_held), (2, None, 3))
                self.assertEqual(f.trade.exit_reason, FAILED_EXIT)
                self.assertAlmostEqual(f.trade.total_pnl, -6.6)
                self.assertLess(f.trade.max_adverse, 6)
                self.assertLess(f.trade.max_favorable, 3)
            self.assertEqual(scenario([FLAT]*5+[BACK, WIN], sell).warning_bar, 6)
            self.assertIsNone(scenario([FLAT]*6+[BACK, WIN], sell).warning_bar)

    def test_barriers_preempt_warning_and_an_open_gap_cannot_be_erased(self):
        for sell in (False, True):
            stop = scenario([LOSS, WIN], sell)
            hit = scenario([(3600, 3617, 3595, 3598), RETURN], sell)
            self.assertIsNone(stop.warning_bar)
            self.assertIsNone(hit.warning_bar)
            self.assertEqual(hit.first_bar, 1)
            gap = scenario([BACK, (3582, 3642, 3580, 3610)], sell, gap=True)
            self.assertEqual((gap.warning_bar, gap.trade.exit_reason), (1, "Stop loss"))
            self.assertAlmostEqual(gap.trade.total_pnl, -18.3*2)
            pending = scenario([BACK], sell)
            self.assertTrue(pending.marked)
            self.assertEqual(pending.warning_bar, 1)

    def test_price_only_path_is_symmetric_and_censors_unordered_or_missing_data(self):
        for sell in (False, True):
            def price(path, **kw):
                return scenario(path, sell, price=True, **kw)

            self.assertEqual(price([BACK, LOSS])["result"], "failure")
            self.assertEqual(price([BACK, WIN])["result"], "success")
            self.assertEqual(price([BACK, LOSS])["warning_at"], price([BACK])["warning_at"])
            self.assertIsNone(price([LOSS])["warning_bar"])
            self.assertEqual(price([BACK, WIN], gap=True)["result"], "gap")
            unresolved = [price([BACK]), price([BACK]+[FLAT]*11), price([BACK, (3600, 3611, 3589, 3600)])]
            d = study.detection(unresolved)
            self.assertEqual(d["outcomes"], dict(pending=1, timeout=1, ambiguous=1))
            self.assertEqual((d["n"], d["unscored_warnings"], d["precision"], d["recall"]), (0, 3, None, None))
            self.assertEqual(price([FLAT]*11+[WIN])["result"], "success")

    def test_price_study_uses_signal_date_and_own_warmup(self):
        bars = market().iloc[K-80:K+4].copy()
        result = study.price_study(bars, bars.index[74].date())
        self.assertEqual(result["first_signal_from"], str(bars.index[80]))
        self.assertEqual(result["validation"]["outcomes"], {"success": 1})
        self.assertEqual(study.price_study(bars.iloc[1:], bars.index[0].date())["observations"], [])
        bars.loc[bars.index[81], "Open"] = 3600
        self.assertEqual(study.price_study(bars, bars.index[0].date())["rejected"], {"already_back": 1})

    def test_risk_sets_exclude_resolved_events_but_include_later_warnings(self):
        d = study.detection([scenario(p, price=True) for p in (
            [BACK, LOSS], [FLAT, BACK, WIN], [FLAT, FLAT, LOSS], [WIN], [BACK])])
        self.assertEqual((d["n"], d["caught"], d["false_alarms"], d["missed"]), (4, 1, 1, 1))
        self.assertEqual((d["precision"], d["recall"], d["median_lead_bars"]), (.5, .5, 1))
        self.assertEqual(d["by_age"][0]["controls"], 2)
        self.assertEqual(d["by_age"][1]["controls"], 1)
        self.assertEqual((d["matched_precision"], d["matched_control_failure"]), (.5, .75))


class PortfolioTests(HybridCase):
    def run_path(self, path, *, focus=True, start=159):
        bars = candles([FLAT]*30+[WIN]*15+[LOSS]*15+[FLAT]*99+path)
        gross = tape(bars, [*range(30, 60), *range(159, len(bars))])
        gross[159][0].tp1_price, gross[159][0].tp2_price = 3610.6, 3619

        def regime(_, i, efficiency):
            return "range.high" if focus and i == 159 else "trend.low"

        with patch.object(study.selection, "features", return_value=(0.,)*5), \
                patch.object(study.adaptive, "market_state", regime):
            result = study.compare(bars, start, gross)
        json.dumps(result, allow_nan=False)
        self.assertFalse(any(t.closed for t, _ in gross.values()))
        return result

    def test_one_slot_rematch_training_and_costs(self):
        data = self.run_path([BACK]+[FLAT]*5+[WIN])
        a, b = (data["strategies"][k] for k in ("full", "early"))
        self.assertEqual([t["bar_idx"] for t in a["trades"]], [159])
        self.assertEqual([t["bar_idx"] for t in b["trades"]], [159, 165])
        self.assertEqual(b["portfolio_vetoes"], {"open_position": 1, "cooldown": 4})
        self.assertEqual(data["validation"]["full_focus"]["false_alarms"], 1)
        self.assertAlmostEqual(b["stress_usd"], -1.2+54.8)
        delta = data["comparisons"]["early-full"]
        self.assertEqual((delta["matched"], delta["added"], delta["removed"]), (1, 1, 0))
        self.assertAlmostEqual(delta["added_usd"], 54.8)
        self.assertAlmostEqual(delta["delta_usd"], b["stress_usd"]-a["stress_usd"])
        self.assertIsNone(delta["ci95"]["usd"])
        self.assertEqual(data["sample_check"], "insufficient")
        late = self.run_path([BACK]+[FLAT]*5+[WIN], start=165)
        self.assertEqual(late["strategies"]["full"]["n"], 0)
        self.assertEqual(late["strategies"]["early"]["n"], 1)

    def test_pending_exit_and_unresolved_counterfactual_are_not_savings(self):
        pending = self.run_path([BACK])
        self.assertEqual(pending["strategies"]["early"]["awaiting_open"], 1)
        self.assertIsNone(pending["strategies"]["early"]["stress_usd"])
        closed = self.run_path([BACK, FLAT])
        self.assertEqual(closed["strategies"]["early"]["n"], 1)
        diff = closed["comparisons"]["early-full"]
        self.assertEqual((diff["pending_indices"], diff["added"], diff["delta_usd"]), ([159], 0, None))
        self.assertEqual(closed["validation"]["full_focus"]["unscored_warnings"], 1)
        for other in (closed, self.run_path([WIN])):
            self.assertEqual(pending["opportunities"][0]["models"], other["opportunities"][0]["models"])
        off = self.run_path([BACK, LOSS], focus=False)["strategies"]
        self.assertEqual(off["full"], off["early"])
        self.assertEqual(off["all_early"]["warnings"], 1)

    def test_fixed_thresholds_cannot_pass_on_an_empty_or_concentrated_book(self):
        books = {k: dict(n=30, stress_usd=3., stress_r=.1, stress_drawdown_usd=10.) for k in ("full", "early")}
        diff = dict(alert_quarters=4, pending_indices=[], ci95=dict(usd=[.1, 12], r=[.02, 3]))
        self.assertEqual(study._assessment(books, diff), "criteria_met")
        self.assertEqual(study._assessment(books, dict(diff, alert_quarters=3)), "insufficient")
        diff["ci95"]["usd"][0] = 0.
        self.assertEqual(study._assessment(books, diff), "criteria_not_met")


class CutoffTests(unittest.TestCase):
    def test_same_prefix_required_and_changed_or_repeated_append_rejected(self):
        index = pd.date_range("2026-12-31 22:30", periods=4, freq="30min", tz="UTC")
        self.assertGreater(study.FORWARD, date(2026, 12, 30))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"history.csv"
            path.write_bytes(b"header\nold\na\nb\nc\n")
            old = dict(inputs=dict(phase="forward", rows=3, last=str(index[2]),
                                   prefix_sha256=study.prefix_sha(path, 3)))
            with patch.multiple(study, FROZEN_ROWS=1, FROZEN_SHA=study.prefix_sha(path, 1)):
                study.check_forward(path, index, old)
                for bad in (index[:1], index[:3], index[:1].append(index[1:]+pd.Timedelta(days=7)),
                            index-pd.Timedelta(days=2)):
                    with self.assertRaises(ValueError):
                        study.check_forward(path, bad, old)
                same_day = dict(inputs=dict(old["inputs"], rows=2, last=str(index[1]),
                                            prefix_sha256=study.prefix_sha(path, 2)))
                with self.assertRaises(ValueError):
                    study.check_forward(path, index[:3], same_day)
                path.write_bytes(b"header\nold\nchanged\nb\nc\n")
                with self.assertRaises(ValueError):
                    study.check_forward(path, index, old)
                path.write_bytes(b"header\nnew\na\nb\nc\n")
                with self.assertRaises(ValueError):
                    study.check_forward(path, index)


if __name__ == "__main__":
    unittest.main()
