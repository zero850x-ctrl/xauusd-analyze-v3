#!/usr/bin/env python3
"""
XAUUSD Pattern Backtest Module
==============================
Historical backtest for analyze_v3.py pattern detection + trade setup logic.

Methodology (mirrors analyze_v3.py):
  Entry:   Pattern breakout (triangle/flag/double top-bottom/wedge/channel)
  Stop:    Prior swing high/low + 1 ATR (capped at 3×ATR)
  TP1:     0.618 Fib ext or 1:1 RR (whichever closer) — exit 1/3
  TP2:     0.618 Fib ext or 1:1 RR (whichever further) — exit 1/3
  TP3:     Trailing stop (2×ATR profit trigger, 1.5×ATR trail) — exit 1/3
  Trend:   H1 + Daily alignment → position via _volume_risk_tier (0.02/0.01/0.005)

Usage:
  python3 backtest.py                    # default: 60-day backtest (M30)
  python3 backtest.py --days 90          # H1 (90d, since >60d)
  python3 backtest.py --days 730         # H1 (2 years)
  python3 backtest.py --days 1825        # Daily (5 years)
  python3 backtest.py --json             # JSON output
  python3 backtest.py --by-pattern       # per-pattern breakdown
  python3 backtest.py --entry-stats      # realized R, MFE/MAE by entry context
  python3 backtest.py --equity-curve     # equity curve CSV

Requires: analyze_v3.py in same directory (imports all detection functions).
"""

import os, sys, json, argparse, csv
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
import yfinance as yf
import ta

# ── Import everything from analyze_v3 ──────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from xauusd_accounting import (CONTRACT_MULTIPLIER, SLIPPAGE_TICKS, EntryControls, SetupPrices,
                               price_contract_ok, price_text, price_units)
from xauusd_diagnostics import (
    UNKNOWN, entry_breakdown, entry_session, excursion_fields, format_breakdown,
    update_excursions,
)
from analyze_v3 import (
    add_indicators,
    find_swings_ordered,
    detect_all_patterns,
    add_volume_to_patterns,
    analyze_daily_trend,
    analyze_h1_trend,
    generate_trade_setups,
    aligned_with_trends,
    counter_trend_severity,
    _volume_risk_tier,
    pattern_stop_swing,
    pattern_add_level,
    _compute_tp1,
    setup_priority,
    _pattern_confidence_order,
    find_relevant_swing,
    fibonacci_extension,
    volume_usable,
    detect_candlestick_patterns,
    _inject_kline_scores,
    _inject_push_metadata,
    _time_quality_for_hour,
    push_eligible,
    BROKER_UTC_OFFSET_HOURS,
    TRAIL_PROFIT_ATR,
    TRAIL_STOP_ATR,
    YF_TICKER,
    MOMENTUM_HOLD_EXIT,
    HYBRID_EXIT,
    exit_model_name,
)

OUTPUT_DIR = os.path.expanduser("~/.hermes/reports")

# ═══════════════════════════════════════════════════════════
# DATA LOADING — fetch historical M30 + Daily for backtest
# ═══════════════════════════════════════════════════════════

# yfinance free-tier limits per interval
#   30m  → max  60 days
#   1h   → max 730 days
#   1d   → max 20+ years
INTERVAL_LIMITS = {'30m': 60, '60m': 730, '1d': 9999}

def _pick_interval(days):
    """Auto-select best yfinance interval for requested day range."""
    if days <= 60:
        return '30m'
    elif days <= 730:
        return '60m'
    else:
        return '1d'


def fetch_backtest_data(days=60):
    """Fetch historical bars from yfinance (GC=F futures).

    Auto-selects interval based on requested days:
      ≤60d  → 30m (M30)
      ≤730d → 60m (H1)
      >730d → 1d  (Daily)

    Returns (df_bars, df_day) with indicators applied.
    df_bars is the primary timeframe for pattern detection + simulation.
    df_day is daily data for trend filter.
    """
    interval = _pick_interval(days)
    max_days = INTERVAL_LIMITS[interval]
    period = f"{min(days, max_days)}d"

    print(f"[*] Fetching {days}d of {interval} bars from yfinance (GC=F)...")
    df_bars = yf.download(YF_TICKER, period=period, interval=interval, progress=False)
    if df_bars is None or df_bars.empty:
        raise SystemExit(f"Error: Cannot fetch {interval} data from yfinance.")
    df_bars.columns = [c[0] if isinstance(c, tuple) else c for c in df_bars.columns]

    # Daily for trend filter — always fetch 2× the backtest period (min 6mo)
    daily_period = f"{max(int(days * 1.5), 180)}d"
    df_day = yf.download(YF_TICKER, period=daily_period, interval='1d', progress=False)
    if df_day is not None and not df_day.empty:
        df_day.columns = [c[0] if isinstance(c, tuple) else c for c in df_day.columns]

    # Add indicators
    df_bars = add_indicators(df_bars)
    if df_day is not None:
        df_day = add_indicators(df_day)

    print(f"   {interval} bars: {len(df_bars)} | Daily bars: {len(df_day) if df_day is not None else 0}")
    print(f"   Date range: {df_bars.index[0]} → {df_bars.index[-1]}")
    _warn_futures_premium(df_bars)
    return df_bars, df_day


def _live_spot_price():
    """Fresh XAU spot from gold-api.com (tracks spot within ~$2). None on failure."""
    try:
        import urllib.request
        req = urllib.request.Request(
            "https://api.gold-api.com/price/XAU",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode())
        px = float(payload.get("price"))
        return px if px > 0 else None
    except Exception as e:
        print(f"   ⚠️ gold-api live spot unavailable: {e}")
        return None


def _warn_futures_premium(df_bars):
    """Warn when the GC=F series is dislocated from real spot.

    2026-08-25: the 60/120/365/730-day backtests all ran on GC=F with no
    basis check — during contract rollover (premium $40-65) pattern levels,
    ATR and simulated fills are all shifted, so historical win rates are
    overstated for those windows. This banner makes that visible; it does
    not change any simulation logic.
    """
    try:
        last_close = float(df_bars['Close'].iloc[-1])
    except (KeyError, IndexError, TypeError, ValueError):
        return
    spot = _live_spot_price()
    if spot is None:
        print("   ⚠️ Basis check skipped (no live spot reference)")
        return
    premium = last_close - spot
    if abs(premium) > 40:
        print(f"\n   🚨 GC=F PREMIUM ALERT: futures ${last_close:.2f} vs spot ${spot:.2f} "
              f"= ${premium:+.2f} dislocation (rollover suspected).")
        print("      Pattern levels/ATR/fills on this series are shifted vs spot;")
        print("      historical results for this period are NOT directly comparable")
        print("      to spot-based live trading.\n")
    elif abs(premium) > 25:
        print(f"   ⚠️ GC=F premium: ${premium:+.2f} vs spot (elevated; normal $15-25)")


# ═══════════════════════════════════════════════════════════
# BAR-BY-BAR SIMULATION ENGINE
# ═══════════════════════════════════════════════════════════

# Warm-up: need at least 60 bars for MA50 + ATR14 + swing detection
WARMUP_BARS = 80
# Min bars between trades (cooldown to avoid re-entering same pattern)
TRADE_COOLDOWN = 6  # 3 hours on M30, ~6 hours on H1, 6 days on Daily
# Max bars to hold a trade before timeout exit
MAX_BARS_HELD = 100  # ≈2 days on M30, ~4 days on H1, ~100 days on Daily
# Position sizes (micro lots)
POS_FULL = 0.03
POS_HALF = 0.01
# XAUUSD: 0.01 lot = 1 oz. Use the same contract size as the signal report.
# P2 FIX: slippage & commission model for realistic backtest results
COMMISSION_PER_TRADE = 0.0  # $0 commission (broker uses spread only)
# 2026-09-08 walk-forward review: limit-style entries (boundary/pullback/fib/
# fib0786) must trade at their level before being counted. An order that never
# fills (price never returns to the level) expires after this many bars.
LIMIT_ORDER_MAX_BARS = 48  # 48 H1 bars = 2 days; 48 M30 bars = 1 day
# 2026-09-12 review (GPT-5.6 finding, verified): the daily-trend filter used
# `df_day.index.date <= bar_date`, i.e. the CURRENT day's full candle — at
# 01:00 the trend already knows that day's close (look-ahead into the
# ALIGNED gate / priority). BT_DAILY_COMPLETED_ONLY=1 restricts the daily
# window to completed days (`< bar_date`). Default stays 0 so existing
# baselines are not silently re-based; flip the default once the walk-forward
# numbers have been re-run under it.
DAILY_TREND_COMPLETED_ONLY = os.environ.get('BT_DAILY_COMPLETED_ONLY', '0') == '1'
# 2026-10-03 muse review HIGH3: exit-model parity with paper_trade.py.
# Paper defaults MOMENTUM_HOLD_EXIT=1 (TP1 arms a BE/trail tail, fixed TP2
# retired). Backtest previously always fired fixed TP2, so the same signal
# produced a different R on each engine. Same env name, same default (=1):
# =0 restores the legacy fixed-TP2 model on BOTH engines.
# 2026-11-10: MOMENTUM_HOLD_EXIT / HYBRID_EXIT are imported from analyze_v3
# (EXIT_MODEL=momentum-hold|fixed-tp2|hybrid, parsed once there with the same
# rules as paper_trade) instead of a second env read here.
# Live allows up to 3 same-direction concurrent positions (paper_trade
# SAME_DIR_MAX_CONCURRENT=3); the backtest baseline is single-position.
# 2026-10-03 HIGH4: default 1 = baseline-stable; =3 for live-like exposure.
BT_MAX_CONCURRENT = int(os.environ.get('BT_MAX_CONCURRENT', '1') or 1)
if BT_MAX_CONCURRENT < 1:
    BT_MAX_CONCURRENT = 1

