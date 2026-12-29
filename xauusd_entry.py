"""M30 range breaks and reclaims. No broker, ledger, exit simulation or outcome data.

Timestamps label candle starts. The last row supplies only an opening quote:
its high, low, close, volume and indicators cannot confirm a decision.
"""

from dataclasses import dataclass
from decimal import Decimal
import math

import numpy as np
import pandas as pd

from xauusd_accounting import PRICE_SCALE, SLIPPAGE_TICKS, SetupPrices, price_units, quote_price


BAR = pd.Timedelta(minutes=30)
RANGE_BARS = 20
WAIT_BARS = 6
BUFFER_ATR = 0.10
MAX_RETEST_ATR = 0.50
STOP_FLOOR_ATR = 0.8
MODELS = ("fresh", "first_retest")
RECLAIMS = ("sweep_reclaim", "ma_reclaim")
SOURCES = ("fresh", *RECLAIMS)
SLOW_BARS = 50


@dataclass(frozen=True)
class Break:
    index: int
    order: str
    lower: float
    upper: float
    close: float
    atr: float

    @property
    def level(self):
        return self.upper if self.order == "BUY" else self.lower

    @property
    def sign(self):
        return 1 if self.order == "BUY" else -1

    @property
    def pattern(self):
        return {"type": f"M30 Range Break {RANGE_BARS}", "support": self.lower,
                "resistance": self.upper, "direction": "BULLISH" if self.sign == 1 else "BEARISH"}

    def distance(self, price):
        return self.sign * (price - self.level) / self.atr


@dataclass(frozen=True)
class Reclaim(Break):
    """Only the trigger changes. Keep the same prior range for stop/target construction."""
    source: str
    trigger: float

    @property
    def level(self):
        return self.trigger

    @property
    def pattern(self):
        return {**super().pattern, "type": f"M30 {self.source}"}


def _prior_range(closed):
    return (closed.High.shift().rolling(RANGE_BARS).max(),
            closed.Low.shift().rolling(RANGE_BARS).min(),
            closed.ATR.shift())


def _quiet(raw):
    return raw.shift().rolling(WAIT_BARS).sum().eq(0)


def range_breaks(bars, *, latest=False):
    """First close past a *prior* range. Six quiet bars before another attempt.

    Consecutive record highs/lows do not move a pending retest or start a new
    sequence. The quiet-period rule is causal even when a position is open.
    """
    closed = bars.iloc[:-1]
    upper, lower, previous_atr = _prior_range(closed)
    buffer = previous_atr * BUFFER_ATR
    up = closed.Close > upper + buffer
    down = closed.Close < lower - buffer
    quiet = _quiet(up | down)
    adjacent = closed.index.to_series().diff().eq(BAR)
    # A gap past the level is already spent. It still resets the quiet clock.
    crossed = (up & (closed.Open <= upper)) | (down & (closed.Open >= lower))
    ready = (crossed & quiet & adjacent & (upper > lower) & (lower > 0)
             & (previous_atr > 0) & np.isfinite(previous_atr) & (closed.ATR > 0))
    for i in np.flatnonzero(ready.to_numpy()):
        if latest and i < len(closed) - 1 - WAIT_BARS:
            continue
        values = (upper.iat[i], lower.iat[i], closed.Close.iat[i], closed.ATR.iat[i])
        if not all(math.isfinite(x) and x > 0 for x in values):
            continue
        yield Break(int(i), "BUY" if up.iat[i] else "SELL", float(lower.iat[i]),
                    float(upper.iat[i]), float(closed.Close.iat[i]), float(closed.ATR.iat[i]))


def reclaims(bars, *, latest=False):
    """Generate two independent signals from completed candles, never from prior trades.

    A sweep must leave and re-enter just one side of the old range. A trend
    pullback must stay inside it and cross the *previous* moving average.
    Neither an execution veto nor another source can restart the quiet clock.
    """
    closed = bars.iloc[:-1]
    upper, lower, previous_atr = _prior_range(closed)
    buffer = previous_atr * BUFFER_ATR
    op, hi, lo, close = closed.Open, closed.High, closed.Low, closed.Close
    inside = (op >= lower) & (op <= upper) & (close > lower) & (close < upper)
    sweep_up = inside & (lo < lower - buffer) & (hi < upper) & (close > op)
    sweep_down = inside & (hi > upper + buffer) & (lo > lower) & (close < op)

    prior = close.shift()
    fast = prior.rolling(RANGE_BARS).mean()
    slow = prior.rolling(SLOW_BARS).mean()
    slope = fast - fast.shift(WAIT_BARS)
    contained = (lo >= lower) & (hi <= upper)
    trend_up = (contained & (fast > slow) & (slope > 0) & (prior < fast)
                & (op <= fast) & (close > fast + buffer))
    trend_down = (contained & (fast < slow) & (slope < 0) & (prior > fast)
                  & (op >= fast) & (close < fast - buffer))

    valid = (closed.index.to_series().diff().eq(BAR) & (upper > lower) & (lower > 0)
             & (previous_atr > 0) & np.isfinite(previous_atr)
             & (closed.ATR > 0) & np.isfinite(closed.ATR))
    for name, up, down, buy_level, sell_level in (
            ("sweep_reclaim", sweep_up, sweep_down, lower, upper),
            ("ma_reclaim", trend_up, trend_down, fast, fast)):
        raw = up | down
        for i in np.flatnonzero((valid & raw & _quiet(raw)).to_numpy()):
            if latest and i != len(closed) - 1:
                continue
            buy = up.iat[i]
            trigger = (buy_level if buy else sell_level).iat[i]
            yield Reclaim(int(i), "BUY" if buy else "SELL", float(lower.iat[i]),
                          float(upper.iat[i]), float(close.iat[i]), float(closed.ATR.iat[i]),
                          name, quote_price(trigger))


