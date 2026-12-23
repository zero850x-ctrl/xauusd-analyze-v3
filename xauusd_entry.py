"""M30 range-break entries. No broker, ledger, exit simulation or outcome data.

Timestamps label candle starts. The last row supplies only an opening quote:
its high, low, close, volume and indicators cannot confirm a decision.
"""

from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from xauusd_accounting import SLIPPAGE_TICKS


BAR = pd.Timedelta(minutes=30)
RANGE_BARS = 20
WAIT_BARS = 6
BUFFER_ATR = 0.10
MAX_RETEST_ATR = 0.50
STOP_FLOOR_ATR = 0.8
MODELS = ("fresh", "first_retest")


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


def range_breaks(bars, *, latest=False):
    """First close past a *prior* range. Six quiet bars before another attempt.

    Consecutive record highs/lows do not move a pending retest or start a new
    sequence. The quiet-period rule is causal even when a position is open.
    """
    closed = bars.iloc[:-1]
    upper = closed.High.shift().rolling(RANGE_BARS).max()
    lower = closed.Low.shift().rolling(RANGE_BARS).min()
    previous_atr = closed.ATR.shift()
    buffer = previous_atr * BUFFER_ATR
    up = closed.Close > upper + buffer
    down = closed.Close < lower - buffer
    raw = up | down
    quiet = raw.shift().rolling(WAIT_BARS).sum().eq(0)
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


def opening_veto(event, model, quote, stop, tp1, tp2):
    """Recheck the actual opening quote, not an assumed fill at the level."""
    if model not in MODELS:
        raise ValueError(f"Unknown range entry: {model}")
    if not all(math.isfinite(x) and x > 0 for x in (quote, stop, tp1, tp2)):
        return "invalid_price"
    distance = event.distance(quote)
    if distance <= 0 or (model == "first_retest" and distance > MAX_RETEST_ATR):
        return "outside_entry_zone"
    risk = event.sign * (quote - stop)
    if risk < STOP_FLOOR_ATR * event.atr:
        return "stop_too_close"
    if (event.sign * (tp1 - quote) <= 2 * SLIPPAGE_TICKS
            or event.sign * (tp2 - tp1) <= 0):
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