# Research controls only. None of these flags are read by cron or paper.
BT_PAPER_INPUTS = os.environ.get("BT_PAPER_INPUTS") == "1"
BT_REQUIRE_TREND = os.environ.get("BT_REQUIRE_TREND") == "1"
BT_DELAY_TRAIL = os.environ.get("BT_DELAY_TRAIL") == "1"


def _at_concurrency_cap(open_trades):
    """2026-10-04 GPT-6 review: the HIGH4 gate as a testable predicate.

    The =3 path never fires in the default suite (default 1 ≡ legacy
    `if open_trades`), so the cap logic itself gets a direct unit test
    instead of relying on a full walk-forward to reach it.
    """
    return len(open_trades) >= BT_MAX_CONCURRENT
# 2026-09-12 study B: the LIVE pipeline never sees a completed current-day
# candle. fetch_data() pulls the daily frame from the chart at an intraday
# moment, so its last row is a PARTIAL candle aggregated from the bars so far.
# Neither legacy (`<= bar_date`: full candle) nor completed-only (`< bar_date`:
# day dropped entirely) models that, so both describe a pipeline that does not
# exist. BT_DAILY_PARTIAL_CANDLE=1 builds the partial row from df_bars up to
# (and including) the current bar, evaluated PER BAR because live's candle grows
# through the day. Default 0 — existing baselines are not silently re-based.
DAILY_TREND_PARTIAL_CANDLE = os.environ.get('BT_DAILY_PARTIAL_CANDLE', '0') == '1'

# Daily-window mode for run_backtest (trend filter + kline enrichment).
#   legacy    — includes the current day's FULL candle (`<= bar_date`; look-ahead)
#   completed — completed days only (`< bar_date`)
#   partial   — completed days + current day as a PARTIAL row from intraday bars
#               up to the current bar (live-equivalent; per-bar cache)
# Prefer BT_DAILY_MODE=legacy|completed|partial. Legacy env BT_DAILY_COMPLETED_ONLY
# and BT_DAILY_PARTIAL_CANDLE are still honoured when BT_DAILY_MODE is unset;
# if both legacy env flags are 1, partial wins (same as before).
_VALID_DAILY_MODES = frozenset(('legacy', 'completed', 'partial'))


def daily_mode():
    """Effective daily-window mode for this process."""
    explicit = os.environ.get('BT_DAILY_MODE', '').strip().lower()
    if explicit:
        if explicit not in _VALID_DAILY_MODES:
            raise ValueError(
                f"BT_DAILY_MODE must be one of {sorted(_VALID_DAILY_MODES)}, got {explicit!r}")
        return explicit
    partial = os.environ.get('BT_DAILY_PARTIAL_CANDLE', '0') == '1'
    completed = os.environ.get('BT_DAILY_COMPLETED_ONLY', '0') == '1'
    if partial:
        return 'partial'
    if completed:
        return 'completed'
    return 'legacy'


# Backward compat for harnesses that read these booleans in _meta JSON.
def _daily_mode_flags():
    m = daily_mode()
    return m == 'completed', m == 'partial'


# 2026-10-03 muse review HIGH2: gap-aware stop fill (parity with
# paper_trade._exit_fill). A bar that OPENS beyond the stop never traded the
# stop price — filling there is optimistic. bar_open=None keeps the legacy
# fill so non-gap baselines are untouched.
def _stop_fill(effective_stop, bar_open, is_buy, bar_low=None, bar_high=None):
    """Stop fill that never prints a price the bar did not trade."""
    import math
    legacy = effective_stop - SLIPPAGE_TICKS if is_buy else effective_stop + SLIPPAGE_TICKS
    try:
        op = float(bar_open)
    except (TypeError, ValueError):
        return legacy
    if not math.isfinite(op):
        return legacy
    px = min(effective_stop, op) if is_buy else max(effective_stop, op)
    lo, hi = bar_low, bar_high
    try:
        lo, hi = float(lo), float(hi)
    except (TypeError, ValueError):
        lo = hi = None
    if lo is not None and hi is not None and lo <= hi:
        px = min(max(px, lo), hi)
    return px - SLIPPAGE_TICKS if is_buy else px + SLIPPAGE_TICKS


class Trade:
    """Represents a single trade with 3 TP levels."""
    def __init__(self, bar_idx, entry_date, side, pattern_type, entry_price,
                 stop_price, tp1_price, tp2_price, atr, position_size,
                 daily_aligned, confidence, tp1_method, entry_mode='breakout',
                 limit_order=False):
        self.bar_idx = bar_idx
        self.entry_date = entry_date
        self.signal_date = entry_date
        self.side = side  # 'BUY' or 'SELL'
        self.pattern_type = pattern_type
        self.entry_price = entry_price
        self.stop_price = stop_price
        self.tp1_price = tp1_price
        self.tp2_price = tp2_price
        self.atr = atr
        self.position_size = position_size
        self.daily_aligned = daily_aligned
        self.confidence = confidence
        self.tp1_method = tp1_method
        self.entry_mode = entry_mode
        self.limit_order = limit_order
        self.quoted_entry = None  # before adverse fill; never charge entry slippage twice
        self.d1_trend = self.h1_trend = None
        self.entry_controls = None
        self.planned_loss_usd = None
        self.market_regime = UNKNOWN
        self.efficiency_20 = None
        self.breakout_distance_atr = None

        # State: 3 portions of 1/3 each
        self.tp1_hit = False
        self.tp2_hit = False
        self.trail_active = False
        self.trail_profit_reached = False
        self.trail_stop = None
        self.exit_price = None
        self.exit_date = None
        self.exit_reason = None
        self.closed = False
        self.bars_held = 0

        # PnL tracking (filled as portions exit)
        self.pnl_tp1 = 0.0
        self.pnl_tp2 = 0.0
        self.pnl_tp3 = 0.0
        self.max_favorable = 0.0  # for MFE tracking
        self.max_adverse = 0.0    # for MAE tracking

    def prepare_entry(self, controls):
        """Apply a veto/size to the chosen candidate only, before placement."""
        if self.entry_controls is not None:
            controls = controls.restrict_with(self.entry_controls)
        plan = controls.plan(self.side, self.quoted_entry, self.stop_price, self.position_size,
                             mode=self.entry_mode, d1=self.d1_trend, h1=self.h1_trend,
                             distance=self.breakout_distance_atr)
        if not plan.blocked:
            self.position_size = plan.lots
            self.planned_loss_usd = plan.planned_loss_usd
            self.entry_controls = controls.metadata()
        return plan.blocked

    @property
    def total_pnl(self):
        # P2 FIX: subtract commission from total PnL
        return self.pnl_tp1 + self.pnl_tp2 + self.pnl_tp3 - COMMISSION_PER_TRADE

    @property
    def rr_achieved(self):
        # P2 FIX: use blended R:R based on total PnL vs total risk (full position)
        risk = abs(self.entry_price - self.stop_price)
        if risk <= 0:
            return 0.0
        # Total risk = full position * risk_distance * multiplier
        total_risk = risk * self.position_size * CONTRACT_MULTIPLIER
        if total_risk <= 0:
            return 0.0
        # Blended R:R = actual total PnL / total risk
        return self.total_pnl / total_risk if self.closed else 0.0

    def entry_metrics(self):
        distances = (self.max_favorable, self.max_adverse) if self.bars_held else None
        return {
            'entry_session': entry_session(self.entry_date),
            'entry_mode': self.entry_mode,
            'market_regime': self.market_regime,
            'efficiency_20': self.efficiency_20,
            'breakout_distance_atr': self.breakout_distance_atr,
            **excursion_fields(distances, abs(self.entry_price - self.stop_price)),
        }

    def to_dict(self):
        return {
            'signal_date': str(self.signal_date),
            'entry_date': str(self.entry_date),
            'exit_date': str(self.exit_date) if self.exit_date else '',
            'side': self.side,
            'pattern': self.pattern_type,
            'confidence': self.confidence,
            'entry': self.entry_price,
            'stop': self.stop_price,
            'tp1': self.tp1_price,
            'tp2': self.tp2_price,
            'exit': round(self.exit_price, 2) if self.exit_price else None,
            'exit_reason': self.exit_reason,
            'bars_held': self.bars_held,
            'pnl': round(self.total_pnl, 2),
            'rr': round(self.rr_achieved, 2),
            'position': self.position_size,
            'quoted_entry': self.quoted_entry,
            'planned_loss_usd': self.planned_loss_usd,
            'd1_trend': self.d1_trend,
            'h1_trend': self.h1_trend,
            'aligned': self.daily_aligned,
            'tp1_method': self.tp1_method,
            **self.entry_metrics(),
        }