def first_retest(bars, event, stop, tp1):
    """Return (confirmation index or None, state). First touch consumes the watch.

    There is no order at the old breakout price. A later close may qualify
    once, never after an invalidation, a missing bar or a spent target.
    """
    buy = event.order == "BUY"
    for i in range(event.index + 1, event.index + WAIT_BARS + 1):
        if bars.index[i] - bars.index[i - 1] != BAR:
            return None, "gap"
        if i == len(bars) - 1:
            return None, "waiting"
        op, high, low, close = (float(bars[col].iat[i]) for col in ("Open", "High", "Low", "Close"))
        if not (math.isfinite(high) and 0 < low <= close <= high and low <= op <= high):
            return None, "invalid_candle"
        spent = (low <= stop or high >= tp1) if buy else (high >= stop or low <= tp1)
        if spent:
            return None, "spent_bracket"
        edge = event.level + event.sign * BUFFER_ATR * event.atr
        touched = low <= edge if buy else high >= edge
        if touched:
            if (event.sign * (close - op) > 0
                    and 0 < event.distance(close) <= MAX_RETEST_ATR):
                return i, "confirmed"
            return None, "failed_first_touch"
    return None, "expired"


def stop_floor(atr):
    """Smallest mill-grid distance meeting the floor (e.g. 0.8 × 1.5 is exactly 1.200)."""
    return math.ceil(Decimal(str(atr)) * Decimal(str(STOP_FLOOR_ATR)) * PRICE_SCALE) / PRICE_SCALE


def opening_veto(event, model, quote, stop, tp1, tp2):
    """Recheck the actual opening quote, not an assumed fill at the level."""
    if model not in MODELS and model not in RECLAIMS:
        raise ValueError(f"Unknown range entry: {model}")
    if not all(math.isfinite(x) and x > 0 for x in (quote, stop, tp1, tp2)):
        return "invalid_price"
    distance = event.distance(quote)
    if distance <= 0 or (model == "first_retest" and distance > MAX_RETEST_ATR):
        return "outside_entry_zone"
    if model in RECLAIMS and not event.lower < quote < event.upper:
        return "outside_entry_zone"
    prices = SetupPrices.at(event.order, quote, stop, tp1, tp2)
    if prices.risk < stop_floor(event.atr):
        return "stop_too_close"
    if (event.sign * (price_units(tp1) - price_units(quote)) <= 2 * price_units(SLIPPAGE_TICKS)
            or event.sign * (prices.tp2 - prices.tp1) <= 0):
        return "invalid_targets"
    return None


class ClosedHistory:
    """Only complete D1/H1 bars as of the prospective fill, not the replay day."""

    def __init__(self, bars, daily):
        for frame in (bars, daily):
            idx = frame.index
            if (not isinstance(idx, pd.DatetimeIndex) or idx.tz is None or str(idx.tz) != "UTC"
                    or idx.hasnans or not idx.is_unique or not idx.is_monotonic_increasing):
                raise ValueError("Expected unique, increasing UTC candle-start times")
        if (not bars.index.floor("30min").equals(bars.index)
                or (bars.index[1:] - bars.index[:-1]).min() != BAR):
            raise ValueError("Expected a UTC M30 grid")
        if not daily.index.normalize().equals(daily.index):
            raise ValueError("Expected daily candles to start at UTC midnight")
        # H1 labels are CLOSE times. A complete hour requires both half-hours.
        hours = bars.iloc[:-1].resample("1h", closed="left", label="right")
        self.hourly = hours.Close.last().loc[hours.Close.count() == 2].to_frame()
        self.bars = bars
        self.daily = daily

    def before(self, i):
        at = self.bars.index[i]
        h = self.hourly.index.searchsorted(at, side="right")
        d = self.daily.index.searchsorted(at - pd.Timedelta(days=1), side="right")
        if (h < 30 or d < 30 or self.hourly.index[h - 1] != at.floor("1h")
                or at - self.daily.index[d - 1] > pd.Timedelta(days=5)):
            return None
        # MA50, candle scoring and the spike check all fit these windows.
        return (self.bars.iloc[max(0, i - 60):i], self.hourly.iloc[max(0, h - 60):h],
                self.daily.iloc[max(0, d - 60):d])
