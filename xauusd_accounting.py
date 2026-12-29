"""Shared ledger and XAUUSD units. No market-data imports or state I/O."""

import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from typing import Optional

HKT = timezone(timedelta(hours=8))
CONTRACT_MULTIPLIER = 100  # troy ounces per standard lot
SLIPPAGE_TICKS = 0.15  # USD per ounce per side, shared with the fill engines
DEFAULT_LOT_STEP = 0.01
MAX_SELL_EXTENSION_ATR = 0.5
ENTRY_POLICIES = ("baseline", "strict_sell", "long_only")  # increasingly restrictive
PRICE_SCALE = 1000  # study/report precision in USD/oz, not a broker tick-size claim
_LEVEL_KEYS = ("entry_price", "stop_price", "tp1_price", "tp2_price")


def price_units(value):
    """Nearest mill, ties to even. Never grade a ratio rounded for display."""
    return round(Decimal(str(value)) * PRICE_SCALE)


def quote_price(value):
    return price_units(value) / PRICE_SCALE


def entry_fill(quote, side):
    """Adverse simulation fill; a resting order still triggers at the quote."""
    sign = {"BUY": 1, "SELL": -1}[side]
    return (price_units(quote) + sign * price_units(SLIPPAGE_TICKS)) / PRICE_SCALE


def tighten_stop(original, previous, proposed, *, is_sell):
    """A newly armed BE or trail may only reduce risk, even on a resumed trade."""
    choose = min if is_sell else max
    return choose(original, previous if previous is not None else original, quote_price(proposed))


def price_text(value, *, cents=False):
    """No loss of quoted precision. Keep legacy whole-dollar labels compact."""
    text = f"{quote_price(value):.3f}"
    if not cents and text.endswith(".000"):
        return text[:-4]
    return text[:-1] if text.endswith("0") else text


def rr_text(rr):
    if rr is None:
        return "未確認"
    # A sub-threshold setup should never be described as qualifying.
    if rr < 1 and round(rr, 4) == 1:
        return "<1"
    return str(round(rr, 4))


@dataclass(frozen=True)
class SetupPrices:
    """Fixed pre-slippage quote and triggers; prices, not labels, are authoritative."""
    entry: float
    stop: float
    tp1: float
    tp2: float
    risk: float
    rr1: float
    rr2: float
    net_rr1: float

    @classmethod
    def at(cls, side, entry, stop, tp1, tp2):
        if side not in ("BUY", "SELL"):
            raise ValueError("Invalid setup side")
        sign = 1 if side == "BUY" else -1
        q, sl, a, b = map(price_units, (entry, stop, tp1, tp2))
        risk, gain, gain2 = sign * (q-sl), sign * (a-q), sign * (b-q)
        cost = 2 * price_units(SLIPPAGE_TICKS)
        return cls(q/PRICE_SCALE, sl/PRICE_SCALE, a/PRICE_SCALE, b/PRICE_SCALE,
                   risk/PRICE_SCALE, gain/risk if risk > 0 else 0, gain2/risk if risk > 0 else 0,
                   (gain-cost)/(risk+cost) if risk > 0 else 0)

    @property
    def structural(self):
        return (min(self.entry, self.stop, self.tp1, self.tp2, self.risk) > 0
                and 0 < self.rr1 < self.rr2)

    @property
    def eligible(self):
        return self.structural and self.rr1 >= 1

    def fields(self):
        return dict(entry_price=self.entry, stop_price=self.stop, tp1_price=self.tp1,
                    tp2_price=self.tp2, price_decimals=3, risk_amount=self.risk,
                    rr_tp1=self.rr1, rr_tp1_net=self.net_rr1)

    @classmethod
    def from_setup(cls, setup):
        """None means a text-only legacy report. A partial new contract is never legacy."""
        if "price_decimals" not in setup and not any(k in setup for k in _LEVEL_KEYS[1:]):
            return None
        direction = str(setup.get("direction", "")).strip()
        if direction not in ("BUY", "SELL", "🟢 BUY", "🔴 SELL"):
            raise ValueError("Invalid numeric setup direction")
        side = direction.split()[-1]
        values = tuple(setup.get(k) for k in _LEVEL_KEYS)
        if setup.get("price_decimals", 3) != 3 or not all(
                type(v) in (int, float) and 0 < v < math.inf for v in values):
            raise ValueError("Missing or invalid numeric setup prices")
        prices = cls.at(side, *values)
        if values != (prices.entry, prices.stop, prices.tp1, prices.tp2):
            raise ValueError("Off-grid setup prices")
        return prices