def simulate_trade_on_bar(trade, bar_high, bar_low, bar_close, atr_val, bar_open=None, exit_date=None,
                          *, tp1_breakeven=True, keep_tp2=None, delay_trail=None):
    """Process one bar for an open trade. Returns True if trade fully closed.

    P2 FIX (implemented 2026-08-07): bar_open drives intrabar path inference.
    When both the stop and a TP level fall within one candle, the level closer
    to bar_open is assumed hit first; ties resolve to the stop (conservative).
    bar_open=None keeps the legacy TP-first fallback for backward compatibility.
    Keyword-only study overrides let independent replays vary one exit at a
    time without changing process globals or introducing a new live model.
    """

    if trade.closed:
        return True

    if keep_tp2 is None:
        keep_tp2 = not MOMENTUM_HOLD_EXIT or HYBRID_EXIT
    if delay_trail is None:
        delay_trail = BT_DELAY_TRAIL
    trade.bars_held += 1

    if BT_PAPER_INPUTS:
        atr_val = trade.atr  # paper pins ATR at setup time
    is_buy = trade.side == 'BUY'
    entry = trade.entry_price
    stop = trade.stop_price
    tp1 = trade.tp1_price
    tp2 = trade.tp2_price

    # ── Intrabar level hits ──
    # 2026-08-07 FIX: bar_open now actually drives path inference. Previously
    # TP levels were always processed before the stop, biasing results
    # optimistic when both fell inside one candle.
    # 2026-08-08 FIX: use effective stop (trail-aware) for intrabar ordering.
    tp1_in = (not trade.tp1_hit and tp1 > 0 and
              ((is_buy and bar_high >= tp1) or (not is_buy and bar_low <= tp1)))
    tp2_in = (not trade.tp2_hit and tp2 > 0 and
              ((is_buy and bar_high >= tp2) or (not is_buy and bar_low <= tp2)))

    # Compute effective stop before intrabar ordering so trail is respected.
    effective_stop = stop
    if trade.trail_active and trade.trail_stop is not None:
        effective_stop = trade.trail_stop
    # 2026-10-03 HIGH1: freeze the PRE-BAR stop for the post-TP checks below.
    # TP1 may arm the BE tail mid-bar (momentum-hold); firing it same-bar
    # would assume the wick came after TP1, which OHLC cannot tell. A tail
    # armed this bar takes effect next bar — same rule as the trail update.
    pre_bar_stop = effective_stop
    # 2026-10-03 ext-review (GLM+deepseek): freeze the PRE-BAR trail state
    # for exit-reason labelling. TP1 may arm the BE tail mid-bar; a same-bar
    # post-TP stop exit fills at the pre-bar stop, so labelling it
    # 'Trailing stop' would lie — the tail only acts next bar.
    pre_bar_trail = trade.trail_active
    stop_in = (bar_low <= effective_stop) if is_buy else (bar_high >= effective_stop)

    stop_first = False
    if bar_open is not None and stop_in:
        tp_dists = [abs(lvl - bar_open) for lvl, hit in ((tp1, trade.tp1_hit), (tp2, trade.tp2_hit))
                    if not hit and lvl > 0 and
                    ((is_buy and bar_high >= lvl) or (not is_buy and bar_low <= lvl))]
        # Stop fires unless an unhit TP is strictly closer to the bar open;
        # ties resolve to the stop (conservative).
        if not tp_dists or abs(effective_stop - bar_open) <= min(tp_dists):
            stop_first = True

    trade.max_favorable, trade.max_adverse = update_excursions(
        (trade.max_favorable, trade.max_adverse), entry, not is_buy, bar_high, bar_low,
        bar_open=bar_open, stop_hit=effective_stop if stop_in else None,
        tp_first=tp1 if tp1_in and not stop_first else None)

    if stop_in and stop_first:
        # Stop hit before any TP this bar: exit ALL open portions at stop price
        # (gap-aware: a bar that opened beyond the stop fills at the open).
        exit_price = _stop_fill(effective_stop, bar_open, is_buy, bar_low, bar_high)
        portion = trade.position_size / 3
        remaining = trade.position_size / 3
        if is_buy:
            if not trade.tp1_hit:
                trade.pnl_tp1 = (exit_price - entry) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (exit_price - entry) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (exit_price - entry) * remaining * CONTRACT_MULTIPLIER
        else:
            if not trade.tp1_hit:
                trade.pnl_tp1 = (entry - exit_price) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (entry - exit_price) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (entry - exit_price) * remaining * CONTRACT_MULTIPLIER
        trade.exit_price = exit_price
        trade.exit_date = exit_date
        trade.exit_reason = 'Trailing stop' if trade.trail_active else 'Stop loss'
        trade.closed = True
        return True

    # ── TP1: exit 1/3 ──
    if tp1_in:
        trade.tp1_hit = True
        if is_buy:
            # P2 FIX: slippage on TP exit (sell at bid → lower fill for BUY close)
            fill = tp1 - SLIPPAGE_TICKS
            trade.pnl_tp1 = (fill - entry) * trade.position_size / 3 * CONTRACT_MULTIPLIER
        else:
            # P2 FIX: slippage on TP exit (buy at ask → higher fill for SELL close)
            fill = tp1 + SLIPPAGE_TICKS
            trade.pnl_tp1 = (entry - fill) * trade.position_size / 3 * CONTRACT_MULTIPLIER
        # 2026-10-03 HIGH3: momentum-hold parity with paper_trade.py — TP1
        # arms the BE tail immediately (stop level offset so the fill lands on
        # entry exactly). The existing trail block below then tightens it.
        if MOMENTUM_HOLD_EXIT and not trade.trail_active:
            trade.trail_active = True
            # Removing the BE floor still arms the same immediate ATR trail.
            # Never loosen the initial stop, even on a TP1 wick and reversal.
            trade.trail_stop = stop
            if tp1_breakeven:
                trade.trail_stop = entry + SLIPPAGE_TICKS if is_buy else entry - SLIPPAGE_TICKS

    # ── TP2: exit 1/3 ──
    # If the stop is also inside this candle, do not claim TP2 after a
    # possible TP1 -> reversal -> stop path.
    # 2026-10-03 HIGH3: under momentum-hold the fixed TP2 is retired once TP1
    # arms the BE/trail tail (paper parity); the tail exits via trail/timeout.
    # Hybrid keeps TP2 live on top of the same BE/trail tail.
    if tp2_in and not stop_in and (keep_tp2 or not trade.tp1_hit):
        trade.tp2_hit = True
        if is_buy:
            fill = tp2 - SLIPPAGE_TICKS
            trade.pnl_tp2 = (fill - entry) * trade.position_size / 3 * CONTRACT_MULTIPLIER
        else:
            fill = tp2 + SLIPPAGE_TICKS
            trade.pnl_tp2 = (entry - fill) * trade.position_size / 3 * CONTRACT_MULTIPLIER

    # ── Trailing stop for TP3 (last 1/3) ──
    # Activate after 2×ATR profit, trail at 1.5×ATR
    # 2026-08-08 FIX: trail update moved to end of bar (after all exit checks)
    # to avoid look-ahead bias. The new trail takes effect from the NEXT bar.
    remaining = trade.position_size / 3  # last 1/3

    if is_buy:
        # Check stop hit using the PRE-BAR stop (original or trail from a
        # previous bar — never a tail armed by this bar's TP1; see HIGH1 note
        # above). Gap-aware fill (HIGH2).
        effective_stop = pre_bar_stop
        if bar_low <= effective_stop:
            # P2 FIX: slippage on stop exit (sell at bid → even lower for BUY stop)
            # 2026-10-03 HIGH2: gap-aware (fills at the open when gapped over).
            exit_price = _stop_fill(effective_stop, bar_open, True, bar_low, bar_high)
            # P0 FIX: stop loss closes ALL remaining portions, not just tp3
            # If tp1/tp2 haven't hit yet, they also exit at stop price (loss)
            portion = trade.position_size / 3
            if not trade.tp1_hit:
                trade.pnl_tp1 = (exit_price - entry) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (exit_price - entry) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (exit_price - entry) * remaining * CONTRACT_MULTIPLIER
            trade.exit_price = exit_price
            trade.exit_date = exit_date
            # Label from PRE-BAR trail state: TP1 may have armed the BE tail
            # this bar, but the fill is at the pre-bar stop (see freeze above).
            trade.exit_reason = 'Trailing stop' if pre_bar_trail else 'Stop loss'
            trade.closed = True
            return True

    else:  # SELL
        # Same PRE-BAR-stop rule as the BUY branch (HIGH1 note above).
        effective_stop = pre_bar_stop
        if bar_high >= effective_stop:
            # P2 FIX: slippage on stop exit (buy at ask → even higher for SELL stop)
            # 2026-10-03 HIGH2: gap-aware (fills at the open when gapped over).
            exit_price = _stop_fill(effective_stop, bar_open, False, bar_low, bar_high)
            # P0 FIX: stop loss closes ALL remaining portions, not just tp3
            portion = trade.position_size / 3
            if not trade.tp1_hit:
                trade.pnl_tp1 = (entry - exit_price) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (entry - exit_price) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (entry - exit_price) * remaining * CONTRACT_MULTIPLIER
            trade.exit_price = exit_price
            trade.exit_date = exit_date
            # Same PRE-BAR-trail rule as the BUY branch (see freeze above).
            trade.exit_reason = 'Trailing stop' if pre_bar_trail else 'Stop loss'
            trade.closed = True
            return True

    # ── Timeout: close after MAX_BARS_HELD bars ──
    if trade.bars_held >= MAX_BARS_HELD:
        # P0 FIX: timeout closes ALL remaining portions at market close
        portion = trade.position_size / 3
        if is_buy:
            if not trade.tp1_hit:
                trade.pnl_tp1 = (bar_close - entry) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (bar_close - entry) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (bar_close - entry) * remaining * CONTRACT_MULTIPLIER
        else:
            if not trade.tp1_hit:
                trade.pnl_tp1 = (entry - bar_close) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (entry - bar_close) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (entry - bar_close) * remaining * CONTRACT_MULTIPLIER
        fill = (bar_close - SLIPPAGE_TICKS) if is_buy else (bar_close + SLIPPAGE_TICKS)
        if is_buy:
            if not trade.tp1_hit:
                trade.pnl_tp1 = (fill - entry) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (fill - entry) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (fill - entry) * remaining * CONTRACT_MULTIPLIER
        else:
            if not trade.tp1_hit:
                trade.pnl_tp1 = (entry - fill) * portion * CONTRACT_MULTIPLIER
            if not trade.tp2_hit:
                trade.pnl_tp2 = (entry - fill) * portion * CONTRACT_MULTIPLIER
            trade.pnl_tp3 = (entry - fill) * remaining * CONTRACT_MULTIPLIER
        trade.exit_price = fill
        trade.exit_date = exit_date
        trade.exit_reason = f'Timeout ({MAX_BARS_HELD} bars)'
        trade.closed = True
        return True

    # ── Update trailing stop AFTER all exit checks (takes effect next bar) ──
    profit = bar_close - entry if is_buy else entry - bar_close
    if profit >= atr_val * TRAIL_PROFIT_ATR:
        trade.trail_active = True
        trade.trail_profit_reached = True
    # The delayed variant keeps TP1's BE protection. Only tightening beyond
    # BE waits for a close at the profit threshold; once armed it stays armed.
    delay = delay_trail and MOMENTUM_HOLD_EXIT and not trade.trail_profit_reached
    if trade.trail_active and not delay:
        if is_buy:
            new_trail = bar_close - atr_val * TRAIL_STOP_ATR
            if trade.trail_stop is None or new_trail > trade.trail_stop:
                trade.trail_stop = new_trail
        else:
            new_trail = bar_close + atr_val * TRAIL_STOP_ATR
            if trade.trail_stop is None or new_trail < trade.trail_stop:
                trade.trail_stop = new_trail

    return False


def _mark_open_trades_at_data_end(open_trades, last_close, exit_date):
    """Mark every still-open trade at the last close (`'End of data'`).

    This is an ACCOUNTING mark, not an exit-engine pass: it does not evaluate
    stops / TPs / the BE tail / timeout, does not increment `bars_held`, and
    does not touch MFE/MAE. Pending limit orders are not positions and are
    never passed in here.

    2026-10-11 (issue #56 Phase 1): this used to call
    `simulate_trade_on_bar` first, fed a phantom doji (high = low = close =
    the last close) on top of the last REAL bar the main loop had already
    processed. Consequences: `bars_held` counted the last bar twice
    (a trade could be labelled 'Timeout (N bars)' one bar early); and under
    momentum-hold a TP1 hit on the last real bar arms a BE tail that only acts
    NEXT bar, but the phantom bar supplied that "next bar" and booked a breakeven
    / trailing exit the market never traded at. The BE-tail case is a real
    terminal PnL change (breakeven scratch → mark at the close), which is the
    point of the fix.

    NOT every open trade has seen the last bar's range: market entries and limit
    fills on the last bar join `open_trades` after the per-bar update, and a bar
    whose ATR is NaN / <= 0 `continue`s before trade management. Those trades
    are marked at the close with `bars_held == 0` / no stop check, which is
    deliberate — evaluating a pre-entry wick would be wrong.

    Portions already realised (`tp1_hit` / `tp2_hit`) keep their PnL. Returns the
    trades it marked or that were already closed (callers append them to the
    closed list).
    """
    out = []
    for trade in open_trades:
        if not trade.closed:
            portion = trade.position_size / 3
            if trade.side == 'BUY':
                fill = last_close - SLIPPAGE_TICKS
                if not trade.tp1_hit:
                    trade.pnl_tp1 = (fill - trade.entry_price) * portion * CONTRACT_MULTIPLIER
                if not trade.tp2_hit:
                    trade.pnl_tp2 = (fill - trade.entry_price) * portion * CONTRACT_MULTIPLIER
                trade.pnl_tp3 = (fill - trade.entry_price) * portion * CONTRACT_MULTIPLIER
            else:
                fill = last_close + SLIPPAGE_TICKS
                if not trade.tp1_hit:
                    trade.pnl_tp1 = (trade.entry_price - fill) * portion * CONTRACT_MULTIPLIER
                if not trade.tp2_hit:
                    trade.pnl_tp2 = (trade.entry_price - fill) * portion * CONTRACT_MULTIPLIER
                trade.pnl_tp3 = (trade.entry_price - fill) * portion * CONTRACT_MULTIPLIER
            trade.exit_price = fill
            trade.exit_date = exit_date
            trade.exit_reason = 'End of data'
            trade.closed = True
        out.append(trade)
    return out


# ═══════════════════════════════════════════════════════════
# SIGNAL EXTRACTION — convert setups dict → trade params
# ═══════════════════════════════════════════════════════════

def _parse_dollar(val):
    """Parse '$2345.67' or 2345.67 → float."""
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        # Extract first number from string like "$2345 (0.618 Fib ext, 止賺 1/3)"
        import re
        m = re.search(r'[\$]?([\d,.]+)', val)
        if m:
            return float(m.group(1).replace(',', ''))
    return None


def setups_to_trades(setups, current_price, atr, bar_idx, bar_date, daily_trend, h1_trend):
    """Convert generate_trade_setups() output into Trade objects.

    Only takes setups that are 'already broken' (market orders) —
    limit orders that haven't triggered are skipped (can't simulate reliably
    in bar-by-bar without intrabar entry timing).
    """
    trades = []
    for s in setups:
        direction = s['direction']
        is_buy = 'BUY' in direction
        side = 'BUY' if is_buy else 'SELL'
        entry_mode = s.get('entry_mode', 'breakout')

        # ── 2026-09-24 FIX: 用 `push_eligible()`（推送閘），唔係 paper seed 嘅紀律閘 ──
        # 原本只讀 cron_push_eligible → 漏咗 push_suppressed ⇒ 回測會 trade 四個
        # 限價模式（boundary/pullback/fib/fib0786），而現行策略唔推（2026-09-08
        # walk-forward 裁決：真 fill 後 0-15% 勝率，近乎零成交）。實測同一 6 個月：
        # 97 單／勝率 45.4%／PF 1.14（舊）vs 82 單／53.7%／PF 1.20（修好後）。
        # ⚠️ 呢個改動順手收緊咗**型別**：舊寫法 `s.get(..., False)` 對 truthy
        # 非-bool（1／"True"）會放行，新寫法 `is True` 同 live 一致。實測 79 日
        # 真報告零個非-bool 值 ⇒ 對歷史數字零影響，但值得知（若有舊資料源出過
        # truthy 值，單數會再變）。
        # 呢個 gate 會被所有經 run_backtest 嘅 harness 繼承（yearly_breakdown、
        # analyze_entry_split、walkforward_*、reconcile_boundary、verify_*）。
        if not push_eligible(s):
            continue
        if not price_contract_ok(s):
            continue
        if BT_REQUIRE_TREND:
            trends = [(tf or {}).get('trend', 'NEUTRAL') for tf in (daily_trend, h1_trend)]
            want = 'BULLISH' if is_buy else 'BEARISH'
            if want not in trends or any(t not in (want, 'NEUTRAL') for t in trends):
                continue

        entry_str = s.get('entry_trigger', '')
        already_broken = '已' in entry_str
        # 2026-09-08 walk-forward review (claude-fable-5-1): limit-style
        # entries (boundary/pullback/fib/fib0786) were treated as instantly
        # filled at their level even when price never traded there — that
        # inflated win rate/PF (boundary showed 92%/PF 143). Now they become
        # pending limit orders; run_backtest fills them only when a later bar's
        # range actually touches the entry level (see _LIMIT_FILL check).
        is_limit_mode = entry_mode in ('boundary', 'pullback', 'fib', 'fib0786')
        if not already_broken:
            if s.get('seedable') or s.get('triggered'):
                already_broken = True
            elif is_limit_mode:
                already_broken = True  # pending order — needs bar-touch to fill
            else:
                continue

        try:
            prices = SetupPrices.from_setup(s)
        except ValueError:
            prices = None
        if prices is not None:
            entry_price, stop_price, tp1_price, tp2_price = (
                prices.entry, prices.stop, prices.tp1, prices.tp2)
        else:
            if s.get('entry_price') is not None:
                entry_price = float(s['entry_price'])
            elif already_broken and entry_mode == 'breakout':
                entry_price = current_price
            else:
                entry_price = _parse_dollar(entry_str) or current_price
            stop_price = _parse_dollar(s.get('stop_loss', ''))
            tp1_price = _parse_dollar(s.get('tp1', ''))
            tp2_price = _parse_dollar(s.get('tp2', ''))
            if stop_price is None or tp1_price is None or tp2_price is None:
                continue

        # Extract TP method from tp1 string
        tp1_method = 'unknown'
        tp1_str = s.get('tp1', '')
        if '通道' in tp1_str:
            tp1_method = 'channel'
        elif '1:1 RR' in tp1_str:
            tp1_method = '1:1 RR'
        elif 'Fib' in tp1_str:
            tp1_method = '0.618 Fib'

        # Position size — mirror analyze_v3 _volume_risk_tier when metadata absent
        if 'recommended_volume' in s:
            position_size = s['recommended_volume']
        else:
            trend_side = 'BULLISH' if is_buy else 'BEARISH'
            severity = counter_trend_severity(trend_side, daily_trend, h1_trend)
            position_size = _volume_risk_tier(severity)[0]
        aligned = s.get('counter_trend_severity', '') == 'ALIGNED'
        if not aligned and 'counter_trend_severity' not in s:
            aligned_str = s.get('daily_alignment', '')
            aligned = '✅' in aligned_str and '⚠️' not in aligned_str
            note = s.get('note', '')
            if '半倉' in note or '逆勢' in note:
                aligned = False

        # Confidence
        confidence = s.get('confidence', 'MEDIUM')

        # P2 FIX: apply slippage to entry price (worse fill for both BUY/SELL)
        quoted_entry = entry_price
        if is_buy:
            entry_price = (price_units(entry_price) + price_units(SLIPPAGE_TICKS)) / 1000
        else:
            entry_price = (price_units(entry_price) - price_units(SLIPPAGE_TICKS)) / 1000

        # Validate: for BUY, stop < entry < tp; for SELL, tp < entry < stop
        if is_buy:
            if stop_price >= entry_price or tp1_price <= entry_price:
                continue
        else:
            if stop_price <= entry_price or tp1_price >= entry_price:
                continue

        trade = Trade(
            bar_idx=bar_idx,
            entry_date=bar_date,
            side=side,
            pattern_type=s.get('pattern', 'Unknown'),
            entry_price=entry_price,
            stop_price=stop_price,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            atr=atr,
            position_size=position_size,
            daily_aligned=aligned,
            confidence=confidence,
            tp1_method=tp1_method,
            entry_mode=s.get('entry_mode', 'breakout'),
            limit_order=is_limit_mode,
        )
        trade.quoted_entry = quoted_entry
        trade.d1_trend = (daily_trend or {}).get('trend', 'NEUTRAL')
        trade.h1_trend = (h1_trend or {}).get('trend', 'NEUTRAL')
        trade.entry_controls = s.get('entry_controls')
        trade.planned_loss_usd = s.get('planned_loss_usd')
        trade.market_regime = s.get('market_regime') or UNKNOWN
        trade.efficiency_20 = s.get('efficiency_20')
        trade.breakout_distance_atr = s.get('breakout_distance_atr')
        trades.append(trade)

    return trades