def price_contract_ok(setup):
    """Recheck new reports at consumption time, even if an eligibility flag is stale."""
    if not isinstance(setup, dict):
        return False
    try:
        prices = SetupPrices.from_setup(setup)
    except (ValueError, OverflowError, DecimalException):
        return False
    if prices is None:
        return True
    if not prices.eligible:
        return False
    derived = {"rr_tp1": prices.rr1, "rr_tp1_net": prices.net_rr1,
               "rr_tp2": prices.rr2, "risk_amount": prices.risk}
    return all(key not in setup or (type(setup[key]) in (int, float) and setup[key] == value)
               for key, value in derived.items())


def setup_rr_text(setup):
    if "rr_tp1_net" not in setup:
        return str(setup.get("rr_tp1", "未確認"))  # archived producer
    return (f"毛 {rr_text(setup['rr_tp1'])}:1 / 估算淨 {rr_text(setup['rr_tp1_net'])}:1"
            f"（滑點每邊 US${SLIPPAGE_TICKS:.2f}/oz）")


def is_experimental(record):
    """Only an explicit JSON true is suppressed; legacy rows stay in the mirror."""
    return isinstance(record, dict) and record.get("push_suppressed") is True


def counts_toward_r(record):
    return record.get("verified") is not False


def trusted_closes(log):
    """History is authoritative. Some old ledgers also kept CLOSED rows in trades."""
    seen = set()
    for bucket in ("history", "trades"):
        for row in log.get(bucket) or []:
            if row.get("status", "CLOSED" if bucket == "history" else None) != "CLOSED":
                continue
            trade_id = row.get("id")
            if trade_id:
                if trade_id in seen:
                    continue
                seen.add(trade_id)
            if counts_toward_r(row):
                yield row


def closed_hkt_day(stamp):
    """Naive ledger timestamps are UTC, never the report machine's local time."""
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(HKT).date().isoformat()
    except (ValueError, OverflowError):
        return None


def realized_day(row):
    # Use the booking time, not the bar being replayed after a data outage.
    # Only legacy rows with no close timestamp fall back to the HKT seed date.
    stamp = row.get("closed_time") or row.get("close_time")
    return closed_hkt_day(stamp) if stamp else row.get("seeded_date")


def realized_r_on(closes, day):
    """Sum trusted closes to ledger precision, including at the −3R boundary."""
    return round(math.fsum((row.get("pnl_r") or 0) for row in closes
                           if realized_day(row) == day), 2)


def _price(value):
    return float(str(value).split(" (")[0].replace("$", "").replace(",", ""))


def _loss_per_lot(entry, stop, include_slippage):
    if entry == stop or not all(math.isfinite(x) and x > 0 for x in (entry, stop)):
        raise ValueError("Invalid entry/stop")
    distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    if include_slippage:
        distance += 2 * Decimal(str(SLIPPAGE_TICKS))
    return distance * CONTRACT_MULTIPLIER


def stop_risk_usd(entry, stop, lots, *, include_slippage=False):
    """Quoted stop distance, optionally reserving both sides of the spread. No gaps."""
    try:
        entry, stop = _price(entry), _price(stop)
        lots = float(str(lots))
        if not math.isfinite(lots) or lots <= 0:
            return None
        per_lot = _loss_per_lot(entry, stop, include_slippage)
        return float(round(per_lot * Decimal(str(lots)), 2))
    except (TypeError, ValueError, DecimalException):
        return None


@dataclass(frozen=True)
class EntryPlan:
    lots: float
    planned_loss_usd: Optional[float] = None
    blocked: str = ""