# ═══════════════════════════════════════════════════════════
# MAIN BACKTEST LOOP
# ═══════════════════════════════════════════════════════════

def process_pending_orders(pending_orders, bar_idx, bar_high, bar_low,
                           open_trades, closed_trades, verbose=False,
                           last_trade_bar=None, bar_open=None, bar_date=None):
    """Fill/expire pending limit orders against the current bar's range.

    2026-09-08 Cursor review fix (a): when a limit order fills, the SAME bar's
    range is immediately checked against the stop. The classic boundary death
    is "touch the level then break straight through it" — before this fix that
    case was counted as a safe entry and the stop only registered on a later
    bar, inflating boundary results. Now a fill whose stop also trades on the
    fill bar is closed instantly at the stop (conservative).

    NOTE: intentionally asymmetric — only the STOP is checked on the fill bar,
    NOT the TP levels. Rationale (2026-09-08, do not "fix" casually): the
    dominant limit-mode death is touch-then-break, so the conservative side is
    to assume the stop gets hit first intrabar when both trade. Checking TP on
    the same bar would assume price ran straight to profit, which for a level
    that just got crossed is the optimistic case. Backtest stays conservative.

    Returns (updated_pending, last_trade_bar)."""
    still_pending = []
    for pend_trade, placed_bar in pending_orders:
        trigger = (pend_trade.quoted_entry if pend_trade.quoted_entry is not None
                   else pend_trade.entry_price)
        if pend_trade.side == 'BUY':
            touched = bar_low <= trigger
            stop_touched = bar_low <= pend_trade.stop_price
        else:
            touched = bar_high >= trigger
            stop_touched = bar_high >= pend_trade.stop_price

        if not touched:
            if bar_idx - placed_bar >= LIMIT_ORDER_MAX_BARS:
                if verbose:
                    print(f"  [EXP]   {pend_trade.side} {pend_trade.pattern_type} "
                          f"limit entry={price_text(trigger)} unfilled after "
                          f"{LIMIT_ORDER_MAX_BARS} bars")
            else:
                still_pending.append((pend_trade, placed_bar))
            continue

        # 2026-10-19 fix: 併行上限亦要管到限價成交。
        # 掃描路徑有 `_at_concurrency_cap` 檢查（見 run_backtest 嘅「2. Scan for
        # new setups」），但呢條成交路徑冇 —— 持倉已到上限時，一個剛好觸價嘅掛單
        # 照樣成交並 append 落 open_trades，令併行數超過 cap。規則統一為
        # 「到上限就唔開新倉」：掛單繼續等（受同一 LIMIT_ORDER_MAX_BARS 到期約束）。
        if _at_concurrency_cap(open_trades):
            if bar_idx - placed_bar >= LIMIT_ORDER_MAX_BARS:
                if verbose:
                    print(f"  [EXP]   {pend_trade.side} {pend_trade.pattern_type} "
                          f"limit entry={price_text(trigger)} unfilled at "
                          f"concurrency cap after {LIMIT_ORDER_MAX_BARS} bars")
            else:
                still_pending.append((pend_trade, placed_bar))
                if verbose:
                    print(f"  [HOLD]  {pend_trade.side} {pend_trade.pattern_type} "
                          f"touched but at cap={BT_MAX_CONCURRENT} — stays pending")
            continue

        # Filled on this bar. Same-bar stop check: if the stop also traded
        # within this bar's range, stop out immediately (touch-then-break).
        # Session and forward returns start at fill, not placement. Keep the
        # original signal_date and regime for analysis of the entry decision.
        pend_trade.bar_idx = bar_idx
        if bar_date is not None:
            pend_trade.entry_date = bar_date
        if stop_touched:
            # P0-style full close: ALL remaining portions exit at the stop.
            # Gap-aware, same as simulate_trade_on_bar / paper _exit_fill.
            # bar_open=None keeps the old stop±slippage fill.
            is_buy = pend_trade.side == 'BUY'
            pend_trade.max_favorable, pend_trade.max_adverse = update_excursions(
                (0., 0.), pend_trade.entry_price, not is_buy, bar_high, bar_low,
                bar_open=bar_open, stop_hit=pend_trade.stop_price, fill_bar=True)
            pend_trade.exit_price = _stop_fill(
                pend_trade.stop_price, bar_open, is_buy, bar_low, bar_high)
            if is_buy:
                dx = pend_trade.exit_price - pend_trade.entry_price
            else:
                dx = pend_trade.entry_price - pend_trade.exit_price
            if not pend_trade.tp1_hit:
                pend_trade.pnl_tp1 = dx * pend_trade.position_size / 3 * CONTRACT_MULTIPLIER
            if not pend_trade.tp2_hit:
                pend_trade.pnl_tp2 = dx * pend_trade.position_size / 3 * CONTRACT_MULTIPLIER
            pend_trade.pnl_tp3 = dx * (pend_trade.position_size / 3) * CONTRACT_MULTIPLIER
            pend_trade.exit_date = pend_trade.entry_date
            pend_trade.exit_reason = 'Stop loss (same bar as fill)'
            pend_trade.closed = True
            pend_trade.bars_held = 1
            closed_trades.append(pend_trade)
            if last_trade_bar is not None:
                last_trade_bar = bar_idx
            if verbose:
                print(f"  [FILL+STOP] {pend_trade.side} {pend_trade.pattern_type} "
                      f"entry={price_text(pend_trade.entry_price)} "
                      f"stop={price_text(pend_trade.stop_price)} "
                      f"same bar — closed at stop")
        else:
            open_trades.append(pend_trade)
            if last_trade_bar is not None:
                last_trade_bar = bar_idx
            if verbose:
                print(f"  [FILL]  {pend_trade.side} {pend_trade.pattern_type} "
                      f"limit entry={price_text(pend_trade.entry_price)} "
                      f"stop={price_text(pend_trade.stop_price)} "
                      f"(bar {bar_idx}, placed {placed_bar})")
    return still_pending, last_trade_bar


def daily_window_for(df_day, bar_date, mode=None):
    """Daily bars visible to the trend filter at an intraday bar on `bar_date`.

    mode='legacy'    → includes bar_date's own (full) candle (look-ahead).
    mode='completed' → days strictly before bar_date.
    mode=None        → follow daily_mode() / env flags.
    """
    if df_day is None:
        return None
    if mode is None:
        mode = daily_mode()
    if mode == 'completed':
        return df_day[df_day.index.date < bar_date]
    if mode == 'legacy':
        return df_day[df_day.index.date <= bar_date]
    raise ValueError(f"daily_window_for does not handle mode={mode!r} — use daily_window_at")


def partial_daily_window(df_day, df_bars, bar_idx):
    """Daily frame the LIVE pipeline sees at `bar_idx` (partial mode).

    Completed days + the current day as a PARTIAL candle aggregated from the
    intraday bars up to and including `bar_idx`. Only O/H/L/C/V are built;
    consumers recompute indicators from Close (analyze_daily_trend) or read
    raw OHLC (detect_candlestick_patterns).
    """
    if df_day is None:
        return None
    last_ts = df_bars.index[bar_idx]
    day = last_ts.date()
    prev = df_day[df_day.index.date < day]
    intraday = df_bars.iloc[:bar_idx + 1]
    intraday = intraday[intraday.index.date == day]
    if intraday.empty:
        return prev
    row = pd.DataFrame({
        "Open": [float(intraday["Open"].iloc[0])],
        "High": [float(intraday["High"].max())],
        "Low": [float(intraday["Low"].min())],
        "Close": [float(intraday["Close"].iloc[-1])],
        "Volume": [float(intraday["Volume"].sum())],
    }, index=pd.DatetimeIndex([pd.Timestamp(last_ts).normalize()]))
    return pd.concat([prev, row])


def daily_window_at(df_day, df_bars, bar_idx, bar_date):
    """THE entry point for every daily window at a bar.

    partial mode → live-equivalent partial current-day row;
    otherwise      → daily_window_for() (legacy or completed).
    """
    if df_day is None:
        return None
    if daily_mode() == 'partial':
        if df_bars is None or bar_idx is None:
            # Caller omitted intraday context — fall back to legacy (documented).
            return daily_window_for(df_day, bar_date, mode='legacy')
        return partial_daily_window(df_day, df_bars, bar_idx)
    return daily_window_for(df_day, bar_date)


def run_backtest(df_bars, df_day, verbose=False, *, entry_filter=None, strict=False):
    """
    Walk through df_bars bar-by-bar. At each bar:
      1. Build a rolling window (all bars up to current)
      2. Run pattern detection on that window
      3. Generate trade setups
      4. Open new trades (if cooldown expired)
      5. Update existing open trades

    Works with any interval (M30, H1, Daily) — df_bars is the primary timeframe.
    An optional research filter can veto the highest-priority entry before
    execution. Replaying the engine preserves cooldown and exposure effects.
    strict=True surfaces signal-pipeline errors instead of skipping bars.
    Returns list of closed Trade objects.
    """
    total_bars = len(df_bars)
    controls = EntryControls.from_env()
    closed_trades = []
    open_trades = []
    pending_orders = []  # (trade, placed_bar_idx) — limit orders awaiting fill
    last_trade_bar = -TRADE_COOLDOWN  # cooldown tracker

    # Pre-compute daily trend for each bar date (use closest daily bar)
    # This simulates "what we knew at that point in time"
    daily_trend_cache = {}

    dm = daily_mode()
    print(f"\n[*] Starting backtest: {total_bars} bars, warmup={WARMUP_BARS}")
    print(f"    Position sizes: via _volume_risk_tier (aligned≈0.02, mild=0.01, severe=0.005)")
    if controls.metadata():
        print(f"    New entry controls: {controls.metadata()}")
    print(f"    Contract multiplier: ${CONTRACT_MULTIPLIER}/$1 per 1.0 lot")
    print(f"    Daily window mode: {dm}"
          + (" (current-day full candle = look-ahead)" if dm == 'legacy' else ""))
    print(f"    Paper inputs={BT_PAPER_INPUTS}, require trend={BT_REQUIRE_TREND}, "
          f"delay trail={BT_DELAY_TRAIL}")
    print()

    for i in range(WARMUP_BARS, total_bars):
        # ── Rolling window: bars 0..i (inclusive) ──
        window = df_bars.iloc[:i+1]
        current_price = float(window['Close'].iloc[-1])
        current_date = window.index[-1]
        atr = float(window['ATR'].iloc[-1])

        if pd.isna(atr) or atr <= 0:
            continue

        # ── Daily trend (as of this bar's date) ──
        bar_date = current_date.date()
        # Partial mode: daily state changes every bar (live's candle grows).
        trend_key = current_date if dm == 'partial' else bar_date
        if trend_key not in daily_trend_cache:
            daily_window = daily_window_at(df_day, df_bars, i, bar_date)
            if daily_window is not None and len(daily_window) >= 30:
                daily_trend_cache[trend_key] = analyze_daily_trend(daily_window)
            else:
                daily_trend_cache[trend_key] = {
                    'trend': 'NEUTRAL', 'strength': 0,
                    'close': current_price, 'ma20': current_price,
                    'ma50': current_price, 'rsi': 50.0,
                }
        daily_trend = daily_trend_cache[trend_key]

        # ── H1 trend (resample from M30 window) ──
        try:
            df_h1_window = window.resample('1h', label='right', closed='right').agg({
                'Open': 'first', 'High': 'max', 'Low': 'min',
                'Close': 'last', 'Volume': 'sum',
            }).dropna(subset=['Close'])
            if len(df_h1_window) >= 30:
                h1_trend = analyze_h1_trend(df_h1_window)
            else:
                h1_trend = {'trend': 'NEUTRAL', 'strength': 0,
                           'close': current_price, 'ma20': current_price,
                           'ma50': current_price, 'rsi': 50.0}
        except Exception:
            if strict:
                raise
            h1_trend = {'trend': 'NEUTRAL', 'strength': 0,
                       'close': current_price, 'ma20': current_price,
                       'ma50': current_price, 'rsi': 50.0}

        # ── 1. Update existing open trades first ──
        bar_high = float(window['High'].iloc[-1])
        bar_low = float(window['Low'].iloc[-1])
        bar_close = current_price
        bar_open = float(window['Open'].iloc[-1]) if 'Open' in window else None

        still_open = []
        for trade in open_trades:
            closed = simulate_trade_on_bar(trade, bar_high, bar_low, bar_close, atr, bar_open, exit_date=current_date)
            if closed:
                closed_trades.append(trade)
                if verbose:
                    print(f"  [CLOSE] {trade.side} {trade.pattern_type} "
                          f"entry={trade.entry_price:.0f} exit={trade.exit_price:.0f} "
                          f"pnl={trade.total_pnl:+.2f} ({trade.exit_reason})")
            else:
                still_open.append(trade)
        open_trades = still_open

        # ── 1b. Try to fill pending limit orders with this bar's range ──
        pending_orders, last_trade_bar = process_pending_orders(
            pending_orders, i, bar_high, bar_low, open_trades,
            closed_trades, verbose=verbose, last_trade_bar=last_trade_bar,
            bar_open=bar_open, bar_date=current_date)

        # ── 2. Scan for new setups (if cooldown expired) ──
        # NOTE (2026-09-08 Cursor review): pending limit orders do NOT block the
        # scan. Live has no such restriction — a waiting limit order and a fresh
        # breakout signal are independent. Only the cooldown window and an
        # active (filled) position gate new entries.
        if i - last_trade_bar < TRADE_COOLDOWN:
            continue
        # 2026-10-03 HIGH4: concurrency cap (parity with live SAME_DIR_MAX_
        # CONCURRENT=3). Default 1 = the published single-position baseline,
        # unchanged; BT_MAX_CONCURRENT=3 for a live-like exposure comparison.
        if _at_concurrency_cap(open_trades):
            continue  # at cap: update fills/pending only, no new entries

        # Find swing points on rolling window
        if BT_PAPER_INPUTS:
            points = find_swings_ordered(window['High'].values, window['Low'].values,
                                         atr=window['ATR'].values, close=window['Close'].values)
        else:
            points = find_swings_ordered(window['High'].values, window['Low'].values, lookback=3)
        if len(points) < 6:
            continue

        # Detect patterns
        try:
            patterns = detect_all_patterns(window, points, atr=atr)
            patterns = add_volume_to_patterns(patterns, window, points)
        except Exception:
            if strict:
                raise
            continue

        if not patterns:
            continue

        # Generate trade setups
        try:
            setups = generate_trade_setups(
                window, patterns, points, daily_trend, current_price, atr, h1_trend
            )
        except Exception:
            if strict:
                raise
            continue

        if not setups:
            continue

        # Enrich historical setups with the same metadata gates used by the
        # live analyzer. Without this step, the strict cron gate would reject
        # every backtest setup because generate_trade_setups() alone does not
        # attach kline_confirmed/counter_trend_severity/seedable fields.
        try:
            candle_m30 = detect_candlestick_patterns(window, lookback=12)
            day_window = daily_window_at(df_day, df_bars, i, bar_date)
            candle_day = detect_candlestick_patterns(day_window, lookback=8) if day_window is not None and not day_window.empty else []
            _inject_kline_scores(
                setups, candle_m30, candle_day,
                len(window) - 1, len(day_window) - 1 if day_window is not None and not day_window.empty else 0,
            )
            # 2026-09-08 review: rate the HISTORICAL bar's broker hour (not the
            # wall-clock hour the backtest runs at) and feed points/atr/closes so
            # the zone score and post-spike gate apply exactly as they do live.
            bar_ts = pd.Timestamp(current_date)
            if bar_ts.tzinfo is not None:
                bar_ts = bar_ts.tz_convert('UTC').tz_localize(None)
            broker_hour = (bar_ts.hour + BROKER_UTC_OFFSET_HOURS) % 24
            tq_level, _ = _time_quality_for_hour(broker_hour)
            _inject_push_metadata(
                setups, daily_trend, h1_trend, current_price=current_price,
                time_quality_override=tq_level, points=points, atr=atr,
                closes=window['Close'].values,
                # Score the BAR being replayed. Without this, session_bonus
                # follows the machine clock and changes which setup the
                # `new_trades[0]` pick below opens (2026-10-11 review).
                bar_time=bar_ts, defer_entry_controls=True,
            )
        except Exception:
            if strict:
                raise
            continue

        # Convert setups to trades
        new_trades = setups_to_trades(
            setups, current_price, atr, i, current_date, daily_trend, h1_trend
        )

        if new_trades:
            # Take only the highest-priority trade (first in sorted setups)
            best = new_trades[0]
            if best.prepare_entry(controls):
                continue
            if entry_filter is not None and not entry_filter(best):
                continue
            if best.limit_order:
                # Limit order: waits for a bar to trade at entry level.
                # Skip if a same-direction limit order is already pending.
                if not any(p.side == best.side for p, _ in pending_orders):
                    pending_orders.append((best, i))
                    if verbose:
                        print(f"  [PEND]  {best.side} {best.pattern_type} "
                              f"limit entry={best.entry_price:.0f} stop={best.stop_price:.0f} "
                              f"tp1={best.tp1_price:.0f}")
            else:
                open_trades.append(best)
                last_trade_bar = i
                if verbose:
                    print(f"  [OPEN]  {best.side} {best.pattern_type} "
                          f"entry={best.entry_price:.0f} stop={best.stop_price:.0f} "
                          f"tp1={best.tp1_price:.0f} tp2={best.tp2_price:.0f} "
                          f"pos={best.position_size} aligned={best.daily_aligned}")

    # Data ended with trades still open: mark them at the last close.
    last_close = float(df_bars['Close'].iloc[-1])
    closed_trades.extend(
        _mark_open_trades_at_data_end(open_trades, last_close, df_bars.index[-1]))

    return closed_trades