@dataclass(frozen=True)
class EntryControls:
    """Veto or downsize a new order. Never increase the tier or resize a fill."""
    policy: str = "baseline"
    risk_usd: Optional[float] = None
    lot_step: float = DEFAULT_LOT_STEP

    def __post_init__(self):
        if self.policy not in ENTRY_POLICIES:
            raise ValueError(f"Unknown XAUUSD_ENTRY_POLICY: {self.policy!r}")
        for field in ("lot_step", "risk_usd"):
            value = getattr(self, field)
            if field == "risk_usd" and value is None:
                continue
            try:
                number = float(str(value))  # also rejects JSON true and numpy.bool_
            except ValueError:
                number = 0
            if not math.isfinite(number) or number <= 0:
                raise ValueError(f"XAUUSD_{field.upper()} must be finite and positive")
            object.__setattr__(self, field, number)

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("XAUUSD_ENTRY_POLICY", "baseline"),
                   os.environ.get("XAUUSD_RISK_USD"),
                   os.environ.get("XAUUSD_LOT_STEP", DEFAULT_LOT_STEP))

    def metadata(self):
        return asdict(self) if self.policy != "baseline" or self.risk_usd is not None else None

    def restrict_with(self, saved):
        """A separate paper worker can tighten, but not lift, a report's limits."""
        if not isinstance(saved, dict) or set(saved) != {"policy", "risk_usd", "lot_step"}:
            raise ValueError("Invalid report entry_controls")
        other = EntryControls(**saved)
        policy = max(self.policy, other.policy, key=ENTRY_POLICIES.index)
        budgets = [c for c in (self, other) if c.risk_usd is not None]
        if not budgets:
            return EntryControls(policy)
        step = max(c.lot_step for c in budgets)
        # Don't round a producer's lot onto an incompatible execution grid.
        try:
            if any(Decimal(str(step)) % Decimal(str(c.lot_step)) for c in budgets):
                raise ValueError("Incompatible lot steps")
        except DecimalException as exc:
            raise ValueError("Invalid lot step") from exc
        return EntryControls(policy, min(c.risk_usd for c in budgets), step)

    def plan(self, side, entry, stop, lots, *, mode="breakout", d1=None, h1=None, distance=None):
        """All prices are *quotes*, not slipped fills. Use only pre-entry data."""
        if side not in ("BUY", "SELL"):
            return EntryPlan(0, blocked="unknown direction")
        if side == "SELL" and self.policy == "long_only":
            return EntryPlan(0, blocked="long_only")
        if side == "SELL" and self.policy == "strict_sell":
            try:
                near = 0 <= float(str(distance)) <= MAX_SELL_EXTENSION_ATR
            except ValueError:
                near = False
            if mode != "breakout" or d1 != "BEARISH" or h1 != "BEARISH" or not near:
                return EntryPlan(0, blocked="strict_sell")
        try:
            lots = float(str(lots))
        except ValueError:
            lots = 0
        if not math.isfinite(lots) or lots <= 0:
            return EntryPlan(0, blocked="invalid lot size")
        if self.risk_usd is None:
            return EntryPlan(lots)
        try:
            entry, stop = _price(entry), _price(stop)
            if (entry > stop) != (side == "BUY"):
                return EntryPlan(0, blocked="invalid entry/stop")
            # Floor the exact decimal quote, not rounded dollar risk or a
            # float quotient (e.g. 0.03 // 0.01 can lose an entire step).
            step = Decimal(str(self.lot_step))
            cost = _loss_per_lot(entry, stop, include_slippage=True) * step
            units = min(Decimal(str(lots)) // step, Decimal(str(self.risk_usd)) // cost)
            if units < 1:
                return EntryPlan(0, blocked="below minimum lot")
            return EntryPlan(float(units * step), float(round(units * cost, 2)))
        except (ValueError, DecimalException):
            return EntryPlan(0, blocked="invalid risk inputs")


def setup_risk_text(setup):
    if setup.get("entry_block_reason"):
        return f"不開倉（{setup['entry_block_reason']}）"
    lots = setup.get("recommended_volume")
    controls = setup.get("entry_controls")
    cap = controls.get("risk_usd") if isinstance(controls, dict) else None
    usd = stop_risk_usd(setup.get("entry_price"), setup.get("stop_price", setup.get("stop_loss")), lots,
                        include_slippage=cap is not None)
    if usd is None:
        return "未確認（缺有效入場價、止損或手數）"
    if cap is not None:
        return f"US${usd:.2f}（{float(lots):g} lot，預算 US${cap}，含雙邊滑點，跳空可超額）"
    return f"US${usd:.2f}（{float(lots):g} lot，未計滑點及跳空）"