# ═══════════════════════════════════════════════════════════
# STATISTICS
# ═══════════════════════════════════════════════════════════

def realized_entry_stats(trades):
    """Entry diagnostics only count realized exits, not end-of-data marks."""
    return entry_breakdown(
        {"pattern": t.pattern_type, "direction": t.side, "pnl_r": t.rr_achieved, **t.entry_metrics()}
        for t in trades if t.closed and t.exit_reason != 'End of data')


def compute_stats(trades, starting_capital=10000.0):
    """Compute comprehensive backtest statistics."""
    if not trades:
        return {
            'total_trades': 0,
            'message': 'No trades were generated. Try increasing --days or adjusting parameters.',
        }

    pnls = [t.total_pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    breakevens = [p for p in pnls if p == 0]  # P2 FIX: track breakeven separately

    # Equity curve
    equity = [starting_capital]
    for p in pnls:
        equity.append(equity[-1] + p)

    # Max drawdown
    peak = equity[0]
    max_dd = 0.0
    max_dd_pct = 0.0
    for e in equity:
        if e > peak:
            peak = e
        dd = peak - e
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = (dd / peak) * 100 if peak > 0 else 0

    # Profit factor
    gross_profit = sum(wins) if wins else 0
    gross_loss = abs(sum(losses)) if losses else 0
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else float('inf')

    # Sharpe ratio
    # 2026-10-19 fix: 原本註解寫「annualized — per_trade * sqrt(bars_per_year)」，
    # 但下面實際係 `per_trade_sharpe * sqrt(len(pnls))` = 乘「交易筆數」嘅平方根
    # —— 唔係年化，而且會隨樣本變長而無條件上升（同一策略跑 2 年會自動高過跑 1 年）。
    # 為保持歷史可比性，`sharpe_ratio` 數值**唔改**，只把標籤改返做實情；另外新增
    # 一個真正按時間年化嘅 `sharpe_annualized`（樣本跨度由交易日期取，取唔到就 None）。
    pnl_std = float(np.std(pnls)) if len(pnls) > 1 else 0.0
    if len(pnls) > 1 and pnl_std > 0:
        # Sample-size scaled (NOT annualized): kept for baseline comparability.
        sharpe = (np.mean(pnls) / pnl_std) * np.sqrt(len(pnls))
    else:
        sharpe = 0

    sharpe_annualized = None
    if len(pnls) > 1:
        try:
            dates = sorted(str(t.entry_date) for t in trades if t.entry_date)
            if len(dates) >= 2:
                span_days = (pd.Timestamp(dates[-1]) - pd.Timestamp(dates[0])).days
                if span_days > 0 and pnl_std > 0:
                    trades_per_year = len(pnls) * 365.0 / span_days
                    sharpe_annualized = float(
                        (np.mean(pnls) / pnl_std) * np.sqrt(trades_per_year))
        except Exception:
            sharpe_annualized = None

    # Average hold time
    avg_bars = np.mean([t.bars_held for t in trades])

    # Win/loss streaks
    streak_win = 0
    streak_loss = 0
    max_streak_win = 0
    max_streak_loss = 0
    for p in pnls:
        if p > 0:
            streak_win += 1
            streak_loss = 0
            max_streak_win = max(max_streak_win, streak_win)
        else:
            streak_loss += 1
            streak_win = 0
            max_streak_loss = max(max_streak_loss, streak_loss)

    stats = {
        'total_trades': len(trades),
        'wins': len(wins),
        'losses': len(losses),
        'breakevens': len(breakevens),  # P2 FIX: separate breakeven count
        'win_rate': round(len(wins) / len(trades) * 100, 1) if trades else 0,
        'loss_rate': round(len(losses) / len(trades) * 100, 1) if trades else 0,
        'avg_win': round(np.mean(wins), 2) if wins else 0,
        'avg_loss': round(np.mean(losses), 2) if losses else 0,
        'profit_factor': round(profit_factor, 2),
        'expectancy': round(  # P2 FIX: per-trade expectancy in $
            (len(wins) / len(trades)) * (np.mean(wins) if wins else 0)
            - (len(losses) / len(trades)) * (abs(np.mean(losses)) if losses else 0),
            2
        ) if trades else 0,
        'net_pnl': round(sum(pnls), 2),
        'starting_capital': starting_capital,
        'ending_capital': round(equity[-1], 2),
        'return_pct': round((equity[-1] / starting_capital - 1) * 100, 2),
        'max_drawdown': round(max_dd, 2),
        'max_drawdown_pct': round(max_dd_pct, 1),
        # 2026-10-19: 標籤更正 —— 呢個係「per-trade Sharpe × sqrt(交易筆數)」，
        # 唔係年化。真正按時間年化嘅數喺 sharpe_annualized。兩者一齊報，
        # 唔可以再攞 sharpe_ratio 去跨樣本長度比較。
        'sharpe_ratio': round(sharpe, 2),
        'sharpe_ratio_note': 'sample-size scaled (per_trade * sqrt(n_trades)), NOT annualized',
        'sharpe_annualized': (round(sharpe_annualized, 2)
                              if sharpe_annualized is not None else None),
        'avg_bars_held': round(avg_bars, 1),
        'max_win_streak': max_streak_win,
        'max_loss_streak': max_streak_loss,
        'avg_rr': round(np.mean([t.rr_achieved for t in trades]), 2),
        # Exit reasons
        'exit_reasons': {},
        # TP1 hit rate
        'tp1_hit_rate': round(
            sum(1 for t in trades if t.tp1_hit) / len(trades) * 100, 1
        ),
        'tp2_hit_rate': round(
            sum(1 for t in trades if t.tp2_hit) / len(trades) * 100, 1
        ),
        'trail_activated_rate': round(
            sum(1 for t in trades if t.trail_active) / len(trades) * 100, 1
        ),
        # 2026-10-03 HIGH3/HIGH4: effective exit-model + concurrency in meta so
        # a report always says which engine produced it (no silent env flip).
        'exit_model': exit_model_name(MOMENTUM_HOLD_EXIT, HYBRID_EXIT),
        'momentum_hold': bool(MOMENTUM_HOLD_EXIT),
        'hybrid_exit': bool(MOMENTUM_HOLD_EXIT and HYBRID_EXIT),
        'max_concurrent': int(BT_MAX_CONCURRENT),
        # 2026-10-03 ext-review: "live allows 3" overclaims on its own — live
        # caps SAME-direction at 3 (both sides can total 6) while backtest
        # caps TOTAL concurrent. Say exactly that.
        'concurrency_note': ('single-position baseline (live allows 3 same-dir)'
                             if BT_MAX_CONCURRENT == 1 else
                             f'live-like cap={BT_MAX_CONCURRENT} TOTAL '
                             f'(live caps same-dir at 3)'),
        'daily_mode': daily_mode(),
        'paper_inputs': BT_PAPER_INPUTS,
        'require_trend': BT_REQUIRE_TREND,
        'delay_trail': BT_DELAY_TRAIL,
        'entry_controls': getattr(trades[0], 'entry_controls', None),  # legacy stats rows
    }

    # Exit reason breakdown
    for t in trades:
        reason = t.exit_reason or 'Unknown'
        stats['exit_reasons'][reason] = stats['exit_reasons'].get(reason, 0) + 1

    return stats


def compute_per_pattern_stats(trades):
    """Break down stats by pattern type."""
    pattern_groups = {}
    for t in trades:
        key = t.pattern_type
        if key not in pattern_groups:
            pattern_groups[key] = []
        pattern_groups[key].append(t)

    results = []
    for pattern, trade_list in sorted(pattern_groups.items(), key=lambda x: -sum(t.total_pnl for t in x[1])):
        pnls = [t.total_pnl for t in trade_list]
        wins = [p for p in pnls if p > 0]
        results.append({
            'pattern': pattern,
            'trades': len(trade_list),
            'wins': len(wins),
            'win_rate': round(len(wins) / len(trade_list) * 100, 1) if trade_list else 0,
            'net_pnl': round(sum(pnls), 2),
            'avg_pnl': round(np.mean(pnls), 2),
            'avg_rr': round(np.mean([t.rr_achieved for t in trade_list]), 2),
            'tp1_hit_rate': round(
                sum(1 for t in trade_list if t.tp1_hit) / len(trade_list) * 100, 1
            ),
        })
    return results


# ═══════════════════════════════════════════════════════════
# REPORT GENERATION
# ═══════════════════════════════════════════════════════════

def generate_report(stats, trades, per_pattern=None, days=60):
    """Generate Markdown backtest report."""
    today = datetime.now().strftime('%Y-%m-%d')

    if stats.get('total_trades', 0) == 0:
        return f"""# XAUUSD Pattern Backtest Report

**日期:** {today}
**回測期間:** {days} 天
**數據源:** Yahoo Finance GC=F (期貨)

---

> ⚠️ 沒有產生任何交易。可能原因：
> - 數據不足（yfinance 免費版最多 60 天 M30）
> - 波動率太低，無 pattern 偵測到
> - 所有 setup 都未觸發突破
>
> 建議：嘗試 `--days 60` 或在不同市況下運行。

*生成: {datetime.now().strftime('%Y-%m-%d %H:%M')}*
"""

    # Win rate color
    wr = stats['win_rate']
    wr_icon = '🟢' if wr >= 50 else '🟡' if wr >= 40 else '🔴'

    # Profit factor icon
    pf = stats['profit_factor']
    pf_icon = '🟢' if pf >= 1.5 else '🟡' if pf >= 1.0 else '🔴'

    # Trade table
    trade_rows = []
    for i, t in enumerate(trades[:50], 1):  # first 50 trades
        pnl_str = f"+${t.total_pnl:.2f}" if t.total_pnl > 0 else f"-${abs(t.total_pnl):.2f}"
        pnl_icon = '✅' if t.total_pnl > 0 else '❌'
        if hasattr(t.entry_date, 'strftime'):
            date_str = t.entry_date.strftime('%m/%d %H:%M')
        else:
            date_str = str(t.entry_date)[:11]
        exit_str = f"{t.exit_price:.0f}" if t.exit_price else "N/A"
        trade_rows.append(
            f"| {i} | {date_str} | {t.side} | {t.pattern_type} | "
            f"{t.entry_price:.0f} | {exit_str} | {t.exit_reason} | "
            f"{t.bars_held} | {pnl_str} {pnl_icon} |"
        )

    # Per-pattern table
    pattern_section = ""
    if per_pattern:
        pattern_rows = []
        for p in per_pattern:
            pnl_str = f"+${p['net_pnl']:.2f}" if p['net_pnl'] > 0 else f"-${abs(p['net_pnl']):.2f}"
            pattern_rows.append(
                f"| {p['pattern']} | {p['trades']} | {p['win_rate']}% | "
                f"{pnl_str} | {p['avg_pnl']:.2f} | {p['avg_rr']} | {p['tp1_hit_rate']}% |"
            )
        pattern_section = f"""
## 📊 按形態分拆

| 形態 | 交易數 | 勝率 | 淨盈虧 | 平均盈虧 | 平均 R:R | TP1 命中 |
|------|--------|------|--------|----------|----------|----------|
{chr(10).join(pattern_rows)}

---
"""

    report = f"""# XAUUSD Pattern Backtest Report

**日期:** {today}
**回測期間:** {days} 天 (yfinance GC=F M30)
**策略:** 形態突破 + 多時間框架趨勢過濾 + 3 級止盈
**出場模型:** {stats.get('exit_model', 'unknown')}（EXIT_MODEL／MOMENTUM_HOLD_EXIT 同 paper 同名同解析）
**日線:** {stats.get('daily_mode')}｜**自適應 swing + 鎖 ATR:** {stats.get('paper_inputs')}｜**要求趨勢支持:** {stats.get('require_trend')}｜**延後收緊 trail:** {stats.get('delay_trail')}
**併發:** {stats.get('concurrency_note', 'single-position baseline (live allows 3 same-dir)')}

---

## 📈 總體績效

| 指標 | 數值 | 評價 |
|------|------|------|
| 總交易數 | {stats['total_trades']} | |
| 勝率 | {wr}% | {wr_icon} |
| 盈利因子 (PF) | {pf} | {pf_icon} |
| 淨盈虧 | ${stats['net_pnl']:.2f} | |
| 起始資金 | ${stats['starting_capital']:.0f} | |
| 最終資金 | ${stats['ending_capital']:.2f} | |
| 回報率 | {stats['return_pct']}% | |
| 最大回撤 | ${stats['max_drawdown']:.2f} ({stats['max_drawdown_pct']}%) | |
| Sharpe Ratio | {stats['sharpe_ratio']} | |
| 平均持倉 (bars) | {stats['avg_bars_held']} | |
| 平均 R:R | {stats['avg_rr']} | |
| 最大連勝 | {stats['max_win_streak']} | |
| 最大連敗 | {stats['max_loss_streak']} | |

## 🎯 止盈命中率

| 指標 | 命中率 |
|------|--------|
| TP1 命中 | {stats['tp1_hit_rate']}% |
| TP2 命中 | {stats['tp2_hit_rate']}% |
| 追蹤止損觸發 | {stats['trail_activated_rate']}% |

## 📋 退出原因

| 原因 | 次數 |
|------|------|
{chr(10).join(f"| {k} | {v} |" for k, v in stats['exit_reasons'].items())}

{pattern_section}
## 📑 交易記錄 (前 50 筆)

| # | 入場時間 | 方向 | 形態 | 入場 | 出場 | 退出原因 | 持倉 | 盈虧 |
|---|----------|------|------|------|------|----------|------|------|
{chr(10).join(trade_rows)}

---

> ⚠️ **免責聲明:** 回測結果僅供參考，過去績效不代表未來表現。
> 📡 數據源: yfinance GC=F (期貨) | 回測引擎: bar-by-bar 滾動窗口

*生成: {datetime.now().strftime('%Y-%m-%d %H:%M')}*
"""
    return report


def export_equity_curve(trades, starting_capital=10000.0, path=None):
    """Export equity curve as CSV."""
    if path is None:
        path = os.path.join(OUTPUT_DIR, 'backtest_equity_curve.csv')

    rows = [('Trade', 'Date', 'PnL', 'Equity')]
    equity = starting_capital
    for i, t in enumerate(trades, 1):
        equity += t.total_pnl
        date_str = str(t.exit_date or t.entry_date)[:19]
        rows.append((i, date_str, round(t.total_pnl, 2), round(equity, 2)))

    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerows(rows)

    print(f"[OK] Equity curve: {path}")
    return path


def export_trades_csv(trades, path=None):
    """Export all trades as CSV."""
    if path is None:
        path = os.path.join(OUTPUT_DIR, 'backtest_trades.csv')

    if not trades:
        print("[!] No trades to export.")
        return path

    fields = list(trades[0].to_dict().keys())
    with open(path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for t in trades:
            writer.writerow(t.to_dict())

    print(f"[OK] Trades CSV: {path}")
    return path


# ═══════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description='XAUUSD Pattern Backtest')
    parser.add_argument('--days', type=int, default=60,
                        help='Backtest period in days. ≤60d→M30, ≤730d→H1, >730d→Daily')
    parser.add_argument('--json', action='store_true', help='Output JSON instead of Markdown')
    parser.add_argument('--by-pattern', action='store_true', help='Include per-pattern breakdown')
    parser.add_argument('--entry-stats', action='store_true',
                        help='Print realized R and MFE/MAE by pattern, entry session, direction and regime')
    parser.add_argument('--equity-curve', action='store_true', help='Export equity curve CSV')
    parser.add_argument('--trades-csv', action='store_true', help='Export all trades CSV')
    parser.add_argument('--verbose', '-v', action='store_true', help='Print each trade open/close')
    parser.add_argument('--capital', type=float, default=10000.0, help='Starting capital (USD)')
    args = parser.parse_args()

    # Fetch data
    df_bars, df_day = fetch_backtest_data(args.days)

    # Run backtest
    trades = run_backtest(df_bars, df_day, verbose=args.verbose)

    # Compute stats
    stats = compute_stats(trades, starting_capital=args.capital)

    # Per-pattern breakdown
    per_pattern = compute_per_pattern_stats(trades) if args.by_pattern else None

    # Output
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    if args.json:
        output = {
            'date': datetime.now().strftime('%Y-%m-%d'),
            'backtest_days': args.days,
            'stats': stats,
            'entry_diagnostics': realized_entry_stats(trades),
            'trades': [t.to_dict() for t in trades],
        }
        if per_pattern:
            output['per_pattern'] = per_pattern
        json_path = os.path.join(OUTPUT_DIR, f'backtest_{datetime.now().strftime("%Y%m%d")}.json')
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(output, f, indent=2, default=str, ensure_ascii=False)
        print(f"\n[OK] JSON: {json_path}")
    else:
        report = generate_report(stats, trades, per_pattern, args.days)
        report_path = os.path.join(OUTPUT_DIR, f'backtest_{datetime.now().strftime("%Y%m%d")}.md')
        with open(report_path, 'w', encoding='utf-8') as f:
            f.write(report)
        print(f"\n[OK] Report: {report_path}")

    # CSV exports
    if args.equity_curve:
        export_equity_curve(trades, args.capital)
    if args.trades_csv:
        export_trades_csv(trades)

    # Summary to console
    print(f"\n{'='*50}")
    print(f"  BACKTEST SUMMARY ({args.days} days)")
    print(f"{'='*50}")
    if stats.get('total_trades', 0) == 0:
        print(f"  No trades generated.")
    else:
        print(f"  Trades:     {stats['total_trades']}")
        print(f"  Win rate:   {stats['win_rate']}%  (W:{stats['wins']} L:{stats['losses']} BE:{stats.get('breakevens', 0)})")
        print(f"  Profit fac: {stats['profit_factor']}")
        print(f"  Expectancy: ${stats.get('expectancy', 0):.2f}/trade")
        print(f"  Net PnL:    ${stats['net_pnl']:.2f}")
        print(f"  Max DD:     ${stats['max_drawdown']:.2f} ({stats['max_drawdown_pct']}%)")
        print(f"  Sharpe:     {stats['sharpe_ratio']}")
        print(f"  TP1 hit:    {stats['tp1_hit_rate']}%")
    print(f"{'='*50}")
    if args.entry_stats:
        print("\n入場分析（只計實際模擬平倉，剔除期末標價）")
        print(format_breakdown(realized_entry_stats(trades)))


if __name__ == '__main__':
    main()
