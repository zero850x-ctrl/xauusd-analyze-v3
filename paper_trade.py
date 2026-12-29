#!/usr/bin/env python3
"""
Paper Trade Backtest for analyze_v3.py signals.
Logs paper trades and checks outcomes against historical M30 data.

Discipline Guards (updated 2026-08-22, based on 138-trade combined sample):
  - cron_push_eligible gate: only seed eligible setups (includes SL+TP mandatory)
  - Anti-martingale: block volume > 0.01 after 3+ same-day consecutive losses
  - Anti-stacking: opposite-direction LIVE always blocked; same-direction
    allowed up to SAME_DIR_MAX_CONCURRENT (3); 3rd tranche needs an existing
    same-dir LIVE ≥ +1R floating (pyramiding). Gate lives in discipline_check.
  - SL floor: reject SL < 0.8×ATR (too tight = noise stop-out)
  - Only a fresh TradingView spot report may seed or price S3. Existing
    staged exits and resting orders are checked against independent spot bars.
  - Max daily loss: stop after -3R realized on the HKT close day, per book
  - Cooldown: block new trade < 15 min after last close (enforced)
  - Danger hour re-check: block seed at 07/18 broker even if JSON was analyzed earlier
  - Min holding: warn on close < 15 bars (scalping = poor expectancy in 138-sample)
  - Direction bias log: warn when 3+ consecutive trades same direction
  - Seed dedup: LIVE same pattern+direction+entry_mode (any day) or CLOSED
    same key today → skip (keep existing fill). IDs from max suffix in
    trades+history.

Usage:
  python3 paper_trade.py                    # Run full cycle: seed trades + check prior
  python3 paper_trade.py --check-only       # Only check prior paper trades
  python3 paper_trade.py --seed-only        # Only seed new paper trades from latest JSON
"""

import json, os, sys, argparse, tempfile, copy, math, glob
from datetime import datetime, timezone, timedelta

import numpy as np
import yfinance as yf

from xauusd_accounting import (
    CONTRACT_MULTIPLIER, HKT, SLIPPAGE_TICKS, EntryControls, SetupPrices, counts_toward_r as _counts_toward_r,
    entry_fill, is_experimental as _is_experimental, price_contract_ok, price_text, quote_price,
    realized_r_on, stop_risk_usd, tighten_stop, trusted_closes,
)
from xauusd_diagnostics import UNKNOWN, entry_session, excursion_fields, update_excursions

# TradingView data feed (preferred for spot XAUUSD)
try:
    from tvDatafeed import TvDatafeed, Interval as TVInterval
    _tv = TvDatafeed()
    _TV_AVAILABLE = True
except Exception:
    _tv = None
    _TV_AVAILABLE = False

# 2026-09-14: overridable so verification scripts / test harnesses can point at a
# sandbox file instead of the live ledger. Unset ⇒ live path (cron unchanged).
LOG_PATH = os.path.expanduser(
    os.environ.get("XAUUSD_PAPER_LOG") or "~/.hermes/reports/paper_trade_log.json"
)

# ── Seed shape guard (2026-09-14) ──────────────────────────────────────────
# An entry this far from the report's price is fixture / stale data, not a
# market setup. Incident: 2026-09-13 09:13 HKT a verification script proxied the
# paper_trade module, so the test harness's `save_log` stub landed on the proxy
# and the real `save_log` wrote two test-fixture BUYs (entry 3400, SL 3300,
# quality "?") into the live ledger while XAUUSD traded ~4332. They then held
# the "opposite LIVE — no stacking" gate shut (and faked +9.5R floating on BUY)
# until they were found on 09-14.
MAX_ENTRY_DRIFT_PCT = 0.10


def _json_path():
    """Analyze JSON path for *local* (HKT) today.

    2026-09-11 fix: analyze_v3.py is invoked as
    `--output ~/.hermes/reports/xauusd_v3_$(date +%Y-%m-%d).json`, i.e. the
    LOCAL date. This function used the UTC date, so every cron run between
    HKT 00:00-08:00 (UTC 16:00-24:00 of the *previous* day) loaded yesterday's
    file — no eligible setups, nothing seeded, stale outcomes checked.
    Observed: the 09-11 07:00 Double Top SELL was never paper-seeded.
    """
    local = os.path.expanduser(
        f"~/.hermes/reports/xauusd_v3_{datetime.now().strftime('%Y-%m-%d')}.json")
    if os.path.exists(local):
        return local
    # fallback: newest analyze JSON (covers weekend stubs / symlink gaps)
    cands = sorted(glob.glob(os.path.expanduser("~/.hermes/reports/xauusd_v3_*.json")),
                   key=os.path.getmtime, reverse=True)
    return cands[0] if cands else local


JSON_PATH = _json_path()  # resolved at import; main() re-resolves via _json_path()

# ═══════════════════════════════════════════════════════════
# Discipline Guards (138-trade combined sample through 2026-07-30)
# ═══════════════════════════════════════════════════════════
MIN_HOLDING_BARS = 3          # 3 × M30 = 15 min minimum hold
COOLDOWN_MINUTES = 15         # No new trade within 15 min of last close (enforced)
MAX_BARS_HELD = 100           # Timeout exit, aligned with backtest.py (≈2 days M30)


def _env_float(name, default, tag, allow_zero=False):
    """Parse-safe, DOMAIN-safe float env read: a bad knob must not import-fail.

    This module is imported by every strategy path, so an unguarded float() on
    one override would halt trading that has nothing to do with it.

    2026-09-18 review: catching ValueError is NOT enough, because a bad value can
    silently INVERT a rule instead of failing:

    - `nan` parses fine and every comparison against nan is False → a threshold
      never trips and `nan <= 0` is not "disabled", so the rule is silently
      abolished.
    - `inf` / `1e400` is the mirror image: `x < inf` is always True, so the rule
      goes quiet forever and is indistinguishable from "no rule".
    - A negative (sign typo) has no meaning here and would silently disable it.

    All three warn and fall back to the default, like a bad parse.

    `allow_zero` is opt-in for knobs where 0 is a DOCUMENTED "disable" value
    (martingale stale-level). Exit-geometry knobs must stay strictly positive:
    a 0×ATR trail is an instant stop, not "off", so it is rejected.
    """
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        print(f"⚠️ [{tag}] {name}={raw!r} 唔係數字 — 用預設 {default}")
        return float(default)
    if not math.isfinite(val) or val < 0 or (val == 0 and not allow_zero):
        desc = "唔係有限非負數" if allow_zero else "唔係有限正數"
        print(f"⚠️ [{tag}] {name}={raw!r} {desc} — 用預設 {default}")
        return float(default)
    return val


def _env_int(name, default, tag, lo, hi):
    """Parse-safe signed integer env read, inclusive range [lo, hi].

    Same contract as `_env_float` (bad value → warn + default, never an import
    crash) but negatives are legal — the broker UTC offset defaults to -3.
    ⚠️ Must behave exactly like analyze_v3's helper of the same name (the test
    compares both on every bad value).
    """
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        print(f"⚠️ [{tag}] {name}={raw!r} 唔係整數 — 用預設 {default}")
        return int(default)
    if not lo <= val <= hi:
        print(f"⚠️ [{tag}] {name}={raw!r} 超出 {lo}..{hi} — 用預設 {default}")
        return int(default)
    return val


# Seeds are booked at the report's prices and the martingale opens/closes at
# its `price`, so an older report is not traded on. Paper runs after the push
# steps (README step 2 already stops pushes past 5 min), so the limit has to
# cover that delay, yet stay short enough to refuse an earlier tick's report.
MAX_REPORT_AGE_MIN = _env_float("XAUUSD_MAX_REPORT_AGE_MIN", 10, "新鮮度")


# ═══════════════════════════════════════════════════════════
# 出場參數（2026-09-28 修 dead config）
# ═══════════════════════════════════════════════════════════
# 以前呢兩個門檻係**寫死**喺 _simulate_staged_exit 入面（trail 距離 1.5、
# legacy arm 門檻 2.0），令 `TRAIL_STOP_ATR` / `TRAIL_PROFIT_ATR` 環境變數
# 完全冇效 —— 而報告層又照住 analyze_v3 嘅 `MOM_HOLD_TRAIL_ATR` 印
# 「每 +$X 利潤」，於是顯示同實際行為唔一致。
# ⚠️ 變數名同 default **必須同 analyze_v3.py 一致**（test 有 anti-drift 守衛）。
TRAIL_PROFIT_ATR = _env_float("TRAIL_PROFIT_ATR", 2.0, "出場")   # 非 momentum-hold 時嘅 arm 門檻
TRAIL_STOP_ATR = _env_float("TRAIL_STOP_ATR", 1.5, "出場")       # 移動止損距離（ATR 倍數）

# 2026-10-10 review: single source for the exit model, captured ONCE at import.
# The env still works (`EXIT_MODEL=hybrid python3 paper_trade.py`, or the older
# `MOMENTUM_HOLD_EXIT=0`), but the value is frozen here so a change made while a
# position is open cannot rewrite that position's outcome — every trade records
# the model it was seeded under and `_simulate_staged_exit` prefers that pinned
# value over the environment. Parsing must stay identical to analyze_v3's
# `_env_exit_model`; test_exit_hybrid A1 compares both over an env matrix.
#
# 2026-11-10: third model `hybrid` = momentum-hold's BE + trail from TP1, but
# fixed TP2 still takes 1/3 (the tail 1/3 rides TRAIL_STOP_ATR×ATR).
# MOMENTUM_HOLD_EXIT now means "TP1 arms BE + trail" (True for momentum-hold
# AND hybrid); HYBRID_EXIT keeps TP2 alive on top of that.
EXIT_MODELS = ("momentum-hold", "fixed-tp2", "hybrid")


def _env_exit_model(tag):
    """EXIT_MODEL → model name. Bad value: warn + follow MOMENTUM_HOLD_EXIT.

    An unset or empty EXIT_MODEL falls back to the older MOMENTUM_HOLD_EXIT
    switch, so existing cron envs keep their model. Never raises: this module
    is imported by every strategy path (same rule as `_env_float`).
    """
    fallback = ("momentum-hold" if os.environ.get("MOMENTUM_HOLD_EXIT", "1") == "1"
                else "fixed-tp2")
    raw = os.environ.get("EXIT_MODEL")
    if raw is None or raw.strip() == "":
        return fallback
    model = raw.strip().lower()
    if model not in EXIT_MODELS:
        print(f"⚠️ [{tag}] EXIT_MODEL={raw!r} 唔係 {'/'.join(EXIT_MODELS)}"
              f" — 用 {fallback}（跟 MOMENTUM_HOLD_EXIT）")
        return fallback
    return model


_EXIT_MODEL_AT_IMPORT = _env_exit_model("出場")
MOMENTUM_HOLD_EXIT = _EXIT_MODEL_AT_IMPORT != "fixed-tp2"
HYBRID_EXIT = _EXIT_MODEL_AT_IMPORT == "hybrid"


def _exit_model_pin(momentum_hold, hybrid):
    """Ledger value for a trade's exit model.

    momentum-hold → True and fixed-tp2 → False (the pre-hybrid format, so
    existing rows and older readers are unchanged); hybrid → "hybrid".
    Rollback caveat: pre-hybrid code reads the "hybrid" string as truthy, i.e.
    such a trade would finish under momentum-hold (TP2 retired) after a revert.
    """
    if not momentum_hold:
        return False
    return "hybrid" if hybrid else True


def _pinned_exit_flags(exit_model):
    """Pinned ledger value → (momentum_hold, hybrid).

    None (unpinned) or an unrecognised string → this process's import-time
    constants, the same fallback an unpinned trade has always had.
    """
    if exit_model is None:
        return MOMENTUM_HOLD_EXIT, HYBRID_EXIT
    if isinstance(exit_model, str):
        name = exit_model.strip().lower()
        if name == "hybrid":
            return True, True
        if name == "momentum-hold":
            return True, False
        if name == "fixed-tp2":
            return False, False
        return MOMENTUM_HOLD_EXIT, HYBRID_EXIT
    return bool(exit_model), False


def _report_exit_pin(data):
    """Convert the producer's choice to the ledger format before placing an order."""
    model = data.get("exit_model")
    if model is not None and not isinstance(model, bool):
        if not isinstance(model, str) or model.strip().lower() not in EXIT_MODELS:
            print(f"⛔ 未知報告 exit_model={model!r}，唔開新倉")
            return None
    # Old reports without a model keep the historical process default.
    return _exit_model_pin(*_pinned_exit_flags(model))


ANTI_MARTINGALE = True         # Block volume increase after consecutive losses
# 2026-09-08 review: 5 was dead config — MAX_DAILY_LOSS_R=3 always fires first
# (5 losses ≥ 3R). 3 same-day consecutive losses is the earliest point at which
# this guard can still do something the daily-R cap does not.
ANTI_MART_LOSS_LIMIT = 3       # 3+ same-day consecutive losses → volume capped at 0.01
SL_MIN_ATR_MULT = 0.8          # SL must be >= 0.8 × ATR (2026-08-22: 0.5→0.8, fewer noise stop-outs)
MAX_DAILY_LOSS_R = 3           # Stop trading after -3R daily drawdown
ANTI_STACKING = True           # Enable stacking / overlap guards
ANTI_STACKING_OPPOSITE_ONLY = False  # False: also cap same-direction concurrency
# Same-direction stacking allowed up to 3 concurrent; opposite always blocked.
SAME_DIR_MAX_CONCURRENT = 3
# 2026-09-08 review: pyramiding rule (mentor scaled INTO profit, 0.05→0.2→0.35).
# The 2nd tranche is free (breakout + pullback of one signal are one position
# split). From the 3rd tranche on, at least one existing same-direction LIVE
# trade must show floating profit ≥ PYRAMID_MIN_R × its own risk.
PYRAMID_FREE_TRANCHES = 2
PYRAMID_MIN_R = 1.0
DANGER_HOURS = {7, 18}         # 07/18 broker hard-block (138-sample)
DIR_BIAS_LIMIT = 3             # Warn when 3+ consecutive trades same direction


def _broker_offset(data=None):
    """Broker UTC offset in hours: the report's own value, else env, else -3."""
    if data and isinstance(data.get('time_quality'), dict):
        raw = data['time_quality'].get('broker_utc_offset_hours', -3)
        try:
            return int(raw)
        except (TypeError, ValueError):
            print(f"⚠️ [時段] report broker_utc_offset_hours={raw!r} 唔係整數 — 用 -3")
            return -3
    return _env_int('BROKER_UTC_OFFSET_HOURS', -3, '時段', -12, 14)


def _broker_hour(data=None, now=None):
    """Current hour in broker-local time (matches analyze_v3 JSON metadata)."""
    utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return (utc.hour + _broker_offset(data)) % 24


def _runtime_danger_blocked(data=None, now=None):
    """Re-check danger hour at seed time (07/18 broker — 138-sample hard-block)."""
    return _broker_hour(data, now) in DANGER_HOURS


def _setup_is_seedable(setup):
    """Whether this setup can be seeded now (uses analyze_v3 seedable metadata)."""
    # Never revive an explicitly rejected setup from legacy fallbacks.
    if setup.get('cron_push_eligible') is False:
        return False
    if setup.get('seedable') is not None:
        return bool(setup['seedable'])
    status = setup.get('entry_status', '')
    if '🚫' in status:
        return False
    mode = setup.get('entry_mode', 'breakout')
    if mode in ('boundary', 'fib0786'):
        return True
    trigger = setup.get('entry_trigger', '')
    if '已' in trigger:
        return True
    return '等待' not in status


def _ledger_push_suppressed(setup):
    """Tri-state provenance for the paper ledger.

    True/False only when the producer stored a bool. Missing or null stays
    None — coercing that to False would label unknown seeds as "was pushed".
    """
    if not isinstance(setup, dict):
        return None
    val = setup.get('push_suppressed')
    return val if isinstance(val, bool) else None


def _book_view(log, experimental):
    """The slice of the ledger one book's discipline is judged against.

    Seeding ignores push_suppressed on purpose (limit modes collect real
    fills), so the ledger holds two populations. Daily loss, cooldown,
    stacking and anti-martingale must each see only their own book, or
    experimental trades veto live-mirror seeds and that book stops mirroring
    live. Dedup and trade ids keep using the whole ledger.
    """
    return {
        "trades": [t for t in log.get("trades", []) if _is_experimental(t) is experimental],
        "history": [h for h in log.get("history", []) if _is_experimental(h) is experimental],
    }


def _parse_entry_from_setup(setup, current_price):
    """Parse machine-readable entry price from setup JSON."""
    if setup.get('entry_price') is not None:
        try:
            return float(setup['entry_price'])
        except (TypeError, ValueError):
            pass
    trigger = setup.get('entry_trigger', '')
    if '已突破' in trigger or '已跌穿' in trigger:
        return float(current_price) if current_price else None
    if '$' in trigger:
        import re
        m = re.search(r'(\d+(?:\.\d+)?)', trigger.split('$')[-1])
        if m:
            return float(m.group(1))
    return None


def _setup_price(s, key):
    """由 setup 字串抽價錢（`'$4048 (1.0 Fib ext)...'` → `4048.0`）。

    2026-09-28: 呢個表達式原本喺 `seed_trades` 同 `run_backtest` 共 **4 處**
    inline 重複。顯示格式一改（例如 `tp2` 加咗「⚠️ 停用」尾巴）就冇人知要
    四處一齊驗 —— 抽成單一入口，令 `test_exit_plan_display.py` 可以測真身
    而唔係複製一份解析邏輯（複製品永遠唔會 fail）。

    語義**刻意**同原本 inline 完全一樣：key 唔存在 → `0.0`；存在但格式壞 →
    照樣 raise（唔靜靜吞，維持原本嘅爆法）。
    """
    if key not in s:
        return 0.0
    return float(s[key].split("$")[1].split(" ")[0])


def _entry_prices(setup, current_price):
    """Use the same validated, unslipped bracket for seeding and historical replay."""
    if not price_contract_ok(setup):
        raise ValueError("Invalid numeric bracket or TP1 below 1R")
    prices = SetupPrices.from_setup(setup)
    if prices is not None:
        return prices
    # A pre-mill report may only have dollar labels. Do not reinterpret its
    # old eligibility flag using levels rounded for display by the old writer.
    levels = (_parse_entry_from_setup(setup, current_price),
              float(str(setup["stop_loss"]).replace("$", "").replace(",", "")),
              _setup_price(setup, "tp1"), _setup_price(setup, "tp2"))
    if any(v is None or not math.isfinite(v) for v in levels):
        raise ValueError("Missing or nonfinite legacy level")
    return SetupPrices.at(_norm_dir(setup.get("direction")), *levels)


def _last_close_dt(log):
    """Most recent close timestamp from history."""
    latest = None
    for h in log.get('history', []):
        if h.get('status') != 'CLOSED' or not _counts_toward_r(h):
            continue
        dt = _parse_dt(h.get('closed_time') or h.get('seeded_time'))
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


def _cooldown_active(log, now=None):
    """True if last close was within COOLDOWN_MINUTES."""
    last = _last_close_dt(log)
    if last is None:
        return False
    elapsed = ((now or datetime.now(timezone.utc)) - last).total_seconds() / 60.0
    return elapsed < COOLDOWN_MINUTES


def _effective_stop(stop, trail_stop, trail_active, is_sell):
    """Clamp trailing stop so it never loosens beyond the original stop."""
    if trail_active and trail_stop is not None:
        eff = trail_stop
        return min(eff, stop) if is_sell else max(eff, stop)
    return stop


def _finite_px(val):
    """Parse a price; None if missing / non-finite (never default to 0).

    2026-10-10 review: `bool` is rejected explicitly. `float(True) == 1.0`, so a
    JSON `true` where a price belongs silently became a $1.00 price — a value
    that passes every finite check and produces a nonsense R.
    2026-10-10 外審 follow-up: `np.bool_` too. `isinstance(np.bool_(True), bool)`
    is **False** (numpy's bool_ is not a subclass of Python bool), so a boolean
    that travelled through a pandas/numpy object walked straight past the guard
    above and still became $1.00.
    """
    if isinstance(val, (bool, np.bool_)) or val is np.True_ or val is np.False_:
        return None
    try:
        x = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(x):
        return None
    return x


def _exit_fill(level, bar_open, is_sell, is_stop, bar_low=None, bar_high=None):
    """Gap-aware exit fill — never a price the bar did not trade.

    If the bar OPENED beyond the trigger level, the exit happens at the open
    (worse for a stop, better for a target); otherwise at the level itself.
    Both add SLIPPAGE_TICKS in the adverse direction for a *close* (a SELL
    exits by buying, so it pays up; a BUY exits by selling, so it gives up).

    2026-09-12: fixes stuck trades. When the seed bar is skipped (look-ahead
    guard) the next bar can *gap* past the stop, so filling at the stop price
    produces a fill outside the bar's traded range — _guard_close then rejects
    it forever and the trade never closes.

    Note the incident fill is deliberately pessimistic: a real stop order
    would usually have filled inside the skipped seed bar, but the simulator
    cannot see that bar without look-ahead, so it books the next bar's open.
    pnl_r < -1 on a gap stop is expected, not a bug.

    2026-09-12 review (3-model consensus): `bar_open` must be the RAW open
    (None/NaN when the feed lacks it), never a proxy such as the entry price.
    With no open the fill falls back to the level clamped into the bar's
    [bar_low, bar_high] range when those are given — an unknown open must not
    produce a fill the bar never traded, or the stuck-LIVE bug returns.
    """
    lvl = _finite_px(level)
    if lvl is None:
        raise ValueError("exit trigger level must be finite")
    op = _finite_px(bar_open)
    if op is None:
        px = lvl
        lo = _finite_px(bar_low)
        hi = _finite_px(bar_high)
        if lo is not None and hi is not None and lo <= hi:
            px = min(max(px, lo), hi)
    elif is_sell:
        px = max(lvl, op) if is_stop else min(lvl, op)
    else:
        px = min(lvl, op) if is_stop else max(lvl, op)
    return px + SLIPPAGE_TICKS if is_sell else px - SLIPPAGE_TICKS


def _norm_dir(direction):
    """Canonical BUY/SELL from setup or log strings (emoji prefixes allowed)."""
    s = (direction or "").upper()
    if "SELL" in s:
        return "SELL"
    if "BUY" in s:
        return "BUY"
    return ""


def _calendar_date(val):
    """Return YYYY-MM-DD or None. Rejects empty / timestamp-suffix matches."""
    if val is None:
        return None
    s = str(val).strip()[:10]
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None
    return s


def _hkt_day(ts):
    """Trade-day (HKT) for a close/seed stamp.

    Goes through `_parse_dt`, so '...Z', '...+00:00' and the space-separated
    `str(tz-aware datetime)` form are all converted from their real instant.
    The old `strptime` only understood the 'T' form and ignored any offset; the
    space form fell through to `ts[:10]`, the UTC calendar date, which is the
    wrong HKT day for 16:00-23:59 UTC (2026-10-11 review). A bare date label is
    already a calendar day and stays as is. Naive stamps are read as UTC.
    """
    if not ts:
        return None
    text = str(ts).strip()
    if len(text) <= 10:
        return text or None
    dt = _parse_dt(text)
    if dt is None:
        return text[:10] or None
    return dt.astimezone(HKT).strftime("%Y-%m-%d")


def _iso_z(dt):
    """UTC stamp with a trailing Z — the format every live writer produces.

    `str(aware_datetime)` gives '2026-10-10 20:00:00+00:00'; the readers should
    never have to guess that variant.
    """
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _report_date(data):
    """Trade-day from analyze JSON; fall back to HKT today if invalid.

    2026-09-11: the trade day is HKT (the cron window is 07:00-23:59 HKT and
    the analyze filename uses `$(date +%Y-%m-%d)` = HKT). Previously the JSON
    carried the UTC date, so between 00:00-07:59 HKT it disagreed with the
    filename, and same-day dedupe folded the 09-11 07:00 Double Top into the
    09-10 20:41 entry (which had already stopped out) — it never seeded.
    """
    parsed = _calendar_date((data or {}).get("date"))
    return parsed or datetime.now(HKT).strftime("%Y-%m-%d")


def _signal_key(pattern, direction, entry_mode="breakout"):
    """Stable seed identity. None if pattern is missing / '?' (not mergeable)."""
    p = (pattern or "").strip()
    if not p or p == "?":
        return None
    d = _norm_dir(direction)
    if not d:
        return None
    mode = (entry_mode or "breakout").strip() or "breakout"
    return (p, d, mode)


def _trade_signal_key(trade):
    return _signal_key(
        trade.get("pattern"),
        trade.get("direction"),
        trade.get("entry_mode", "breakout"),
    )


def _format_entry(px):
    v = _finite_px(px)
    return price_text(v, cents=True) if v is not None else "?"


def _iter_log_records(log):
    for t in list(log.get("trades") or []) + list(log.get("history") or []):
        yield t


def _existing_signal(log, key, today):
    """LIVE same key (any seeded_date) or CLOSED same key seeded today."""
    if key is None:
        return None
    for t in _iter_log_records(log):
        if _trade_signal_key(t) != key:
            continue
        if t.get("status") == "LIVE":
            return t
        if t.get("status") == "CLOSED" and _calendar_date(t.get("seeded_date")) == today:
            return t
    return None


def _next_trade_id(log, today):
    """Next {date}-NN using max numeric suffix across trades and history."""
    prefix = f"{today}-"
    max_n = 0
    for t in _iter_log_records(log):
        tid = str(t.get("id") or "")
        if not tid.startswith(prefix):
            continue
        suffix = tid[len(prefix):]
        try:
            n = int(suffix)
        except ValueError:
            continue
        if n > max_n:
            max_n = n
    return f"{today}-{max_n + 1:02d}"


# 2026-09-15: only the venue that produced the signal may decide a close.
# PAXG-USD is a crypto token, not the OANDA spot feed the report trades on:
# over 138 overlapping M30 bars (2026-09-10 → 09-14) its high ran a median
# $2.24 ABOVE spot (28 bars > $5) and its low $4.42 above, i.e. its range is
# shifted up — enough to trip a stop spot never touched (2026-09-14-01:
# PAXG high 4323.09 vs spot high 4317.83, SL 4320 → a phantom −1.0R). GC=F
# carries a $15-52 futures premium on top of that.
CLOSE_DECISIVE_SOURCES = ("tv",)

# A withheld close is RECOVERABLE (the next spot tick books the real price), which
# is why the venue gate fails closed instead of trusting a shifted series. But it
# also HIDES a dead TV feed: the 2026-09-15 `TVInterval.min_30` typo meant every
# tick silently fell through to PAXG and nobody noticed for days. So a deferral
# counts itself and escalates once it stops looking transient (12 ticks ≈ 1h on
# the 5-minute cron). Fail-safe, not fail-silent.
VENUE_STALE_ALERT_TICKS = 12


def _close_venue_confirmed(data_source):
    """Is this venue allowed to decide a close? Only the signal's own spot feed.

    Before 2026-09-15 the verifier blanket-trusted 'paxg' and basis-checked
    'gc_f' (±$40), so a fallback series could book a stop the traded venue
    never hit. Callers now keep the trade LIVE and record `venue_warning`
    instead, and the next spot tick decides.

    No network I/O — pure predicate on the source tag.
    """
    return data_source in CLOSE_DECISIVE_SOURCES


def _tv_spot_source(source):
    """Match the intraday venue, never the daily feed in a composite display label."""
    if not isinstance(source, str):
        return False
    primary = source.split("（M30/H1）", 1)[0].strip().lower()
    return primary in ("tv", "oanda:xauusd", "tradingview (oanda:xauusd)")


def _quote_time(stamp):
    """Require an ISO timestamp, not a date, epoch number or truncated prefix."""
    if not isinstance(stamp, str) or ":" not in stamp:
        return None
    try:
        dt = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _quote_block_reason(data, now=None):
    """Shared by the CLI and direct callers; rejected ticks cannot consume signals."""
    reason = _report_stale_reason(data, now)
    if reason:
        return reason
    source = data.get("intraday_source", data.get("data_source"))
    if not _tv_spot_source(source):
        return f"報價來源 {source!r} 未確認為 TradingView OANDA:XAUUSD"
    price = _finite_px(data.get("price"))
    if price is None or price <= 0:
        return "現價缺失或無效"
    return None


def _entry_is_spot(record):
    # Pre-pin open trades have no source. Allow those to unwind on TV only,
    # without retroactively stamping their entry as verified.
    return _tv_spot_source(record.get("entry_data_source", "tv"))


def _simulate_staged_exit(bars, entry, stop, tp1, tp2, direction, atr, seed_dt=None, data_source="tv",
                          init_state=None, exit_model=None):
    """Bar-by-bar staged exit simulation (shared by check_outcomes and --backtest).

    Returns dict with keys: closed, result, pnl_r, bars_held, tp1_hit, tp2_hit,
    and on close also close_price, verified, data_source.
    If data_source != "tv", the fill must lie inside the evaluated window's
    [min low, max high] (± slippage). That is a sanity check only — futures
    basis shifts fill and range together, so check_outcomes still requires
    a spot-vs-close verification before trusting the close.

    init_state (2026-09-08 review): resume from a persisted mid-trade state
    (tp1_hit, tp2_hit, trail_active, trail_stop, r_tp1, r_tp2, bars_held)
    when the fetched bar window no longer reaches back to seed_dt. Without
    it a truncated replay forgets TP1/BE and can close a banked winner at -1R.
    """
    is_sell = _norm_dir(direction) == "SELL"
    risk = abs(entry - stop)
    if risk <= 0:
        return {"closed": False, "result": "LIVE", "pnl_r": 0.0, "bars_held": 0}

    st = init_state or {}
    tp1_hit = bool(st.get("tp1_hit", False))
    tp2_hit = bool(st.get("tp2_hit", False))
    trail_active = bool(st.get("trail_active", False))
    trail_stop = _finite_px(st.get("trail_stop"))
    r_tp1 = float(st.get("r_tp1") or 0.0)
    r_tp2 = float(st.get("r_tp2") or 0.0)
    bars_held = int(st.get("bars_held") or 0)
    distances = (0.0, 0.0)
    if bars_held:
        # A pre-upgrade truncated replay has no evidence of the earlier path.
        prior = (_finite_px(st.get("mfe")), _finite_px(st.get("mae")))
        distances = prior if all(v is not None and v >= 0 for v in prior) else None
    # 2026-09-01 momentum-hold exit (mentor 129-trade): after TP1, remaining
    # 2/3 rides a trailing stop instead of fixed TP2, and the effective stop
    # moves to breakeven so a late reversal can never turn the trade into a
    # full loss. EXIT_MODEL=fixed-tp2 (or MOMENTUM_HOLD_EXIT=0) restores the
    # fixed-TP2 behaviour; EXIT_MODEL=hybrid keeps the BE/trail tail AND the
    # fixed TP2 (1/3 at TP1, 1/3 at TP2, last 1/3 on the trail).
    #
    # 2026-10-10 review: pin the model to the TRADE, not the tick. Reading the
    # environment on every call meant flipping MOMENTUM_HOLD_EXIT retroactively
    # rewrote the outcome of an ALREADY-OPEN position — the same trade could
    # report -0.34R in one tick and +2R in the next with no record saying which
    # model produced either. `exit_model` (persisted at seed, restored with
    # `sim_state`) wins over the environment; only a brand-new trade with no
    # pinned value reads the env.
    if exit_model is None:
        exit_model = st.get("exit_model")
    # 2026-10-10 外審 follow-up: last resort is the MODULE constant (captured at
    # import), not a fresh env read. Re-reading the env here meant the seed /
    # backtest path (which passes the pinned value) and this legacy-sim path
    # could disagree WITHIN one process if anything mutated os.environ after
    # import — "single source of truth" wasn't actually single.
    # 2026-10-10 外審 follow-up（已知缺口，記錄唔隱藏）：呢個 pin 只覆蓋 PR 之後
    # seed 嘅單。**升級前已經開住**嘅 legacy open position 冇 `exit_model` 欄，
    # 所以佢會一路用「本 process 啟動時」嘅模型直到平倉為止 —— 即係話如果
    # 上一次 run 開倉、今次 run 之前改咗 `EXIT_MODEL`／`MOMENTUM_HOLD_EXIT`，嗰張 legacy 單仍然
    # 會喺新模型下結算。要完全封死就要喺第一次讀到時 backfill（會改動 ledger，
    # 需要用戶拍板），現階段只保證：同一 process 內、同一張單嘅結局唔會中途改變。
    momentum_hold, hybrid = _pinned_exit_flags(exit_model)
    retire_tp2 = momentum_hold and not hybrid
    exit_pin = _exit_model_pin(momentum_hold, hybrid)
    traded_max_high = None
    traded_min_low = None
    last_bar_dt = None

    def _guard_close(close_px):
        if data_source == "tv":
            return True
        if traded_max_high is None or traded_min_low is None:
            return False
        px = _finite_px(close_px)
        if px is None:
            return False
        lo = traded_min_low - SLIPPAGE_TICKS
        hi = traded_max_high + SLIPPAGE_TICKS
        return lo <= px <= hi

    for _, row in bars.iterrows():
        bar_time = row.get('datetime')
        if bar_time is None:
            continue
        bar_dt = _parse_dt(bar_time)
        # Skip the bar containing seed_dt — it is incomplete and its full
        # high/low/close would introduce look-ahead bias. Start from the next bar.
        if seed_dt is not None and bar_dt is not None and bar_dt <= seed_dt:
            continue

        high = _finite_px(row.get('high'))
        low = _finite_px(row.get('low'))
        close_px = _finite_px(row.get('close'))
        # raw_open feeds the gap-aware fills (None when the feed has no open);
        # bar_open is only a neutral proxy for the intrabar-ordering distances.
        # Never pass the proxy into _exit_fill — a fake "open == entry" drags
        # gap fills back outside the traded range (2026-09-12 review).
        raw_open = _finite_px(row.get('open'))
        bar_open = raw_open if raw_open is not None else entry
        if high is None or low is None or close_px is None or high < low:
            continue

        bars_held += 1
        last_bar_dt = bar_dt
        traded_max_high = high if traded_max_high is None else max(traded_max_high, high)
        traded_min_low = low if traded_min_low is None else min(traded_min_low, low)
        eff_stop = _effective_stop(stop, trail_stop, trail_active, is_sell)
        # 2026-10-03 ext-review (GLM+deepseek): freeze the PRE-TP trail state
        # for exit-reason labelling. The TP1 block below may arm the BE tail
        # mid-bar; labelling a same-bar post-TP stop exit "Trail" would lie —
        # the fill is at the pre-TP stop, the tail only acts next bar.
        trail_exit_prebar = trail_active and trail_stop is not None

        tp_levels = [(tp1_hit, tp1)]
        if not (retire_tp2 and tp1_hit):
            tp_levels.append((tp2_hit, tp2))
        if is_sell:
            stop_in = high >= eff_stop
            tp_dists = [abs(lvl - bar_open) for hit, lvl in tp_levels
                        if not hit and lvl > 0 and low <= lvl]
        else:
            stop_in = low <= eff_stop
            tp_dists = [abs(lvl - bar_open) for hit, lvl in tp_levels
                        if not hit and lvl > 0 and high >= lvl]
        stop_first = bool(stop_in and (not tp_dists or abs(eff_stop - bar_open) <= min(tp_dists)))
        tp1_in = not tp1_hit and tp1 > 0 and (low <= tp1 if is_sell else high >= tp1)
        distances = update_excursions(
            distances, entry, is_sell, high, low, bar_open=raw_open,
            stop_hit=eff_stop if stop_in else None,
            tp_first=tp1 if tp1_in and not stop_first else None)

        if stop_in and stop_first:
            fill = _exit_fill(eff_stop, raw_open, is_sell, is_stop=True,
                              bar_low=low, bar_high=high)
            r_exit = (entry - fill) / risk if is_sell else (fill - entry) / risk
            portions_open = 3 - (1 if tp1_hit else 0) - (1 if tp2_hit else 0)
            total_r = r_tp1 + r_tp2 + r_exit * portions_open / 3.0
            trail_exit = trail_active and trail_stop is not None
            verified = _guard_close(fill)
            return {
                **excursion_fields(distances, risk),
                "closed": True,
                "result": "Trail" if trail_exit else "SL",
                "pnl_r": round(total_r, 2),
                "bars_held": bars_held,
                "exit_model": exit_pin,
                "close_price": quote_price(fill),
                "tp1_hit": tp1_hit,
                "tp2_hit": tp2_hit,
                "verified": verified,
                "data_source": data_source,
                # 2026-09-18 review: WHICH bar decided. `closed_time` is wall
                # clock, so a close booked after a feed outage (sim replays the
                # missed bars from `last_bar_time`) looked identical to a live
                # one — and the 09-14-01 phantom stop was only ever caught by
                # comparing bar time against seed time. Keep that comparison
                # possible in the record itself.
                "close_bar_time": (last_bar_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
                                   if last_bar_dt is not None else None),
            }

        if tp1_in:
            tp1_hit = True
            fill = _exit_fill(tp1, raw_open, is_sell, is_stop=False,
                              bar_low=low, bar_high=high)
            r_tp1 = ((entry - fill) / risk if is_sell else (fill - entry) / risk) / 3.0
            # Momentum-hold: arm breakeven stop for the tail right after TP1;
            # the later trail block may tighten it further as profit grows.
            # BE is offset by SLIPPAGE_TICKS so the simulated fill lands on
            # entry exactly when price trades through it (a stop *at* entry
            # fills at entry∓slippage = loss). A bar that GAPS through BE
            # fills at open∓slippage instead — a small realised loss, which
            # is the honest outcome.
            if momentum_hold:
                trail_active = True
                floor = entry_fill(entry, "SELL" if is_sell else "BUY")
                trail_stop = tighten_stop(stop, trail_stop, floor, is_sell=is_sell)

        # Momentum-hold: fixed TP2 retired once TP1 arms the BE/trail tail;
        # the tail exits via trail (or timeout) so winners can run. Hybrid
        # keeps TP2 live on top of the same tail.
        if not tp2_hit and not (retire_tp2 and tp1_hit) and tp2 > 0 and not stop_in and ((is_sell and low <= tp2) or (not is_sell and high >= tp2)):
            tp2_hit = True
            fill = _exit_fill(tp2, raw_open, is_sell, is_stop=False,
                              bar_low=low, bar_high=high)
            r_tp2 = ((entry - fill) / risk if is_sell else (fill - entry) / risk) / 3.0

        # ── Same-bar stop when it was not the nearer level (HIGH1) ──
        # The first check already closed the bar when the pre-TP stop was
        # nearer than any TP. This one covers the rest: the stop traded, but
        # a nearer TP was refused because the stop is also inside the bar
        # (legacy TP2) or no TP filled at all. Gating on `tp_hit_this_bar`
        # left that trade LIVE while the backtest booked the stop.
        # Still the PRE-TP stop. A BE tail armed by this bar's TP1 takes
        # effect next bar — OHLC cannot order that wick after TP1.
        if stop_in:
            fill = _exit_fill(eff_stop, raw_open, is_sell, is_stop=True,
                              bar_low=low, bar_high=high)
            r_exit = (entry - fill) / risk if is_sell else (fill - entry) / risk
            portions_open = 3 - (1 if tp1_hit else 0) - (1 if tp2_hit else 0)
            total_r = r_tp1 + r_tp2 + r_exit * portions_open / 3.0
            # Label from PRE-TP trail state (see freeze above): the fill
            # is at the pre-TP stop even when TP1 just armed the BE tail.
            trail_exit = trail_exit_prebar
            verified = _guard_close(fill)
            return {
                **excursion_fields(distances, risk),
                "closed": True,
                "result": "Trail" if trail_exit else "SL",
                "pnl_r": round(total_r, 2),
                "bars_held": bars_held,
                "exit_model": exit_pin,
                "close_price": quote_price(fill),
                "tp1_hit": tp1_hit,
                "tp2_hit": tp2_hit,
                "verified": verified,
                "data_source": data_source,
                "close_bar_time": (last_bar_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
                                   if last_bar_dt is not None else None),
            }

        if bars_held >= MAX_BARS_HELD:
            fill = close_px + SLIPPAGE_TICKS if is_sell else close_px - SLIPPAGE_TICKS
            r_exit = (entry - fill) / risk if is_sell else (fill - entry) / risk
            portions_open = 3 - (1 if tp1_hit else 0) - (1 if tp2_hit else 0)
            total_r = r_tp1 + r_tp2 + r_exit * portions_open / 3.0
            verified = _guard_close(fill)
            return {
                **excursion_fields(distances, risk),
                "closed": True,
                "result": f"Timeout ({MAX_BARS_HELD} bars)",
                "pnl_r": round(total_r, 2),
                "bars_held": bars_held,
                "exit_model": exit_pin,
                "close_price": quote_price(fill),
                "tp1_hit": tp1_hit,
                "tp2_hit": tp2_hit,
                "verified": verified,
                "data_source": data_source,
                "close_bar_time": (last_bar_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
                                   if last_bar_dt is not None else None),
            }

        # ── Update trailing stop AFTER all exit checks for this bar ──
        # The new trail can only take effect from the NEXT bar, avoiding
        # look-ahead bias (using bar close to set a stop that triggers
        # within the same bar).
        profit = (entry - close_px) if is_sell else (close_px - entry)
        # Momentum-hold: once the BE tail is armed (TP1 hit), the trail updates
        # from the next bar without waiting for the legacy TRAIL_PROFIT_ATR
        # profit threshold or a TP2 hit (TP2 no longer fires).
        # 2026-09-28: 門檻同距離以前係寫死嘅 2.0 / 1.5 → 兩個 env 變數完全冇效。
        if (tp2_hit or profit >= TRAIL_PROFIT_ATR * atr
                or (momentum_hold and tp1_hit)):
            new_trail = close_px + TRAIL_STOP_ATR * atr if is_sell else close_px - TRAIL_STOP_ATR * atr
            trail_stop = tighten_stop(stop, trail_stop, new_trail, is_sell=is_sell)
            trail_active = True

    return {
        **excursion_fields(distances if bars_held else None, risk),
        "closed": False,
        "result": "LIVE",
        "pnl_r": 0.0,
        "bars_held": bars_held,
        "exit_model": exit_pin,
        "tp1_hit": tp1_hit,
        "tp2_hit": tp2_hit,
        "trail_active": trail_active,
        # Checkpoint state is input to the next bar, not a display value.
        "trail_stop": trail_stop,
        "r_tp1": r_tp1,
        "r_tp2": r_tp2,
        "last_bar_time": last_bar_dt.strftime('%Y-%m-%dT%H:%M:%SZ') if last_bar_dt is not None else None,
    }


def load_log():
    if os.path.exists(LOG_PATH):
        with open(LOG_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"trades": [], "history": []}


def save_log(log):
    """Atomic, uniquely-temporary write followed by replace."""
    parent = os.path.dirname(LOG_PATH) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".paper_trade_log.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding="utf-8") as f:
            json.dump(log, f, indent=2, ensure_ascii=False, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, LOG_PATH)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# ═══════════════════════════════════════════════════════════
# Rebound-confirmation Martingale paper sim (2026-09-03)
# S3 signal (15m: bullish bar + close>SMA10 + close>prev-3-bar high).
# ⚠️ Historical study had look-ahead bias (entry before signal confirm);
# honest protocol: ~47% win rate ≈ baseline — NO historical edge.
# This sim collects LIVE honest data (analyzes after bar close, enters at
# then-current price). New positions use 0.01 lot by default. Only an explicit
# MART_FIXED_LOT=0 re-enables the old 0.01 → 0.02 → 0.04 experiment.
# Independent state file — never touches the main paper_trade_log.
# Informational only: no push gate impact.
# ═══════════════════════════════════════════════════════════
MARTINGALE_PATH = os.path.expanduser(
    os.environ.get("XAUUSD_PAPER_MARTINGALE") or "~/.hermes/reports/paper_martingale.json"
)
MART_LOT0 = 0.01
MART_FIXED_LOT = os.environ.get("MART_FIXED_LOT") != "0"
if os.environ.get("MART_FIXED_LOT") not in (None, "", "0", "1"):
    print("⚠️ [S3] MART_FIXED_LOT 只接受 0 或 1，使用固定 0.01 lot", file=sys.stderr)
MART_MAX_LEVEL = 3
MART_HOLD_MINUTES = 10        # snapshot close at ~10 min hold
# 2026-09-08 review: round-trip cost per oz (spread + slippage). XAUUSD retail
# spread is ~$0.20-0.40; the honest replay showed spread alone flips the 60-day
# result from +$107 to -$290, so a sim that ignores it cannot validate an edge.
MART_COST_PER_OZ = _env_float("MART_COST_PER_OZ", 0.30, "馬丁", allow_zero=True)
# Equity floor: stop opening new positions once equity falls through this.
# 2026-12-07: 105 trades showed the signal itself is negative-expectancy
# (flat-to-base-lot still -$80), so the doubling is not the cause. The floor
# caps further loss while keeping the observation book; closes still happen.
# Set MART_EQUITY_FLOOR="" to disable.
def _mart_equity_floor():
    raw = os.environ.get("MART_EQUITY_FLOOR", "-150")
    if raw is None or raw.strip() == "":
        return None
    try:
        v = float(raw)
    except ValueError:
        print(f"⚠️ [馬丁] MART_EQUITY_FLOOR={raw!r} 唔係數字 — 用 -150")
        return -150.0
    return v if v < 0 else None
# True 3-level martingale: after a loss at the top level, reset to level 0
# (the streak counter keeps running for stats). Previously the sim stayed at
# 0.04 indefinitely — a 10-loss streak meant 8 trades at 4× size.
MART_RESET_AFTER_MAX = True

# 2026-09-18 (option B): S3 is long-only and completely independent of the
# main-strategy trend gate, so it opened even while every main setup was
# counter-trend. The ungated live ledger showed the base level roughly flat and
# both doubling levels solidly negative, i.e. the doubling only ever scaled into
# tape the main strategy's trend read opposed — see the PR for the per-level
# numbers rather than freezing P&L figures in a comment.
# The martingale may now only OPEN while the main strategy shows an ALIGNED
# setup in the same direction; closing is never gated. This aligns ONE dimension
# (D1/H1 trend direction) — see _martingale_aligned() for what it does NOT cover.
# MART_ALIGNED_OFF=1 restores this gate's old always-on behaviour without a
# revert — but it does NOT restore pre-option-B sizing: the dormancy rule below
# (MART_STALE_LEVEL_HOURS) is independent and keeps applying, so an incident
# responder flipping this switch must not expect byte-identical legacy behaviour.
MART_REQUIRE_ALIGNED = os.environ.get("MART_ALIGNED_OFF") != "1"

# 2026-09-18 (deployment hazard): while the gate blocks, `level` — and the loss
# streak itself — simply freeze, because a blocked signal is not a loss. Held
# long enough, the FIRST aligned tape after the drought would open at the frozen
# level (up to 4× size) to recover that streak.
#
# WHY a time limit at all: a martingale progression is only defined over
# CONSECUTIVE attempts. A gap long enough that the next signal is no longer part
# of the same sequence breaks that premise, so the progression restarts. (The
# earlier draft justified this as "a different market regime" — that reasoning is
# wrong and load-bearing: the S3 signal keeps firing through a gate drought in
# the SAME regime; it is the consecutiveness that lapses, not the regime.)
#
# MEASURED, not chosen for taste. 53 live trades over 5 trading days, gap defined
# as open→open and conditioned on the previous trade being a LOSS (the only state
# in which this rule can bind): n=26, median 1.12h, **largest 11.75h**; every gap
# above 8h is the structural overnight break (trading day ends ~22:20 HKT,
# restarts ~08:15 HKT). 14h clears the largest by 2.25h (19.1%).
#
# The rule deliberately measures from the last OPEN, not the last close, so it is
# directly comparable with the open→open distribution above — measuring
# close→now would read ~10 min (one MART_HOLD_MINUTES) LOWER than the calibrated
# quantity and quietly loosen the rule by a hold time.
#
# KNOWN LIMITS of this calibration (recorded so the next reader does not
# over-trust it):
#   - The sample is the UNGATED cadence. Under the gate, gaps are dominated by
#     blocked droughts, so "will not fire in normal operation" is NOT proven for
#     the deployed shape — only that it did not fire in 5 days of history.
#   - 5 trading days contain no weekend, so the intended weekend behaviour
#     (~58h gaps) has never been replayed. Holiday early closes could also create
#     benign gaps above the threshold.
#   - The sample is small (26 binding observations). Re-run the replay as the
#     ledger grows.
# All of those make a false fire MORE likely, and a false fire SHRINKS size, so
# the uncertainty is on the safe side.
# 0 disables the rule entirely (hence allow_zero=True below).
MART_STALE_LEVEL_HOURS = _env_float("MART_STALE_LEVEL_HOURS", 14, "馬丁", allow_zero=True)



def _martingale_aligned(setups, side="BUY"):
    """True when the main strategy has an ALIGNED setup in `side`'s direction.

    ALIGNED is analyze_v3's classification of the D1/H1 trend *direction* (both
    with the side, or daily NEUTRAL with a supportive H1). It is deliberately
    ONLY that dimension — it is NOT the full cron_push_eligible gate, which
    additionally requires kline_confirmed, quality OK/GOOD, not a danger hour,
    not post-spike, TP+SL present and a priority cap. So a setup can be ALIGNED
    and still be unpushable; this gate promises "the main strategy's trend read
    no longer opposes this side", not "the main strategy would trade now".
    A missing/empty setups list is not alignment: no main signal → no martingale.
    """
    for s in (setups or []):
        if _norm_dir(s.get("direction")) != side:
            continue
        if s.get("counter_trend_severity") == "ALIGNED":
            return True
    return False


# Shadow (counterfactual) book for signals option B blocks: without it there is
# no way to tell whether the gate filters losers or winners, and a gated ledger
# only ever shows the survivors.
MART_SHADOW_LOT = MART_LOT0


def _readable_setups(data):
    """Whether the payload carries a USABLE setups list.

    A missing key, an explicit None, or a non-list value are all upstream
    failures — not 'the main strategy is counter-trend'. Conflating the two is
    how a broken analyzer silently turns into a dead engine.
    """
    return isinstance((data or {}).get("setups", None), list)


def _new_quote_path(at):
    return {"last_time": at.isoformat(), "samples": 0, "mfe_usd": 0.0, "mae_usd": 0.0}


def _sample_quote_path(position, price, at):
    """S3 has no stop or intrabar path. Record only distinct observed spot marks."""
    path = position.get("quote_path")
    if path is None:
        return  # don't reconstruct a legacy position from its close alone
    # Optional measurements must never prevent the underlying trade from closing.
    if not isinstance(path, dict):
        position["quote_path"] = None
        return
    previous = _quote_time(path.get("last_time"))
    samples = path.get("samples")
    mfe, mae = _finite_px(path.get("mfe_usd")), _finite_px(path.get("mae_usd"))
    entry, lot = _finite_px(position.get("entry")), _finite_px(position.get("lot"))
    if (previous is None or type(samples) is not int or samples < 0
            or mfe is None or mae is None or min(mfe, mae) < 0
            or entry is None or lot is None or min(entry, lot) <= 0):
        position["quote_path"] = None
        return
    if at <= previous:
        return
    move = (price - entry) * lot * CONTRACT_MULTIPLIER
    if not math.isfinite(move):
        position["quote_path"] = None
        return
    path.update(last_time=at.isoformat(), samples=samples + 1,
                mfe_usd=max(mfe, round(move, 2)), mae_usd=max(mae, round(-move, 2)))


def _shadow_open(st, s_time, price, quote_at):
    """Record the counterfactual entry for a signal option B just blocked.

    Base size only and NO doubling. The ungated engine's level depended on
    trades that will no longer happen, so reconstructing it would be a second
    simulation with its own assumptions. This book answers exactly one question
    — were the blocked S3 signals profitable after cost at base size? — which is
    the only question the gate has to answer. MART_COST_PER_OZ applies as usual.

    One slot PER blocked signal, not per 10-minute window: S3 clusters are
    exactly where the gate bites, so sampling only the first member of a cluster
    would bias the very evidence the gate is judged on. The same signal can be
    re-evaluated while the payload is unreadable, so each signal_time is pinned
    exactly once across both books.
    """
    if price is None or s_time is None:
        return
    if not isinstance(st.get("shadow"), list):
        # Tolerate a single-dict book (the shape of the first cut of this branch).
        st["shadow"] = [st["shadow"]] if isinstance(st.get("shadow"), dict) else []
    seen = {sh.get("signal_time") for sh in st["shadow"] if isinstance(sh, dict)}
    seen |= {t.get("signal_time") for t in (st.get("shadow_trades") or [])}
    if s_time in seen:
        return
    st["shadow"].append({
        "signal_time": s_time,
        "open_time": quote_at.isoformat(),
        "quote_path": _new_quote_path(quote_at),
        "entry_data_source": "tv",
        "entry": price,
        "lot": MART_SHADOW_LOT,
    })


def _shadow_close(st, price, quote_at):
    """Close every ripe shadow entry; each keeps its own 10-minute clock.

    Returns the number closed. Malformed entries are dropped loudly rather than
    raised: this is the observation layer and must never break a real close.
    """
    if price is None:
        return 0
    book = st.get("shadow")
    if isinstance(book, dict):
        book = [book]
    if not book:
        st["shadow"] = []
        return 0
    keep, closed = [], 0
    for sh in book:
        if not _entry_is_spot(sh):
            keep.append(sh)
            continue
        _sample_quote_path(sh, price, quote_at)
        if _mart_elapsed_minutes(sh.get("open_time"), quote_at) < MART_HOLD_MINUTES:
            keep.append(sh)
            continue
        try:
            entry = float(sh["entry"])
            lot = float(sh.get("lot") or MART_SHADOW_LOT)
        except (KeyError, TypeError, ValueError):
            print(f"⚠️ [馬丁] 👻 影子倉資料壞 — 丟棄: {sh!r}")
            continue
        oz = lot * CONTRACT_MULTIPLIER
        gross = (price - entry) * oz
        cost = MART_COST_PER_OZ * oz
        pnl = gross - cost
        st["shadow_equity_usd"] = st.get("shadow_equity_usd", 0.0) + pnl
        st.setdefault("shadow_trades", []).append({
            "signal_time": sh.get("signal_time"),
            "open_time": sh.get("open_time"),
            "close_time": quote_at.isoformat(),
            "quote_path": sh.get("quote_path"),
            "entry_data_source": sh.get("entry_data_source"),
            "close_data_source": "tv",
            "entry": entry,
            "exit": price,
            "lot": lot,
            "gross_usd": round(gross, 2),
            "cost_usd": round(cost, 2),
            "pnl_usd": round(pnl, 2),
            "win": pnl > 0,
        })
        closed += 1
        print(f"[馬丁] 👻 影子（被擋信號）平倉: ${entry:.1f} → ${price:.1f} = "
              f"{'✅ +$%.2f' % pnl if pnl > 0 else '❌ -$%.2f' % -pnl}")
    st["shadow"] = keep
    return closed


def _martingale_fresh_state():
    return {
        "max_level": MART_MAX_LEVEL,
        "level": 0,
        "open": None,                 # dict: signal_time, entry, lot, level, open_time
        "last_signal_time": None,     # dedupe: only NEW signal bars open
        "trades": [],
        "equity_usd": 0.0,
        "peak_equity": 0.0,
        "max_drawdown_usd": 0.0,
        "n_wins": 0,
        "n_losses": 0,
        "cur_loss_streak": 0,
        "longest_loss_streak": 0,
        "n_blocked_unaligned": 0,     # option B: S3 signals skipped for lack of an ALIGNED main setup
        "n_blocked_no_setups": 0,     # option B: signal BARS whose payload had no usable setups list
        "last_no_setups_bar": None,   # option B: dedupe the counter above (per bar, not per tick)
        "stale_level_resets": 0,      # levels released for dormancy (not for a win)
        "last_stale_reset_at": None,
        "stale_level_no_basis": 0,    # dormancy checks that could not read a clock
        "shadow": [],                 # option B: counterfactual entries for blocked signals
        "shadow_trades": [],
        "shadow_equity_usd": 0.0,
        "created": datetime.now(timezone.utc).isoformat(),
    }


def load_martingale_state():
    if os.path.exists(MARTINGALE_PATH):
        try:
            with open(MARTINGALE_PATH, encoding="utf-8") as f:
                st = json.load(f)
            st.setdefault("max_level", MART_MAX_LEVEL)
            st.setdefault("trades", [])
            for k in ("level", "last_signal_time", "open", "equity_usd", "peak_equity",
                      "max_drawdown_usd", "n_wins", "n_losses", "cur_loss_streak",
                      "longest_loss_streak", "n_blocked_unaligned",
                      "n_blocked_no_setups", "last_no_setups_bar", "shadow",
                      "shadow_trades", "shadow_equity_usd", "stale_level_resets",
                      "last_stale_reset_at", "stale_level_no_basis"):
                st.setdefault(k, _martingale_fresh_state()[k])
            # Normalise the shadow book at the boundary so nothing downstream has
            # to care: the first cut of the option-B branch wrote a single dict,
            # and a hand-edited/older file can carry None.
            if isinstance(st.get("shadow"), dict):
                st["shadow"] = [st["shadow"]]
            elif not isinstance(st.get("shadow"), list):
                st["shadow"] = []
            return st
        except Exception as e:
            # 2026-10-19 fix: 讀壞檔唔可以靜默當「全新狀態」—— 跟住 save 會直接
            # 覆蓋真檔，53 筆交易 / level / equity 無聲消失。改為：
            #   1. 隔離（改名保留，可人手救返），2. 大聲報去 stderr，3. 才用新狀態。
            # 唔 raise 係因為呢度係 cron 路徑：一個壞檔唔應該令整個 tick 死。
            # 2026-10-19 review fix：stamp 只到秒，同一秒兩次壞檔（或檔名已存在）
            # 時 os.replace 會靜默覆蓋上一個隔離檔 → 頭一份證據消失。加 %f 微秒。
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            quarantine = f"{MARTINGALE_PATH}.corrupt-{stamp}"
            moved = None
            try:
                os.replace(MARTINGALE_PATH, quarantine)
                moved = quarantine
            except Exception:
                pass
            sys.stderr.write(
                f"[martingale] ⚠️ 狀態檔讀取失敗 → 隔離為 "
                f"{moved or '(隔離失敗，原檔保留)'}：{type(e).__name__}: {e}\n")
            sys.stderr.flush()
    return _martingale_fresh_state()


def save_martingale_state(st):
    parent = os.path.dirname(MARTINGALE_PATH) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".paper_martingale.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding="utf-8") as f:
            json.dump(st, f, indent=2, ensure_ascii=False, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, MARTINGALE_PATH)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _mart_now():
    return datetime.now(timezone.utc)


def _mart_elapsed_minutes(open_time_iso, now):
    try:
        t = datetime.fromisoformat(str(open_time_iso))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (now - t).total_seconds() / 60.0
    except Exception:
        return MART_HOLD_MINUTES + 1  # unparseable → treat as ripe


def _mart_last_trade_stamp(st, field):
    """Parse `field` from the most recent finished trade (aware-UTC or None).

    Named `_mart_` on purpose: the module already has `_last_close_dt(log)` for
    the main ledger, whose dicts are shaped differently (`history` vs `trades`).
    `_parse_dt` guarantees a tz-aware UTC datetime or None, so the result is
    always safe to subtract from `now`.
    """
    trades = st.get("trades") or []
    if not trades:
        return None
    last = trades[-1]
    if not isinstance(last, dict):
        return None
    return _parse_dt(last.get(field))


def _maybe_stale_level_reset(st, now):
    """Drop a frozen level once the streak has been dormant too long.

    Called AFTER the close step and BEFORE the open step, so the decision uses
    the freshest knowledge and the lot size is computed from the released level.
    Returns True when a reset happened. Only `level` moves — the loss counters
    stay a raw record of consecutive losses.

    The clock is the last trade's OPEN, with the close as a fallback, because:
      - open→open is the quantity MART_STALE_LEVEL_HOURS was calibrated on, so
        the threshold compares like with like;
      - a position that closes THIS tick normally refreshes the streak (its open
        is ~MART_HOLD_MINUTES old), so there is no need to special-case it;
      - but if that very trade was OPENED before the threshold — the restart
        after an outage, where the close is fresh while the streak it completes
        is ancient — reading the open still releases it. Reading the close alone
        would miss exactly that path.
    """
    if MART_STALE_LEVEL_HOURS <= 0:
        return False
    if st.get("level", 0) == 0:
        return False

    if st.get("open") is not None:
        # A live position is not dormancy: `open["level"]` still refers to this
        # level, so re-basing it mid-flight would desync the position from the
        # progression. Refuse.
        #
        # 2026-09-18 review: a "held far past MART_HOLD_MINUTES" warning used to
        # sit here. It was unreachable through this cycle, so it was removed
        # rather than kept as decoration — proven by construction, not by
        # reading: step 1 closes any position whose hold >= MART_HOLD_MINUTES,
        # and when it cannot (price is None) it returns BEFORE 1b runs. So a
        # live position at 1b always has hold < MART_HOLD_MINUTES. If that
        # invariant ever breaks, step 1 is what needs fixing; a warning here
        # would only have misdiagnosed it as a stale-level problem (and a
        # position stuck live is already reported by step 1 itself).
        return False

    try:
        stamp = _mart_last_trade_stamp(st, "open_time")
        basis = "open_time"
        if stamp is None:
            stamp = _mart_last_trade_stamp(st, "close_time")
            basis = "close_time"
        # The subtraction belongs INSIDE the guard. `_parse_dt` and `_mart_now`
        # are both meant to be tz-aware UTC so this cannot raise today — but an
        # exception escaping this function kills the whole cycle (no close, no
        # open), and a future edit making `_mart_now` naive would raise
        # TypeError precisely here. `_mart_elapsed_minutes` guards the same
        # subtraction for the same reason.
        hours = None if stamp is None else (now - stamp).total_seconds() / 3600.0
    except Exception as e:                       # never let the check halt trading
        print(f"⚠️ [馬丁] 閒置檢查讀唔到時間 ({e!r}) — 今 tick 唔重設")
        st["stale_level_no_basis"] = st.get("stale_level_no_basis", 0) + 1
        return False

    if stamp is None or hours is None:
        # Without a usable timestamp the hazard this rule exists to close
        # silently returns, so say so instead of failing quiet.
        st["stale_level_no_basis"] = st.get("stale_level_no_basis", 0) + 1
        print(f"⚠️ [馬丁] 級{st['level']+1} 但冇可用嘅交易時間 — 唔重設"
              f"（乾旱後 4× 追舊 streak 嘅 hazard 可能仍在）")
        return False

    if hours < MART_STALE_LEVEL_HOURS:
        return False
    print(f"[馬丁] 🕰 級{st['level']+1} 對上一次交易開倉已 {hours:.1f}h（{basis}）"
          f"> {MART_STALE_LEVEL_HOURS:g}h — 重設返級1（加碼序列已中斷）")
    st["level"] = 0
    st["stale_level_resets"] = st.get("stale_level_resets", 0) + 1
    st["last_stale_reset_at"] = now.isoformat()
    return True


def run_martingale_cycle(data):
    """Open a new S3 signal at the tick quote, settle after at least 10 minutes."""
    sig = (data or {}).get("rebound_martingale")
    if not isinstance(sig, dict):
        sig = {}
    # S3 (detect_rebound_signal) is LONG-only today — it needs a bullish M15 bar —
    # and analyze_v3 does not emit a direction for it. Prefer an explicit
    # `direction` if one ever appears there, else assume BUY; document rather
    # than silently hard-code, so adding a SELL variant cannot pass unnoticed.
    sig_side = _norm_dir(sig.get("direction")) or "BUY"
    st = load_martingale_state()
    now = _mart_now()

    if not sig.get("signal") and st.get("open") is None and not st.get("shadow"):
        # Nothing to do — silent (keeps cron output quiet)
        return st

    blocked = _quote_block_reason(data, now)
    if blocked:
        print(f"⏸️ [馬丁] {blocked} — 保留持倉、級別及信號")
        return st
    price = float(data["price"])
    # A cron retry of one snapshot cannot mature a ten-minute position.
    quote_at = _quote_time(data["generated_at"])

    # ---- 0. Counterfactual book: close ripe shadow entries ----
    # Runs before the payload guard below so a broken analyzer payload can never
    # strand a shadow position, and is wrapped because this is the OBSERVATION
    # layer: it must never be able to stop a real close.
    try:
        _shadow_close(st, price, quote_at)
    except Exception as e:                                    # noqa: BLE001
        print(f"⚠️ [馬丁] 👻 影子倉平倉出錯（唔影響真倉）: {e!r}")

    # ---- 1. Close ripe position, even if the signal payload is missing ----
    if st.get("open"):
        op = st["open"]
        if not _entry_is_spot(op):
            print("⏸️ [馬丁] 開倉來源與現貨唔一致，暫停結算，請核對帳簿")
            save_martingale_state(st)
            return st
        _sample_quote_path(op, price, quote_at)
        if _mart_elapsed_minutes(op.get("open_time"), quote_at) >= MART_HOLD_MINUTES:
            exit_px = price
            entry_px = float(op["entry"])
            lot = float(op["lot"])
            oz = lot * CONTRACT_MULTIPLIER
            gross = (exit_px - entry_px) * oz
            cost = MART_COST_PER_OZ * oz
            pnl = gross - cost
            win = pnl > 0
            st["equity_usd"] += pnl
            st["peak_equity"] = max(st["peak_equity"], st["equity_usd"])
            st["max_drawdown_usd"] = min(st["max_drawdown_usd"],
                                         st["equity_usd"] - st["peak_equity"])
            if win:
                st["n_wins"] += 1
                st["cur_loss_streak"] = 0
                st["level"] = 0
            else:
                st["n_losses"] += 1
                st["cur_loss_streak"] += 1
                st["longest_loss_streak"] = max(st["longest_loss_streak"],
                                                st["cur_loss_streak"])
                if (MART_FIXED_LOT or op.get("sizing") == "fixed" or
                        (MART_RESET_AFTER_MAX and st["level"] >= st["max_level"] - 1)):
                    st["level"] = 0
                else:
                    st["level"] = min(st["level"] + 1, st["max_level"] - 1)
            st["trades"].append({
                "signal_time": op.get("signal_time"),
                "open_time": op.get("open_time"),
                "close_time": quote_at.isoformat(),
                "quote_path": op.get("quote_path"),
                "entry_session": op.get("entry_session"),
                "market_regime": op.get("market_regime"),
                "entry_data_source": op.get("entry_data_source"),
                "close_data_source": "tv",
                "sizing": op.get("sizing", "progression"),
                "entry": entry_px,
                "signal_close": op.get("signal_close"),
                "exit": exit_px,
                "lot": lot,
                "level": op.get("level"),
                "gross_usd": round(gross, 2),
                "cost_usd": round(cost, 2),
                "pnl_usd": round(pnl, 2),
                "win": win,
            })
            print(f"[馬丁] 平倉 級{op.get('level')+1} (lot {lot:.2f}): "
                  f"${entry_px:.1f} → ${exit_px:.1f} = {'✅ +$%.2f' % pnl if win else '❌ -$%.2f' % -pnl}")
            st["open"] = None

    # ---- 1b. Release a frozen level before sizing the next position ----
    # Runs after the close step (so a position that just closed counts as fresh)
    # and before the open step (so the lot size uses the released level).
    if MART_FIXED_LOT and st["open"] is None:
        st["level"] = 0  # a saved escalation must not size the first fixed trade
    else:
        _maybe_stale_level_reset(st, now)

    # ---- 2. Open on new S3 signal ----
    # 2026-09-08 review: fill at the LIVE price at this cron tick, not at the
    # signal bar's close. The bar closed up to ~10 min before this tick, so
    # filling at its close is look-ahead — the same bias the honest protocol
    # removed from the historical study. `signal_close` is kept for reference.
    if st.get("open") is None:
        s_on = sig.get("signal") is True
        s_time = sig.get("bar_time")
        s_close = _finite_px(sig.get("entry"))
        if s_on and s_time and s_time != st.get("last_signal_time"):
            # Retry only for missing data, never for a decision: a gate
            # rejection is a decision, and re-deciding it on a later tick would
            # evaluate alignment at an arbitrary time and drift the entry price
            # further from the bar (the 09-08 fix above already accepts a stale
            # *price*, but that is a fill convention, not a licence to re-judge
            # a bar until the answer is convenient).
            signal_at = _quote_time(sig.get("bar_time_utc"))
            if not _tv_spot_source(data.get("m15_source")):
                print("⏸️ [馬丁] M15 信號唔係同一現貨來源，唔開倉")
            elif ("bar_time_utc" in sig or "price_bar_time" in data) and (
                    signal_at is None or not timedelta(minutes=15) <= quote_at - signal_at < timedelta(minutes=30)):
                # Price and signal are independent feeds. A fresh M30 quote
                # can settle an S3 position, but cannot refresh an old signal.
                print("⏸️ [馬丁] M15 信號唔係最近已收市嘅 bar，唔開倉")
            elif MART_REQUIRE_ALIGNED and not _readable_setups(data):
                # Missing/None/ill-typed producer payload = upstream failure, NOT
                # a policy decision: do not consume the bar, so a transient
                # analyzer hiccup cannot permanently kill a real signal. Counted
                # and shadowed per BAR (not per tick) — the ungated engine would
                # have opened this bar, so it belongs in the evidence too.
                if st.get("last_no_setups_bar") != s_time:
                    st["last_no_setups_bar"] = s_time
                    st["n_blocked_no_setups"] = st.get("n_blocked_no_setups", 0) + 1
                    _shadow_open(st, s_time, price, quote_at)
                print("⚠️ [馬丁] 報告無可用 setups 欄位 — 無法判斷對齊, 唔開倉 (bar 保留待重試)")
            elif MART_REQUIRE_ALIGNED and not _martingale_aligned(
                    (data or {}).get("setups"), side=sig_side):
                st["last_signal_time"] = s_time      # consumed → one evaluation per bar
                st["n_blocked_unaligned"] = st.get("n_blocked_unaligned", 0) + 1
                print("[馬丁] ⏭ S3 信號但主策略無 ALIGNED 同向 setup — 唔開倉 "
                      "(option B 2026-09-18；MART_ALIGNED_OFF=1 可關)")
                _shadow_open(st, s_time, price, quote_at)
            else:
                floor = _mart_equity_floor()
                if floor is not None and st.get("equity_usd", 0.0) <= floor:
                    st["last_signal_time"] = s_time
                    st["n_blocked_equity_floor"] = st.get("n_blocked_equity_floor", 0) + 1
                    print(f"[馬丁] 🛑 equity ${st['equity_usd']:+.2f} ≤ 上限 ${floor:.0f} — 唔開新倉")
                    _shadow_open(st, s_time, price, quote_at)
                else:
                    level = st.get("level", 0)
                    lot = MART_LOT0 * 2 ** level
                    st["open"] = {
                        "signal_time": s_time,
                        "open_time": quote_at.isoformat(),
                        "quote_path": _new_quote_path(quote_at),
                        "entry_session": entry_session(quote_at),
                        "market_regime": data.get("market_regime", UNKNOWN),
                        "entry_data_source": "tv",
                        "sizing": "fixed" if MART_FIXED_LOT else "progression",
                        "entry": price,
                        "signal_close": s_close,
                        "lot": lot,
                        "level": level,
                    }
                    st["last_signal_time"] = s_time
                    ref = f" (bar close ${s_close:.1f})" if s_close is not None else ""
                    print(f"[馬丁] 🎯 S3 反彈確認 → 現價 ${price:.1f}{ref} 開 級{level+1} (lot {lot:.2f})")

    # ---- 3. Status line ----
    n = st["n_wins"] + st["n_losses"]
    wr = f"{st['n_wins']/n:.1%}" if n else "-"
    mr = f"maxDD ${-st['max_drawdown_usd']:.2f}" if st["max_drawdown_usd"] else "maxDD $0"
    sizing = "固定 0.01 lot" if MART_FIXED_LOT else f"三級加碼 (級{st['level']+1})"
    print(f"[S3] 新倉: {sizing} | equity ${st['equity_usd']:+.2f} | {mr} | "
          f"勝率 {wr} ({st['n_wins']}/{n}) | 最長連蝕 {st['longest_loss_streak']}"
          + (f" | ⏭未對齊 {st['n_blocked_unaligned']}" if st.get("n_blocked_unaligned") else "")
          + (f" | ⚠️無 setups {st['n_blocked_no_setups']}" if st.get("n_blocked_no_setups") else "")
          + (f" | 🕰閒置重設 {st['stale_level_resets']}" if st.get("stale_level_resets") else "")
          + (f" | ⚠️閒置無基準 {st['stale_level_no_basis']}" if st.get("stale_level_no_basis") else "")
          + _shadow_status(st))

    save_martingale_state(st)
    return st


def _shadow_status(st):
    """One-line counterfactual summary (option B evidence), empty when unused."""
    tr = st.get("shadow_trades") or []
    book = st.get("shadow") or []
    if isinstance(book, dict):
        book = [book]
    eq = st.get("shadow_equity_usd") or 0.0
    if not tr and not book:
        return ""
    wins = sum(1 for t in tr if t.get("win"))
    live = f" +{len(book)} 未平" if book else ""
    return (f" | 👻被擋信號 {len(tr)} 筆 {wins}W/"
            f"{len(tr) - wins}L equity ${eq:+.2f}{live}")


def _parse_dt(val):
    """Parse assorted datetime representations → tz-aware UTC datetime (or None).

    2026-08-07 fix: bar/seed timestamps were compared as raw strings
    ('2026-08-07T14:30:00Z' vs '2026-08-07 14:30:00'), which is lexicographic,
    not chronological. All comparisons now go through this helper.
    Naive datetimes are assumed UTC (bars are normalized to UTC in _fetch_m30).
    """
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, str):
        s = val.strip()
        try:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        except ValueError:
            try:
                dt = datetime.strptime(s[:19], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                return None
    else:
        try:
            import pandas as pd
            dt = pd.Timestamp(val).to_pydatetime()
        except Exception:
            return None
    if dt != dt:  # pandas.NaT also passes isinstance(datetime)
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _daily_loss_r(log, now=None):
    """The same realized HKT close-day PnL shown in the cron status."""
    day = (now or datetime.now(HKT)).astimezone(HKT).date().isoformat()
    return realized_r_on(trusted_closes(log), day)


def _consecutive_losses(log, now=None):
    """Count consecutive losses closed on the same HKT day (anti same-day tilt).

    2026-09-03 (方案 C): 只防即日 tilt — 只數「喺同一日平倉」嘅連續虧損。
    跨日唔算（之前嘅 bug：數晒成個 history，隔咗成星期嘅舊虧損會
    永久鎖死 anti-martingale，連敗永遠斷唔到 → 死鎖）。
    2026-09-11: 日界由 UTC 改為 HKT（配合交易日定義），closed_time 本身
    仍然係 UTC ISO，所以逐條轉 HKT 先比。
    """
    today = (now or datetime.now(HKT)).astimezone(HKT).date().isoformat()
    count = 0
    for t in reversed(list(trusted_closes(log))):
        r = t.get("pnl_r", 0)
        if r < 0:
            day = _hkt_day(t.get("closed_time") or t.get("seeded_time") or "")
            if day != today:
                break
            count += 1
        else:
            break
    return count


def _best_live_floating_r(log, want_dir):
    """Best floating P&L (in R) among LIVE trades of `want_dir`; -inf if none
    has a usable floating_pnl. floating_pnl is written by check_outcomes."""
    best = float("-inf")
    for t in log.get("trades", []):
        if t.get("status") != "LIVE" or _norm_dir(t.get("direction", "")) != want_dir:
            continue
        fl = t.get("floating_pnl")
        entry = _finite_px(t.get("entry"))
        stop = _finite_px(t.get("stop_loss"))
        if fl is None or entry is None or stop is None:
            continue
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        best = max(best, float(fl) / risk)
    return best


def _live_position_directions(log):
    """Return canonical BUY/SELL of currently-LIVE positions."""
    dirs = [_norm_dir(t.get("direction", "")) for t in log.get("trades", [])
            if t.get("status") == "LIVE"]
    return [d for d in dirs if d]


def _live_same_direction_count(log, direction):
    """Count currently-LIVE positions in the same canonical direction."""
    d = _norm_dir(direction)
    return sum(1 for t in log.get("trades", [])
               if t.get("status") == "LIVE" and _norm_dir(t.get("direction")) == d)


def _consecutive_same_direction(log, direction):
    """Count consecutive same-direction trades (including LIVE), most recent first."""
    want = _norm_dir(direction)
    all_trades = sorted(
        log.get("trades", []) + log.get("history", []),
        key=lambda t: t.get("seeded_time", "") or t.get("seeded_date", ""),
        reverse=True,
    )
    count = 0
    for t in all_trades:
        if not _counts_toward_r(t):
            continue
        d = _norm_dir(t.get("direction"))
        if d == want:
            count += 1
        else:
            break
    return count


def discipline_check(log, direction, volume, sl_price, entry_price, atr, *, now=None):
    """Multi-stage discipline guard. Returns (pass: bool, reason: str)."""
    now = now or datetime.now(timezone.utc)
    # ── 1. Daily loss limit ──
    daily_r = _daily_loss_r(log, now)
    if daily_r <= -MAX_DAILY_LOSS_R:
        return False, f"🚫 Daily loss limit: {daily_r:.1f}R — no new trades"

    # ── 2. Cooldown after last close ──
    if _cooldown_active(log, now):
        last = _last_close_dt(log)
        mins = (now - last).total_seconds() / 60.0 if last else 0
        return False, f"🚫 Cooldown: {mins:.0f}min since last close (< {COOLDOWN_MINUTES}min)"

    # ── 3. Anti-stacking: opposite always blocked; same-dir capped ──
    if ANTI_STACKING:
        live_dirs = _live_position_directions(log)
        if live_dirs:
            my_dir = _norm_dir(direction)
            has_opposite = any(d != my_dir for d in live_dirs)
            same_count = sum(1 for d in live_dirs if d == my_dir)
            if has_opposite:
                return False, f"🚫 Opposite LIVE {live_dirs} — no stacking"
            if not ANTI_STACKING_OPPOSITE_ONLY and same_count >= SAME_DIR_MAX_CONCURRENT:
                return False, (
                    f"🚫 {same_count} same-direction LIVE "
                    f"(max {SAME_DIR_MAX_CONCURRENT}) — no stacking"
                )
            if not ANTI_STACKING_OPPOSITE_ONLY and same_count >= PYRAMID_FREE_TRANCHES:
                best_r = _best_live_floating_r(log, my_dir)
                if best_r < PYRAMID_MIN_R:
                    return False, (
                        f"🚫 Pyramiding: tranche #{same_count + 1} needs an existing "
                        f"{my_dir} ≥ +{PYRAMID_MIN_R:.0f}R floating (best {best_r:+.2f}R) — "
                        f"no scaling into a loser"
                    )

    # ── 4. Anti-martingale ──
    if ANTI_MARTINGALE:
        consec_loss = _consecutive_losses(log, now)
        if consec_loss >= ANTI_MART_LOSS_LIMIT and volume > 0.01:
            return False, f"🚫 Anti-martingale: {consec_loss} consecutive losses → volume capped at 0.01"

    # ── 5. SL floor ──
    if sl_price and entry_price and atr > 0:
        sl_dist = abs(entry_price - sl_price)
        if sl_dist < SL_MIN_ATR_MULT * atr:
            return False, f"🚫 SL too tight: {sl_dist:.2f} pts < {SL_MIN_ATR_MULT:.1f}×ATR ({atr:.2f})"

    # ── 6. Direction bias warning ──
    dir_count = _consecutive_same_direction(log, direction)
    if dir_count >= DIR_BIAS_LIMIT:
        return True, f"⚠️ Direction bias: {dir_count} consecutive {direction} trades — consider reversal risk"

    return True, "✅"


def _entry_shape_ok(entry, stop, price, is_sell):
    """Reject fixture-shaped / stale seeds. Returns (ok: bool, reason: str).

    2026-09-14: added after two test-fixture trades (entry 3400 vs a 4332 market)
    were written into the live ledger and sat there for a day. `price` is the
    report's spot; when it is missing only the stop-side checks apply.
    """
    try:
        entry_f = float(str(entry).replace("$", "").replace(",", "").strip())
        stop_f = float(str(stop).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return False, f"🚫 entry/stop 唔係數字 (entry={entry!r} stop={stop!r})"
    if entry_f <= 0 or stop_f <= 0:
        return False, f"🚫 entry/stop 唔係正數 (entry={entry_f:g} stop={stop_f:g})"
    if price:
        try:
            price_f = float(price)
        except (TypeError, ValueError):
            price_f = 0.0
        if price_f > 0:
            drift = abs(entry_f - price_f) / price_f
            if drift > MAX_ENTRY_DRIFT_PCT:
                return False, (
                    f"🚫 entry {entry_f:g} 離現價 {price_f:g} 有 {drift * 100:.1f}% "
                    f"(> {MAX_ENTRY_DRIFT_PCT * 100:.0f}%) — 疑似 fixture / 過期數據"
                )
    if entry_f == stop_f:
        return False, f"🚫 entry {entry_f:g} 同止損一樣"
    if is_sell and stop_f < entry_f:
        return False, f"🚫 SELL 止損 {stop_f:g} 喺 entry {entry_f:g} 下面 — 錯誤方向"
    if not is_sell and stop_f > entry_f:
        return False, f"🚫 BUY 止損 {stop_f:g} 喺 entry {entry_f:g} 上面 — 錯誤方向"
    return True, "ok"


# ═══════════════════════════════════════════════════════════
# Resting limit orders (log["pending"])
# ═══════════════════════════════════════════════════════════
# Limit modes the analyzer marks executable before the level trades
# (cron_push_eligible with an entry_price, seedable=False — see analyze_v3
# `_inject_push_metadata`). Without a resting order they could only ever fill
# when a cron tick happened to sample the level. Expiry must equal
# backtest.LIMIT_ORDER_MAX_BARS so paper and backtest model the same order.
PENDING_ORDER_MODES = ("boundary", "fib0786")
PENDING_MAX_BARS = 48
BAR_MINUTES = 30
_PENDING_ONLY_FIELDS = frozenset({"bars_waited", "last_bar_time", "last_block"})


def _is_pending_candidate(setup):
    """Executable limit setup whose level has not traded yet → rest an order."""
    return (setup.get("cron_push_eligible") is True
            and setup.get("seedable") is False
            and setup.get("entry_mode") in PENDING_ORDER_MODES
            and setup.get("entry_price") is not None)


def _existing_pending(log, key):
    """Resting order with the same signal key, if any."""
    if key is None:
        return None
    for p in log.get("pending") or []:
        if p.get("status") == "PENDING" and _trade_signal_key(p) == key:
            return p
    return None


def _next_pending_id(log, today):
    prefix = f"P{today}-"
    max_n = 0
    for p in list(log.get("pending") or []) + list(log.get("pending_history") or []):
        pid = str(p.get("pending_id") or "")
        if pid.startswith(prefix):
            try:
                max_n = max(max_n, int(pid[len(prefix):]))
            except ValueError:
                continue
    return f"{prefix}{max_n + 1:02d}"


def _resolve_pending(log, order, status, reason, now_iso, **extra):
    """Move an order out of the book into pending_history (fill-rate record)."""
    order.update({"status": status, "resolved_time": now_iso, "resolve_reason": reason}, **extra)
    log.setdefault("pending_history", []).append(order)


def _completed_bars(bars, now):
    """[(bar_dt, raw_open, high, low)] for M30 bars that have fully closed."""
    out = []
    for _, row in bars.iterrows():
        bar_dt = _parse_dt(row.get("datetime"))
        if bar_dt is None or bar_dt + timedelta(minutes=BAR_MINUTES) > now:
            continue
        high = _finite_px(row.get("high"))
        low = _finite_px(row.get("low"))
        if high is None or low is None or high < low or low <= 0:
            continue
        out.append((bar_dt, _finite_px(row.get("open")), high, low))
    return sorted(out, key=lambda b: b[0])


def _pending_fill_block(log, order, entry, stop, bar_dt, data):
    """Why a touched order may not fill on this bar, or None.

    Same rules a fresh seed faces, judged against the order's own book; the
    danger hour is the FILL bar's broker hour (that is when the trade opens).
    """
    if not _entry_is_spot(order):
        return "🚫 掛單來源與現貨唔一致"
    hour = (bar_dt.hour + _broker_offset(data)) % 24
    if hour in DANGER_HOURS:
        return f"🚫 Danger hour {hour:02d}:00 broker"
    ok, why = discipline_check(_book_view(log, _is_experimental(order)),
                               order.get("direction"), order.get("lot_size", 0.01),
                               stop, entry, order.get("atr") or 15)
    return None if ok else why


def _fill_pending(log, order, bar_dt, bar_open, high, low, data_source, now_iso, *, at_tick=False):
    """Book a touched order: LIVE from the next bar, or CLOSED when the stop also
    traded on the fill bar (touch-then-break, the backtest's conservative rule —
    only the stop is checked on the fill bar)."""
    is_sell = order.get("direction") == "SELL"
    entry = float(order["entry"])
    stop = float(order["stop_loss"])
    day = _hkt_day(_iso_z(bar_dt))
    trade = {k: v for k, v in order.items() if k not in _PENDING_ONLY_FIELDS}
    trade.update({
        "id": _next_trade_id(log, day),
        "seeded_date": day,
        # The fill bar is skipped by _simulate_staged_exit (bar <= seed time);
        # its stop was checked here.
        "seeded_time": _iso_z(bar_dt),
        "entry_session": entry_session(bar_dt),
        "status": "LIVE",
        "entry_data_source": data_source,
        "entry_fill_model": "limit_touch",
        "filled_time": now_iso,
    })
    if (high >= stop) if is_sell else (low <= stop):
        fill = _exit_fill(stop, bar_open, is_sell, is_stop=True, bar_low=low, bar_high=high)
        r = ((entry - fill) if is_sell else (fill - entry)) / abs(entry - stop)
        distances = update_excursions((0., 0.), entry, is_sell, high, low,
                                       bar_open=bar_open, stop_hit=stop, fill_bar=True)
        trade.update({
            **excursion_fields(distances, abs(entry - stop)),
            "status": "CLOSED", "result": "SL", "close_price": quote_price(fill),
            "pnl_r": round(r, 2), "bars_held": 1, "tp1_hit": False, "tp2_hit": False,
            "verified": True, "data_source": data_source,
            "close_data_source": data_source, "close_bar_time": _iso_z(bar_dt),
            "closed_time": now_iso, "close_note": "stop traded on the fill bar",
        })
        log["history"].append(trade)
        print(f"  🔴 FILL+SL: {trade['id']} {trade['direction']} {trade.get('pattern', '?')} "
              f"@ {_format_entry(entry)} stopped on the fill bar ({r:+.2f}R)")
    else:
        log["trades"].append(trade)
        print(f"  ✅ Filled: {trade['id']} {trade['direction']} {trade.get('pattern', '?')} "
              f"limit @ {_format_entry(entry)} (bar {_iso_z(bar_dt)}, order {order.get('pending_id')})")
    reason = "level touched at a report tick" if at_tick else "level traded"
    _resolve_pending(log, order, "FILLED", reason, now_iso, trade_id=trade["id"])


def _process_pending_orders(log, bars, data, data_source, now=None):
    """Fill or expire resting orders on completed M30 bars; returns (filled, expired).

    Model = backtest.process_pending_orders: BUY fills when a bar's low reaches
    the entry (SELL: high), a touched order that discipline refuses stays
    pending, and PENDING_MAX_BARS evaluated bars without a fill expire it. Bars
    still forming are skipped so the fill bar's whole range is known. The
    caller must apply the venue/clock gate first.
    """
    orders = [p for p in log.get("pending") or [] if p.get("status") == "PENDING"]
    if not orders or not _close_venue_confirmed(data_source):
        return 0, 0
    now = now or datetime.now(timezone.utc)
    now_iso = _iso_z(now)
    rows = _completed_bars(bars, now)
    first_dt = rows[0][0] if rows else None
    keep, filled, expired = [], 0, 0
    for order in orders:
        is_sell = order.get("direction") == "SELL"
        entry = _finite_px(order.get("entry"))
        stop = _finite_px(order.get("stop_loss"))
        placed = _parse_dt(order.get("placed_time"))
        if entry is None or stop is None or placed is None or entry == stop:
            _resolve_pending(log, order, "CANCELLED", "unreadable entry/stop/placed_time", now_iso)
            continue
        last = _parse_dt(order.get("last_bar_time")) or placed
        if first_dt is not None and first_dt > last + timedelta(minutes=BAR_MINUTES):
            # Bars between the last evaluated one and the window are gone: a
            # fill there can be neither confirmed nor ruled out.
            _resolve_pending(log, order, "CANCELLED",
                             f"bar window starts {_iso_z(first_dt)}, after the last "
                             f"evaluated bar {_iso_z(last)} — fill unverifiable", now_iso)
            continue
        waited = int(order.get("bars_waited") or 0)
        done = False
        for bar_dt, bar_open, high, low in rows:
            if bar_dt <= last:
                continue
            last = bar_dt
            waited += 1
            order["last_bar_time"] = _iso_z(bar_dt)
            if (high >= entry) if is_sell else (low <= entry):
                why = _pending_fill_block(log, order, entry, stop, bar_dt, data)
                if why is None:
                    order["bars_waited"] = waited
                    _fill_pending(log, order, bar_dt, bar_open, high, low, data_source, now_iso)
                    filled += 1
                    done = True
                    break
                order["last_block"] = why
            if waited >= PENDING_MAX_BARS:
                order["bars_waited"] = waited
                _resolve_pending(log, order, "EXPIRED",
                                 f"unfilled after {PENDING_MAX_BARS} bars", now_iso)
                print(f"  ⌛ Expired: {order.get('pending_id')} {order.get('direction')} "
                      f"{order.get('pattern', '?')} limit @ {entry:.2f}")
                expired += 1
                done = True
                break
        if not done:
            order["bars_waited"] = waited
            keep.append(order)
    log["pending"] = keep
    return filled, expired


def _new_entry_terms(data, setup, entry, stop):
    """Recheck new orders only. Existing orders retain the original size and model."""
    try:
        controls = EntryControls.from_env()
        if "entry_controls" in setup:
            controls = controls.restrict_with(setup["entry_controls"])
    except ValueError as exc:
        print(f"  ⛔ 新倉設定無效：{exc}")
        return None

    def trend(key, fallback):
        if key not in data:
            return setup.get(fallback)
        value = data[key]
        return value.get("trend") if isinstance(value, dict) else None

    d1, h1 = trend("daily_trend", "d1_trend"), trend("h1_trend", "h1_trend")
    plan = controls.plan(_norm_dir(setup.get("direction")), entry, stop,
                         setup.get("recommended_volume", 0.01),
                         mode=setup.get("entry_mode", "breakout"), d1=d1, h1=h1,
                         distance=setup.get("breakout_distance_atr"))
    reason = setup.get("entry_block_reason") or plan.blocked
    if reason:
        print(f"  ⏭️  Skip {setup.get('pattern', '?')} — {reason}")
        return None
    terms = {"lot_size": plan.lots, "d1_trend": d1, "h1_trend": h1}
    if controls.metadata():
        terms.update(entry_controls=controls.metadata(), planned_loss_usd=plan.planned_loss_usd)
    return terms


def seed_trades(data, setups=None):
    """Create paper trades from analyze_v3 JSON setups (only cron_push_eligible ones).

    An executable limit setup whose level has not traded yet
    (`_is_pending_candidate`) becomes a resting order in log["pending"];
    check_outcomes fills it when a later bar trades the level.
    """
    if setups is None:
        setups = [s for s in data.get("setups", []) if s.get("cron_push_eligible") is True]

    if not setups:
        print("⏳ No cron_push_eligible setups to seed")
        return False

    blocked = _quote_block_reason(data)
    if blocked:
        print(f"⛔ 唔 seed：{blocked}")
        return False
    exit_pin = _report_exit_pin(data)
    if exit_pin is None:
        return False

    if _runtime_danger_blocked(data):
        hour = _broker_hour(data)
        print(f"🚫 Danger hour {hour:02d}:00 broker — skipping seed (138-sample hard-block)")
        return False

    log = load_log()
    todays_date = _report_date(data)
    current_price = data.get("price", 0)
    atr = data.get("atr_30m", 15)

    # ── Pre-check: daily loss limit, per book (discipline_check repeats it) ──
    book_r = {b: _daily_loss_r(_book_view(log, b)) for b in {_is_experimental(s) for s in setups}}
    if all(r <= -MAX_DAILY_LOSS_R for r in book_r.values()):
        print(f"🚫 Daily loss limit reached: {min(book_r.values()):.1f}R — no new trades today")
        return False

    new_count = 0
    placed_count = 0
    skipped = 0
    for s in setups:
        seedable = _setup_is_seedable(s)
        resting = not seedable and _is_pending_candidate(s)

        # ── Skip setups that aren't seedable (waiting limit/breakout) ──
        if not resting and not seedable:
            continue

        # ── Skip if not cron_push_eligible (discipline gate) ──
        if s.get("cron_push_eligible") is not True:
            skipped += 1
            print(f"  ⏭️  Skip {s.get('pattern', '?')} — cron_push_eligible=false")
            continue
        # ── Parse entry price ──
        try:
            prices = _entry_prices(s, current_price)
            entry, stop, tp1, tp2 = prices.entry, prices.stop, prices.tp1, prices.tp2
            is_sell = _norm_dir(s.get("direction")) == "SELL"
            risk = abs(prices.risk)
            if not math.isfinite(risk) or risk <= 0:
                continue
            # Reject a stale setup if the latest report price has already
            # crossed its protective stop.
            report_price = float(current_price) if current_price else None
            shape_ok, shape_why = _entry_shape_ok(entry, stop, report_price, is_sell)
            if not shape_ok:
                skipped += 1
                print(f"  {shape_why} ({s.get('pattern', '?')}) — 拒絕 seed")
                continue
            if report_price is not None and ((is_sell and report_price >= stop) or
                                              (not is_sell and report_price <= stop)):
                skipped += 1
                print(f"  ⏭️  Skip {s.get('pattern', '?')} — current price crossed stop")
                continue
        except (IndexError, KeyError, TypeError, ValueError, AttributeError) as exc:
            skipped += 1
            print(f"  ⏭️  Skip {s.get('pattern', '?')} — invalid setup prices: {exc}")
            continue

        pattern = s.get("pattern", "?")
        my_dir = "SELL" if is_sell else "BUY"
        entry_mode = s.get("entry_mode", "breakout")
        sig_key = _signal_key(pattern, my_dir, entry_mode)

        # ── Dedup before discipline so logs name the real reason ──
        # LIVE same key any day, or CLOSED same key today → skip, keep fill.
        prev = _existing_signal(log, sig_key, todays_date)
        if prev:
            skipped += 1
            prev_status = prev.get("status", "?")
            why = "already LIVE" if prev_status == "LIVE" else "already CLOSED today"
            print(f"  ⏭️  Skip {pattern} {entry_mode} — {why} "
                  f"({prev.get('id')} @ {_format_entry(prev.get('entry'))}); keep existing fill")
            continue
        # A later quote can touch an order before a complete bar is available.
        # Fill the ORIGINAL order, not a re-priced setup with a new model/size.
        resting_order = _existing_pending(log, sig_key)
        if resting_order:
            limit = _finite_px(resting_order.get("entry"))
            sl = _finite_px(resting_order.get("stop_loss"))
            placed = _parse_dt(resting_order.get("placed_time"))
            tick = datetime.now(timezone.utc)
            if (not resting and limit is not None and sl is not None and
                    placed is not None and _quote_time(data["generated_at"]) > placed and
                    (limit <= report_price < sl if is_sell else sl < report_price <= limit) and
                    not _pending_fill_block(log, resting_order, limit, sl, tick, data)):
                log["pending"].remove(resting_order)
                _fill_pending(log, resting_order, tick, report_price, report_price, report_price,
                              "tv", _iso_z(tick), at_tick=True)
                new_count += 1
            else:
                skipped += 1
                print(f"  ⏭️  Skip {pattern} {entry_mode} — order {resting_order.get('pending_id')} "
                      f"already resting @ {_format_entry(limit)}")
            continue

        # ── Discipline guards (judged against this setup's own book) ──
        book = _book_view(log, _is_experimental(s))
        terms = _new_entry_terms(data, s, entry, stop)
        if terms is None:
            skipped += 1
            continue
        vol = terms["lot_size"]
        ok, reason = discipline_check(book, my_dir, vol, stop, entry, atr)
        if not ok:
            skipped += 1
            print(f"  {reason} ({pattern})")
            continue

        # ── Direction bias log ──
        dir_count = _consecutive_same_direction(book, my_dir)
        if dir_count >= DIR_BIAS_LIMIT:
            print(f"  ⚠️ Direction bias: {dir_count} consecutive {my_dir} — proceed with caution")

        if ANTI_STACKING:
            same_count = _live_same_direction_count(book, my_dir)
            if same_count >= 1:
                print(f"  ℹ️ Stacking: {same_count} same-direction LIVE + this = {same_count+1} (max {SAME_DIR_MAX_CONCURRENT})")

        now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        trade = {
            "direction": my_dir,
            "pattern": pattern,
            "confidence": s.get("confidence", "?"),
            "quality": s.get("quality", "?"),
            "entry": entry,
            "stop_loss": stop,
            "stop_price": stop,
            "tp1": tp1,
            "tp2": tp2,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "entry_price": entry,
            "price_decimals": 3,
            "risk_amount": risk,
            "risk_usd": stop_risk_usd(entry, stop, vol),
            "rr_tp1": prices.rr1 if "stop_price" in s else round(abs(entry - tp1) / risk, 4),
            "rr_tp1_net": prices.net_rr1 if "stop_price" in s else None,
            **terms,
            "cron_push_eligible": True,
            # 2026-09-24（外審 finding 5）: 記 provenance。seeding 刻意唔受
            # push_suppressed 影響（限價模式唔推送但要照 seed 去累積真 fill
            # 樣本），但咁樣 ledger 就混合咗兩個 population：「live 會推」同
            # 「live 永遠唔推（實驗）」。冇呢個欄位，下游分唔開 —— 任何人將
            # paper 績效讀做 would-be-live 表現，睇到嘅數字都係污染嘅（同
            # backtest 97 單事故同一種病，只係搬咗去 ledger）。
            # 紀律按呢個欄分帳（`_book_view`），報告亦分開兩軌列。
            "push_suppressed": _ledger_push_suppressed(s),
            "quality_grade": s.get("quality", "?"),
            "priority": s.get("priority", 99),
            "counter_trend_severity": s.get("counter_trend_severity", "?"),
            "time_quality": s.get("time_quality", "?"),
            # Freeze the signal's context, including for a later limit fill.
            "market_regime": s.get("market_regime") or data.get("market_regime") or UNKNOWN,
            "efficiency_20": s.get("efficiency_20", data.get("efficiency_20")),
            "breakout_distance_atr": s.get("breakout_distance_atr"),
            "entry_mode": entry_mode,
            "atr": atr,  # 2026-08-07: needed for trailing-stop simulation in check_outcomes
            # 2026-10-10 review: pin the exit model at SEED time. Without it the
            # exit was re-derived from the environment on every tick, so changing
            # MOMENTUM_HOLD_EXIT retroactively rewrote an already-open trade's
            # outcome and no record said which model produced a booked R.
            "exit_model": exit_pin,
            "entry_data_source": "tv",
            # 2026-10-10 review: make the entry-fill convention EXPLICIT instead
            # of letting the two paths diverge silently. Live seeding books the
            # setup price (what the report told the operator to enter at);
            # --backtest books the same price plus adverse slippage. Recorded so
            # nobody has to reverse-engineer which one a number came from.
            "entry_fill_model": "setup_price",
            "signal_price": float(current_price) if current_price else None,
        }
        if resting:
            order = {"pending_id": _next_pending_id(log, todays_date),
                     "placed_date": todays_date, "placed_time": now_iso,
                     "status": "PENDING", "bars_waited": 0, **trade}
            log.setdefault("pending", []).append(order)
            placed_count += 1
            print(f"  📌 Resting: {order['pending_id']} {my_dir} {pattern} limit @ {_format_entry(entry)} "
                  f"SL={_format_entry(stop)} TP1={_format_entry(tp1)} vol={vol} (expires after {PENDING_MAX_BARS} bars)")
            continue
        trade = {"id": _next_trade_id(log, todays_date), "seeded_date": todays_date,
                 "seeded_time": now_iso, "entry_session": entry_session(now_iso),
                 "status": "LIVE", **trade}
        log["trades"].append(trade)
        new_count += 1
        print(f"  ✅ Seeded: {trade['id']} {'SELL' if is_sell else 'BUY'} {s.get('pattern', '?')} "
              f"@ {_format_entry(entry)} SL={_format_entry(stop)} TP1={_format_entry(tp1)} vol={vol}")

    if new_count or placed_count:
        save_log(log)
        rest = f", {placed_count} resting order(s) placed" if placed_count else ""
        print(f"\n📝 Seeded {new_count} paper trade(s){rest}, skipped {skipped}")
    else:
        print(f"\n⏳ No new trades seeded (skipped {skipped})")

    return new_count > 0


# 2026-09-15: tvDatafeed builds its DataFrame index with
# `datetime.datetime.fromtimestamp(...)` (tvDatafeed/main.py:143) → the naive
# stamps it hands back are LOCAL time (HKT on this box), NOT UTC. Every
# consumer here compares bar times against UTC (seeded_time / now), so a raw TV
# series was shifted +8h: the exit sim walked bars from 8 hours BEFORE the
# trade existed and booked stops off pre-entry prices (09-15: 2026-09-14-01
# re-closed −1.28R on a bar that printed before the seed). Convert local → UTC
# at the source, and warn (never silently shift) if the newest bar looks stale.
_LOCAL_TZ = datetime.now().astimezone().tzinfo

# How far the newest bar may lag before the series loses the right to decide a
# close (minutes). 90min = 3 × the 30-min bar interval, i.e. a series must be
# CURRENT to decide. Same band the fetch-side warning has always used.
TV_STALE_MINUTES = 90


def _series_lag_minutes(bars):
    """Minutes the newest bar lags now, or None when that cannot be read.

    Alignment is the whole point: this module compares bar times against UTC
    (`seeded_time` / now), so a series whose clock is wrong describes a market
    the trade was never taken in. A lag that cannot be MEASURED is therefore
    not "probably fine" — callers must treat None as unverifiable.
    """
    if bars is None or getattr(bars, "empty", True):
        return None
    try:
        newest = bars["datetime"].max()
    except (KeyError, AttributeError, TypeError):
        return None
    if newest is None:
        return None
    try:
        if getattr(newest, "tzinfo", None) is not None:
            newest = newest.tz_convert("UTC").tz_localize(None)
        lag = (datetime.now(timezone.utc).replace(tzinfo=None)
               - newest).total_seconds() / 60.0
    except (TypeError, ValueError, AttributeError):
        # AttributeError is NOT theoretical: an `object`-dtype datetime column
        # hands back a stdlib datetime, which has `tzinfo` but no `.tz_convert`,
        # and a `Timedelta` value makes the subtraction return a datetime whose
        # `.total_seconds()` raises. This function's whole job is to survive
        # weird input — an exception escaping it kills the tick AND skips the
        # `venue_warning` write, so the escalation would silently never fire.
        return None
    # NaT / NaN: every comparison against it is False, so `lag == lag` is the
    # NaN test (the module imports numpy, not pandas).
    return lag if lag == lag else None


def _tv_bars_to_utc(bars, stale_minutes=None):
    """tvDatafeed's naive bar stamps are local time → return UTC-naive times."""
    dt = bars['datetime']
    if getattr(dt.dt, 'tz', None) is not None:
        dt = dt.dt.tz_convert('UTC')                      # already tz-aware
    else:
        dt = dt.dt.tz_localize(_LOCAL_TZ).dt.tz_convert('UTC')
    bars = bars.copy()
    bars['datetime'] = dt.dt.tz_localize(None)
    # 2026-09-18 review: a warning was the ONLY defence against a mis-stamped
    # series — nothing stopped the stale bars from deciding a close. This log
    # line stays (it is the operator's first hint) but the DECISION is now made
    # in check_outcomes, which can withhold. Do not gate here: this is a helper
    # and --backtest replays history, so every backtest call is legitimately
    # "stale" and gating here would kill it.
    lag = _series_lag_minutes(bars)
    limit = TV_STALE_MINUTES if stale_minutes is None else stale_minutes
    if lag is not None and lag > limit:
        print(f"  ⚠️ TV bars stale: newest bar {bars['datetime'].max()}Z is "
              f"{lag:.0f}min behind now — alignment unverified")
    elif lag is not None and lag < -limit:
        # The ORIGINAL 09-15 bug ran this way (+8h into the future, because naive
        # LOCAL stamps were read as UTC). Warn in both directions so a regression
        # is visible whichever way the clock slips.
        print(f"  ⚠️ TV bars ahead of now: newest bar {bars['datetime'].max()}Z is "
              f"{-lag:.0f}min in the future — alignment unverified")
    return bars


def _fetch_m30(start, end):
    """Fetch M30 OHLC data for the given date range via yfinance or TradingView.

    Returns (bars, data_source) where data_source is:
      'tv'   — TradingView OANDA spot (primary, trusted; the only source
               allowed to decide a close — see CLOSE_DECISIVE_SOURCES)
      'paxg' — yfinance PAXG-USD (spot-anchored token; 1 PAXG = 1 oz London
               Good Delivery — tracks spot within a few $, far tighter than
               GC=F futures premium; added 2026-08-24 after GC=F pushed a
               fake Bull Flag with $52 premium). Reference/coverage only —
               never decisive (see CLOSE_DECISIVE_SOURCES).
      'gc_f' — yfinance GC=F futures (last resort; premium $15-52).
               Reference/coverage only — never decisive.
    """
    bars = None
    data_source = "gc_f"

    # ── Primary: TradingView OANDA spot ──
    if _TV_AVAILABLE:
        try:
            bars = _tv.get_hist(
                symbol="XAUUSD", exchange="OANDA",
                interval=TVInterval.in_30_minute,
                n_bars=500,
            )
            if bars is not None and not bars.empty:
                bars = bars.reset_index()
                if 'datetime' in bars.columns:
                    # 2026-08-07/2026-09-15: tvDatafeed stamps are LOCAL time
                    # (fromtimestamp) — normalise local → UTC so bar times
                    # compare chronologically with seeded_time (UTC).
                    bars = _tv_bars_to_utc(bars)
                data_source = "tv"
                print(f"  📊 TradingView M30: {len(bars)} bars "
                      f"(last {bars['datetime'].iloc[-1]}Z)")
        except Exception as e:
            print(f"  ⚠️ TradingView fetch failed: {e}")

    # ── Fallback 2: yfinance PAXG-USD (spot-anchored) ──
    if bars is None or bars.empty:
        try:
            ticker = yf.Ticker("PAXG-USD")
            bars = ticker.history(period="5d", interval="30m")
            if not bars.empty:
                bars = bars.reset_index()
                if 'Datetime' in bars.columns:
                    bars.rename(columns={'Datetime': 'datetime'}, inplace=True)
                if 'datetime' in bars.columns and bars['datetime'].dt.tz is not None:
                    bars['datetime'] = bars['datetime'].dt.tz_convert('UTC').dt.tz_localize(None)
                data_source = "paxg"
                print(f"  📊 yfinance PAXG-USD M30: {len(bars)} bars")
                # 2026-08-25: PAXG trades 24/7 as a crypto token — during the
                # gold market weekend close it drifts on thin crypto flow.
                # Flag when the newest bar falls outside Mon-Fri so consumers
                # know the basis may be slightly off spot until Globex reopens
                # (Sun 18:00 ET / Mon 07:00 HKT).
                try:
                    last_dt = bars['datetime'].max()
                    if hasattr(last_dt, 'weekday') and last_dt.weekday() >= 5:  # 5=Sat, 6=Sun
                        print("  ⚠️ Weekend PAXG bars — gold market closed; "
                              "token drifting on thin crypto flow, basis may deviate from spot")
                except Exception:
                    pass
        except Exception as e:
            print(f"  ⚠️ yfinance PAXG fetch failed: {e}")

    # ── Fallback 3 (last resort): yfinance GC=F futures ──
    if bars is None or bars.empty:
        try:
            ticker = yf.Ticker("GC=F")
            bars = ticker.history(period="5d", interval="30m")
            if not bars.empty:
                bars = bars.reset_index()
                if 'Datetime' in bars.columns:
                    bars.rename(columns={'Datetime': 'datetime'}, inplace=True)
                # 2026-08-07 fix: GC=F arrives in America/New_York tz — convert
                # to UTC-naive so comparisons with seeded_time (UTC) are valid.
                if 'datetime' in bars.columns and bars['datetime'].dt.tz is not None:
                    bars['datetime'] = bars['datetime'].dt.tz_convert('UTC').dt.tz_localize(None)
                data_source = "gc_f"
                print(f"  📊 yfinance GC=F M30: {len(bars)} bars")
        except Exception as e:
            print(f"  ⚠️ yfinance fetch failed: {e}")

    if bars is None or bars.empty:
        return None, data_source

    for col in ['open', 'high', 'low', 'close', 'volume']:
        for alt in [col.capitalize(), col.upper()]:
            if alt in bars.columns and col not in bars.columns:
                bars[col] = bars[alt]

    return bars, data_source


def _stamp_venue_warning(trade, source, reason, lag=None):
    """Record (and escalate) one withheld tick on a live trade.

    One place for every withhold cause — total fetch failure, wrong venue, bad
    clock — so they accumulate on the SAME counter. Splitting them let a partial
    break (wrong series: 🚨 after 12 ticks) be louder than a total break (no
    series at all: a single log line, no record, no escalation), which is
    backwards: a feed that returns nothing is the more serious failure.

    `lag_minutes` is ALWAYS written: None means "could not measure", a number is
    the measured skew (negative = series ahead of now). Omitting the key would
    make "unreadable" and "not applicable" the same on disk, and a `None` that is
    never actually written is not a distinction at all.
    """
    prev = trade.get("venue_warning") or {}
    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    ticks = int(prev.get("ticks") or 0) + 1
    trade["venue_warning"] = {
        "source": source,
        "since": prev.get("since") or prev.get("at") or now_iso,
        "at": now_iso,
        "ticks": ticks,
        "lag_minutes": None if lag is None else round(lag, 1),
        "reason": reason,
    }
    if ticks >= VENUE_STALE_ALERT_TICKS:
        # Name the SOURCE: with clock skew the reason string carries no feed
        # name, so without this an operator reading the log cannot tell which
        # series to go look at.
        #
        # Do NOT add a diagnosis here (it used to end "series venue/時鐘有問題"):
        # this counter now also carries booking-invariant withholds, where the
        # problem is the sim/booking, not the feed — a hardcoded cause would send
        # an operator to inspect the wrong subsystem. `reason` already says why.
        print(f"🚨 [venue] 連續 {ticks} 個 tick 扣起平倉（首次 "
              f"{trade['venue_warning']['since']}）：source={source} {reason} — "
              f"倉冇止損保護，要人手跟")
    return trade["venue_warning"]


def check_outcomes(data):
    """Check all LIVE paper trades against latest bars — hit SL or TP?

    Resting orders are filled/expired first, so a fill is walked from the bar
    after it in the same pass.
    """
    log = load_log()
    live_trades = [t for t in log.get("trades", []) if t.get("status") == "LIVE"]
    resting = [p for p in log.get("pending") or [] if p.get("status") == "PENDING"]
    if not live_trades and not resting:
        print("⏳ No paper trades to check")
        return

    bars, data_source = _fetch_m30(None, None)
    if bars is None or bars.empty:
        # 2026-09-18 review: a TOTAL feed failure used to exit here with a bare
        # log line while a PARTIAL one (wrong venue) escalated to 🚨 after 12
        # ticks — the more serious outage was the quieter one. Record it on the
        # same counter so both are equally auditable.
        print("⚠️ Could not fetch M30 data — skipping check")
        for trade in live_trades:
            _stamp_venue_warning(trade, data_source or "none",
                                 "close withheld — no M30 series at all "
                                 "(every source failed)")
        save_log(log)
        return

    # 2026-09-15: a non-spot series (paxg/gc_f) must not decide anything.
    # 2026-09-18 review: so must a series whose CLOCK is wrong. Alignment is not
    # a nice-to-have here — bar times are compared against UTC (`seeded_time` /
    # now), so a mis-stamped series books stops the traded venue never hit. A
    # log line cannot withhold a close; this gate can, and it reuses the venue
    # mechanism (withhold + `venue_warning` + escalation) rather than inventing
    # a second policy. The realistic trigger is the mirror of the 09-15 bug: if
    # tvDatafeed ever switches to `utcfromtimestamp()`, the stamps become naive
    # UTC, the local→UTC shift would move the whole series 8h INTO THE PAST, and
    # without this gate the stale bars would still be decisive and still get
    # tagged `close_data_source="tv"`.
    venue_ok = _close_venue_confirmed(data_source)
    venue_reason = f"non-spot venue '{data_source}'"
    # Measure the skew UNCONDITIONALLY, even for a series we are already
    # rejecting: a wrong venue and a wrong clock can both be present (a fallback
    # feed can itself be mis-stamped), and measuring only on the happy path made
    # the two incidents indistinguishable in the record afterwards.
    series_lag = _series_lag_minutes(bars)
    if venue_ok:
        if series_lag is None:
            venue_ok = False
            venue_reason = ("series bar times unreadable — alignment "
                            f"unverifiable (source '{data_source}')")
        elif abs(series_lag) > TV_STALE_MINUTES:
            # Symmetric on purpose: the original 09-15 bug ran the OTHER way
            # (+8h ahead), and a future-dated series walks bars that have not
            # happened yet — booking closes at prices the market never traded.
            venue_ok = False
            direction = "stale" if series_lag > 0 else "ahead of now"
            venue_reason = (f"series {direction} {abs(series_lag):.0f}min "
                            f"(limit ±{TV_STALE_MINUTES}min, source "
                            f"'{data_source}') — alignment unverified")
    if not venue_ok:
        print(f"⚠️ M30 closes withheld this tick — {venue_reason}")
    if resting and venue_ok:
        n_fill, n_exp = _process_pending_orders(log, bars, data, data_source)
        print(f"  📌 Resting orders: {n_fill} filled, {n_exp} expired, "
              f"{len(log.get('pending') or [])} still resting")
    elif resting:
        print(f"  ⏸️ {len(resting)} resting order(s) not evaluated — {venue_reason}")

    still_live = []
    closed = 0

    for trade in log.get("trades", []):
        if trade.get("status") != "LIVE":
            # Preserve non-LIVE records (e.g. cancelled, partially closed)
            # rather than silently discarding them.
            still_live.append(trade)
            continue

        if not _entry_is_spot(trade):
            _stamp_venue_warning(trade, data_source, "entry and close venue mismatch", series_lag)
            still_live.append(trade)
            continue

        if not venue_ok:
            # 2026-09-15: non-spot series — withhold the close AND the
            # sim_state update (tp1/trail levels from a shifted venue would
            # leak into the next spot tick). Leave the trade untouched.
            #
            # 2026-09-18 review: this branch is the one that can HIDE a dead TV
            # feed, so it must not be silent. Carry the first deferral time and a
            # tick count (the previous warning's `at` is overwritten every tick,
            # which made "down 5 minutes" and "down 5 days" indistinguishable),
            # and escalate past VENUE_STALE_ALERT_TICKS.
            _stamp_venue_warning(trade, data_source,
                                 f"close withheld — {venue_reason}", series_lag)
            still_live.append(trade)
            continue

        entry = trade.get("entry", 0)
        stop = trade.get("stop_loss", 0)
        tp1 = trade.get("tp1", 0)
        tp2 = trade.get("tp2", 0)
        direction = trade.get("direction", "BUY")
        seed_dt = _parse_dt(trade.get("seeded_time", ""))
        atr = trade.get("atr") or data.get("atr_30m", 15)

        # 2026-09-08 review: if the fetched window no longer reaches back to
        # the seed bar, a fresh replay would forget TP1/BE state. Resume from
        # the persisted mid-trade state instead of restarting blind.
        init_state = None
        prev_state = trade.get("sim_state") or {}
        first_bar_dt = _parse_dt(bars.iloc[0].get("datetime")) if len(bars) else None
        if (seed_dt is not None and first_bar_dt is not None and first_bar_dt > seed_dt
                and prev_state.get("last_bar_time")):
            resume_dt = _parse_dt(prev_state["last_bar_time"])
            if resume_dt is not None:
                init_state = prev_state
                seed_dt = resume_dt
                print(f"  ↩️  {trade.get('id')}: bar window starts after seed — resuming from "
                      f"{prev_state['last_bar_time']} (tp1_hit={prev_state.get('tp1_hit')})")

        sim = _simulate_staged_exit(bars, entry, stop, tp1, tp2, direction, atr,
                                    seed_dt=seed_dt, data_source=data_source,
                                    init_state=init_state,
                                    exit_model=trade.get("exit_model"))
        path = {k: sim.get(k) for k in ("mfe", "mae", "mfe_r", "mae_r")}

        if sim.get("closed"):
            verified = bool(sim.get("verified", True))
            unverified_reason = "series range guard failed"
            close_px = sim.get("close_price")
            spot = data.get("price")
            # 2026-09-18 review (glm-5.3): assert the booking-time invariant.
            # `_simulate_staged_exit` skips every bar at or before `seed_dt`, so a
            # deciding bar that is NOT after the seed cannot come from a series
            # that is what it claims to be — this is the 09-14-01 incident class
            # (a close decided by a pre-entry bar), and it should raise on its own
            # rather than only being *discoverable* by hand-comparing record
            # fields afterwards. `seed_dt` is the resume point when the sim was
            # resumed, which makes the check tighter, not looser.
            #
            # Fail-CLOSED on an unreadable bar time (kimi-k3 round 3): the clock
            # gate already withholds when the SERIES clock cannot be read, so
            # booking a close whose DECIDING bar cannot be read would apply the
            # opposite rule to the same question. Both sim close branches always
            # set `close_bar_time`, so `None` means something is wrong, not that
            # the close is fine.
            bar_dt = _parse_dt(sim.get("close_bar_time") or "")
            if verified:
                if bar_dt is None:
                    verified = False
                    unverified_reason = ("deciding bar time unreadable — cannot "
                                         "verify it came after the seed")
                elif seed_dt is None:
                    # Hoisted out of the `seed_dt is not None` guard (review round
                    # 4): the reason for withholding on an unreadable bar does not
                    # depend on the seed being readable, and leaving it inside made
                    # a corrupt `seeded_time` fail OPEN — a close booked with no
                    # record at all, which is the failure this PR exists to remove.
                    verified = False
                    unverified_reason = ("seed time unreadable — cannot verify the "
                                         "deciding bar came after it")
                elif bar_dt <= seed_dt:
                    verified = False
                    unverified_reason = (
                        f"deciding bar {sim.get('close_bar_time')} is not after the "
                        f"seed {seed_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}")
            if not verified:
                trade["data_source"] = sim.get("data_source", data_source)
                trade["last_unverified"] = {
                    "result": sim["result"],
                    "close_price": close_px,
                    "pnl_r": sim["pnl_r"],
                    # Same key name as the closed record — `bar_time` here made
                    # grepping for how a close was decided miss these entirely.
                    "close_bar_time": sim.get("close_bar_time"),
                    "reason": unverified_reason,
                }
                # A withheld close must be as audible as any other withhold —
                # otherwise a sim that keeps reporting an unbookable close turns
                # into a silent permanent no-close (no stop-loss protection, no
                # alarm), which is exactly the failure this PR exists to remove.
                _stamp_venue_warning(trade, data_source,
                                     f"close withheld — {unverified_reason}",
                                     series_lag)
                still_live.append(trade)
                print(
                    f"  ❌ UNVERIFIED {sim['result']}: {trade['id']} {trade['direction']} "
                    f"@ {close_px} vs spot ${spot} on {data_source} — kept LIVE, not counted"
                )
                continue
            trade.update({
                **path,
                "status": "CLOSED",
                "result": sim["result"],
                "close_price": close_px,
                "pnl_r": sim["pnl_r"],
                "bars_held": sim["bars_held"],
                "tp1_hit": sim.get("tp1_hit", False),
                "tp2_hit": sim.get("tp2_hit", False),
                "verified": True,
                "data_source": sim.get("data_source", data_source),
                # 2026-09-15: audit trail — which venue actually decided the close.
                "close_data_source": sim.get("data_source", data_source),
                # 2026-09-18 review: and which BAR. A close replayed out of a
                # feed outage carries a fresh `closed_time` but an old bar; the
                # two together are what make a delayed/backfilled close
                # distinguishable from a live one after the fact.
                "close_bar_time": sim.get("close_bar_time"),
                # 2026-10-10 review: which exit model BOOKED this R. Without it a
                # booked number could not be attributed to momentum-hold or
                # fixed-TP2 after an env change.
                "exit_model": sim.get("exit_model", trade.get("exit_model")),
                "closed_time": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            })
            trade.pop("venue_warning", None)
            closed += 1
            emoji = "🟠" if sim["result"] == "Trail" else "🔴" if sim["result"] == "SL" else "⏱️"
            print(f"  {emoji} {sim['result']}: {trade['id']} {trade['direction']} @ {close_px} ({sim['pnl_r']:+.2f}R)")
            if sim["bars_held"] < MIN_HOLDING_BARS:
                print(f"  ⚠️ SCALP WARNING: {trade['id']} closed in {sim['bars_held']} bars (~{sim['bars_held']*30}min)")
            log["history"].append(trade)
            continue

        trade.update(path)
        trade["tp1_hit"] = sim.get("tp1_hit", False)
        trade["tp2_hit"] = sim.get("tp2_hit", False)
        trade["trail_active"] = sim.get("trail_active", False)
        trade["trail_stop"] = sim.get("trail_stop")
        trade.pop("venue_warning", None)
        if sim.get("last_bar_time"):
            trade["sim_state"] = {
                **path,
                "tp1_hit": sim.get("tp1_hit", False),
                "tp2_hit": sim.get("tp2_hit", False),
                "trail_active": sim.get("trail_active", False),
                "trail_stop": sim.get("trail_stop"),
                "r_tp1": sim.get("r_tp1", 0.0),
                "r_tp2": sim.get("r_tp2", 0.0),
                "bars_held": sim.get("bars_held", 0),
                "last_bar_time": sim.get("last_bar_time"),
                # 2026-10-10 review: carry the pinned exit model through a resume,
                # otherwise a truncated replay would re-read the env and could
                # close a trade under a different model than it was seeded with.
                "exit_model": sim.get("exit_model", trade.get("exit_model")),
            }
        last_bar = bars.iloc[-1]
        current = last_bar.get('close', 0)
        is_sell = _norm_dir(direction) == "SELL"
        floating = (entry - current) if is_sell else (current - entry)
        trade["floating_pnl"] = round(floating, 2)
        trade["bars_held"] = sim["bars_held"]
        still_live.append(trade)
        print(f"  📊 LIVE: {trade['id']} {trade['direction']} entry={_format_entry(entry)} float={floating:+.2f} ({sim['bars_held']} bars)")

    # Preserve all records that were not closed during this run, including
    # historical CANCELLED/CLOSED/partially-closed records. Newly closed LIVE
    # trades are represented in history and are intentionally removed here.
    log["trades"] = still_live
    save_log(log)

    # Keep the log schema stable: callers use status=LIVE to identify active
    # positions, while preserved non-LIVE records remain auditable.

    print(f"\n📊 Check complete: {closed} closed, {len(still_live)} still LIVE")


def report_status(data):
    """Print current paper trade status summary."""
    log = load_log()
    history = log.get("history", [])
    mirror = _book_view(log, False)
    exp = _book_view(log, True)
    resting = [p for p in log.get("pending") or [] if p.get("status") == "PENDING"]

    def _live_line(t):
        direction = t.get("direction", "?")
        entry = t.get("entry", 0)
        sl = t.get("stop_loss", 0)
        tp1 = t.get("tp1", 0)
        floats = t.get("floating_pnl", 0)
        pattern = t.get("pattern", "?")
        bars = t.get("bars_held", 0)
        return (f"  {t.get('id', '?')} {direction} {pattern} entry={_format_entry(entry)} SL={_format_entry(sl)} "
                f"TP1={_format_entry(tp1)} float={floats:+.2f} ({bars} bars)")

    print("=" * 60)
    print("📋 PAPER TRADE STATUS")
    print("=" * 60)

    live = [t for t in mirror["trades"] if t.get("status") == "LIVE"]
    exp_live = [t for t in exp["trades"] if t.get("status") == "LIVE"]
    if live:
        print(f"\n 🔴 LIVE ({len(live)}):")
        for t in live:
            print(_live_line(t))
    else:
        print("\n 🔴 LIVE: none")
    if exp_live:
        print(f"\n 🧪 實驗倉 LIVE ({len(exp_live)}) — live 唔會推，唔計入 headline:")
        for t in exp_live:
            print(_live_line(t))
    if resting:
        print(f"\n 📌 掛單 ({len(resting)}):")
        for p in resting:
            tag = "🧪 " if _is_experimental(p) else ""
            print(f"  {tag}{p.get('pending_id', '?')} {p.get('direction', '?')} {p.get('pattern', '?')} "
                  f"limit={_format_entry(p.get('entry'))} SL={_format_entry(p.get('stop_loss'))} "
                  f"({p.get('bars_waited', 0)}/{PENDING_MAX_BARS} bars)")

    trusted = list(trusted_closes(mirror))
    exp_trusted = list(trusted_closes(exp))
    if history or trusted or exp_trusted:
        total_r = sum(h.get("pnl_r", 0) for h in trusted)
        wins = sum(1 for h in trusted if h.get("pnl_r", 0) > 0)
        losses = sum(1 for h in trusted if h.get("pnl_r", 0) < 0)
        win_rate = wins / len(trusted) * 100 if trusted else 0
        unverified_n = sum(1 for h in history if not _counts_toward_r(h))
        extra = f" | {unverified_n} UNVERIFIED excluded" if unverified_n else ""
        print(f"\n ✅ CLOSED ({len(trusted)}): {wins}W / {losses}L | win rate: {win_rate:.1f}% | total: {total_r:.1f}R{extra}")
        if exp_trusted:
            exp_r = sum(h.get("pnl_r", 0) for h in exp_trusted)
            print(f" 🧪 實驗倉 CLOSED ({len(exp_trusted)}): total {exp_r:.1f}R — 唔計入上面")
        for h in history[-5:]:  # Last 5
            result = h.get("result", "?")
            direction = h.get("direction", "?")
            close = h.get("close_price", 0)
            r = h.get("pnl_r", 0)
            bars = h.get("bars_held", 0)
            pattern = h.get("pattern", "?")
            scalp = " ⚠️SCALP" if bars < MIN_HOLDING_BARS else ""
            unv = " ❌UNVERIFIED" if not _counts_toward_r(h) else ""
            tag = " 🧪" if _is_experimental(h) else ""
            print(f"  {h.get('id', '?')} {result} {direction} {pattern} @ {_format_entry(close)} "
                  f"({r:+.1f}R, {bars} bars){scalp}{unv}{tag}")
    else:
        print("\n ✅ CLOSED: none")

    # ── Daily PnL (each book has its own limit) ──
    daily_r = _daily_loss_r(mirror)
    print(f"\n 📅 Today PnL: {daily_r:.1f}R (limit: -{MAX_DAILY_LOSS_R}R)")
    exp_daily = _daily_loss_r(exp)
    if exp_daily:
        print(f" 🧪 實驗倉 today: {exp_daily:.1f}R (own limit: -{MAX_DAILY_LOSS_R}R)")

    # ── Discipline summary ──
    for name, book in (("", mirror), ("🧪 實驗倉: ", exp)):
        consec_loss = _consecutive_losses(book)
        if consec_loss >= ANTI_MART_LOSS_LIMIT:
            print(f" ⚠️ {name}{consec_loss} consecutive losses — anti-martingale active (vol capped at 0.01)")

    print("=" * 60)


def _report_stale_reason(data, now=None):
    """Why this analyzer JSON is too old to trade on, or None when fresh.

    `_json_path` falls back to the newest file, which after a failed analyzer
    run is a previous tick's (or day's) report. Fails closed: no readable
    `generated_at` counts as stale.
    """
    raw = data.get("generated_at") if isinstance(data, dict) else None
    generated = _quote_time(raw)
    if generated is None:
        return f"generated_at 缺失或者讀唔到 ({raw!r})"
    now = now or datetime.now(timezone.utc)
    age_min = (now - generated).total_seconds() / 60.0
    if not -1 <= age_min <= MAX_REPORT_AGE_MIN:
        return (f"報告 generated_at {raw} 距今 {age_min:+.0f} 分鐘"
                f"（上限 {MAX_REPORT_AGE_MIN:g}，XAUUSD_MAX_REPORT_AGE_MIN）")
    # Older producers only stamped generated_at. For new reports also verify
    # the underlying bar: regenerating the JSON cannot revive a frozen feed.
    if "price_bar_time" in data:
        stamp = data["price_bar_time"]
        bar = _quote_time(stamp)
        if (bar is None or bar > min(generated, now) + timedelta(minutes=1) or
                now - bar > timedelta(minutes=BAR_MINUTES + MAX_REPORT_AGE_MIN)):
            return f"M30 報價時間 price_bar_time={stamp!r} 過期或無效"
    return None


def main():
    parser = argparse.ArgumentParser(description="Paper Trade Backtest for analyze_v3.py")
    parser.add_argument("--check-only", action="store_true", help="Only check prior paper trades")
    parser.add_argument("--seed-only", action="store_true", help="Only seed new paper trades")
    parser.add_argument("--backtest", action="store_true", help="Backtest mode: seed at pattern trigger bars")
    args = parser.parse_args()

    # Load latest JSON
    json_path = _json_path()
    if not os.path.exists(json_path):
        print(f"⚠️ No JSON found: {json_path}")
        print("Run analyze_v3.py --json first.")
        sys.exit(1)

    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)

    if args.check_only:
        check_outcomes(data)
        report_status(data)
    elif args.seed_only:
        stale = _quote_block_reason(data)
        if stale:
            print(f"⛔ 唔 seed：{stale} — {json_path}")
        else:
            # Re-select eligible at runtime
            eligible = [s for s in data.get("setups", []) if s.get("cron_push_eligible")]
            seed_trades(data, eligible)
        report_status(data)
    elif args.backtest:
        run_backtest(data)
    else:
        # Full cycle: check first, then seed. Closes come from fresh M30 bars,
        # so only the steps that trade at the report's prices need a fresh report.
        check_outcomes(data)
        stale = _quote_block_reason(data)
        if stale:
            print(f"⛔ 唔 seed、唔行馬丁：{stale} — {json_path}")
        else:
            eligible = [s for s in data.get("setups", []) if s.get("cron_push_eligible")]
            seed_trades(data, eligible)
        report_status(data)
        if not stale:
            run_martingale_cycle(data)   # 反彈確認馬丁 paper sim (獨立 state, 2026-09-03)


def _backtest_live_parity_skip(log, s, entry, stop, side, report_price, report_date):
    """Why --backtest must refuse this candidate, or None when it may proceed.

    2026-10-10 review: the backtest loop simulated setups the live engine would
    have rejected — stale/fixture drift, a price already past the protective
    stop, a duplicate signal — and its numbers were read next to live ones. The
    same three predicates seed_trades uses, in the same order, extracted here so
    the parity claim is testable instead of being asserted in a comment.
    """
    is_sell = side == "SELL"
    shape_ok, why = _entry_shape_ok(entry, stop, report_price, is_sell)
    if not shape_ok:
        return why
    if report_price is not None and ((is_sell and report_price >= stop) or
                                     (not is_sell and report_price <= stop)):
        return "current price crossed stop"
    sig_key = _signal_key(s.get("pattern", "?"), side, s.get("entry_mode", "breakout"))
    if _existing_signal(log, sig_key, report_date):
        return "duplicate signal"
    return None


# Written onto a trade by check_outcomes after it was seeded (close outcome and
# per-tick path state). Their values describe what happened after the seed, so
# a row put back as LIVE "as of" an earlier instant must not carry them.
_AFTER_SEED_FIELDS = frozenset({
    "result", "close_price", "pnl_r", "closed_time", "close_time",
    "close_bar_time", "close_data_source", "bars_held", "tp1_hit", "tp2_hit",
    "trail_active", "trail_stop", "sim_state", "floating_pnl", "last_unverified",
    "mfe", "mae", "mfe_r", "mae_r",
})


def _ledger_as_of(log, as_of):
    """Isolated copy of the ledger as the live engine saw it at `as_of`.

    Keeps LIVE trades only (CLOSED rows are in history) and, when `as_of` is
    known, drops every record seeded at or after it. The cron normally seeds
    the very JSON a `--backtest` is replayed from, so that copy is in the live
    ledger already; left in, `_existing_signal` matched it and every setup was
    skipped as "duplicate signal (live parity)". Records whose `seeded_time`
    cannot be read stay (conservative: they may be genuine earlier positions).

    2026-10-19 fix: history 按**平倉時間**分三桶（唔再按 `seeded_time`）：
      · 平倉早過 as_of → 留喺 history（當時已平）；
      · 開倉早過 as_of、平倉喺 as_of 或之後 → 當時仲係持倉：剝走 as_of 之後先寫
        嘅欄位（`_AFTER_SEED_FIELDS`），以 `status=LIVE` 放返 trades —— 去重同
        anti-stacking 見到佢，但睇唔到佢嘅結局（前視）；
      · 開倉喺 as_of 或之後 → 剔除。
    平倉時間讀唔到嘅 history 行唔入任何一桶：唔可以聲稱佢當時已平，亦唔可以
    當佢係持倉（冇平倉時間嘅舊紀錄會變成永久幽靈倉）。
    """
    def _seed_before(rec):
        if as_of is None:
            return True
        seeded = _parse_dt(rec.get("seeded_time"))
        return seeded is None or seeded < as_of

    def _closed_at(rec):
        # 主帳本用 `closed_time`；馬丁狀態用 `close_time`。
        return _parse_dt(rec.get("closed_time") or rec.get("close_time"))

    def _closed_before(rec):
        if as_of is None:
            return True
        closed = _closed_at(rec)
        return closed is not None and closed < as_of

    def _open_at_as_of(rec):
        if as_of is None:
            return False
        closed = _closed_at(rec)
        return closed is not None and closed >= as_of and _seed_before(rec)

    def _as_live(rec):
        live = {k: v for k, v in rec.items() if k not in _AFTER_SEED_FIELDS}
        live["status"] = "LIVE"
        return live

    out = copy.deepcopy(log)
    history = out.get("history", [])
    out["trades"] = ([t for t in out.get("trades", [])
                      if t.get("status") == "LIVE" and _seed_before(t)]
                     + [_as_live(t) for t in history if _open_at_as_of(t)])
    out["history"] = [t for t in history if _closed_before(t)]
    return out


def run_backtest(data):
    """Backtest mode: simulate cron-eligible seedable setups from analyze JSON."""
    bars, data_source = _fetch_m30(None, None)
    if bars is None or bars.empty:
        print("⚠️ Could not fetch M30 data for backtest")
        return

    # 2026-09-15: refuse to backtest on a venue that is not the traded spot
    # feed. A fallback series (paxg/gc_f) is shifted against spot, so its
    # SL/TP outcomes describe a market the signals were never taken in.
    #
    # 2026-09-18 review: the CLOCK gate deliberately does NOT apply here in its
    # "stale" half. A backtest replays history from `data["generated_at"]`, so a
    # series that is old relative to NOW is the normal case — refusing on
    # staleness would refuse every backtest. Do not "restore parity" by copying
    # the check_outcomes gate into this function.
    #
    # The other half DOES apply: a series dated INTO THE FUTURE is never
    # legitimate, whichever mode we are in. Without this, the `utcfromtimestamp()`
    # mirror would silently shift every backtest by 8h with no gate and no
    # warning, quietly corrupting research conclusions.
    series_lag = _series_lag_minutes(bars)
    if series_lag is None:
        # Unverifiable clock → refuse, same rule as the live path. Leaving this
        # fail-open contradicted the gate's own principle (review round 4).
        print(f"⚠️ M30 series bar times unreadable (source '{data_source}') — "
              f"clock unverifiable, backtest refused")
        return
    if series_lag < -TV_STALE_MINUTES:
        print(f"⚠️ M30 series is {-series_lag:.0f}min in the FUTURE (source "
              f"'{data_source}') — clock skew, backtest refused")
        return
    if not _close_venue_confirmed(data_source):
        print(f"⚠️ M30 series from '{data_source}' — non-spot venue: backtest refused")
        return

    source = data.get("intraday_source", data.get("data_source"))
    if source is not None and not _tv_spot_source(source):
        print(f"⚠️ Non-spot entry report {source!r} — backtest refused")
        return
    exit_pin = _report_exit_pin(data)
    if exit_pin is None:
        return

    setups = data.get("setups", [])
    if not setups:
        print("⏳ No setups in JSON")
        return

    generated_dt = _parse_dt(data.get("generated_at"))
    seed_dt = generated_dt
    if seed_dt is None:
        seed_dt = _parse_dt(f"{_report_date(data)}T00:00:00Z")

    current_price = data.get("price", 0)
    atr = data.get("atr_30m", 15)
    results = []

    # ── Discipline guards (aligned with seed_trades) ──
    # Use an isolated simulated log and update it after each candidate so
    # anti-stacking, cooldown, loss and direction guards apply chronologically.
    # The ledger is read AS OF the report: the cron has usually already seeded
    # this very JSON, and that copy must not veto its own backtest.
    log = _ledger_as_of(load_log(), generated_dt)
    if _runtime_danger_blocked(data, now=seed_dt):
        hour = _broker_hour(data, now=seed_dt)
        print(f"🚫 Danger hour {hour:02d}:00 broker — backtest blocked (138-sample hard-block)")
        return
    book_r = {b: _daily_loss_r(_book_view(log, b), seed_dt) for b in {_is_experimental(s) for s in setups}}
    if all(r <= -MAX_DAILY_LOSS_R for r in book_r.values()):
        print(f"🚫 Daily loss limit reached: {min(book_r.values()):.1f}R — backtest blocked")
        return

    for s in setups:
        pattern = s.get("pattern", "?")
        eligible = s.get("cron_push_eligible", False)

        if eligible is not True:
            print(f"  ⏭️  Skip {pattern} — cron_push_eligible=false")
            continue

        if not _setup_is_seedable(s):
            print(f"  ⏳ {pattern} — not seedable yet")
            continue

        try:
            # Apply slippage only after the same unslipped discipline checks as seeding.
            prices = _entry_prices(s, current_price)
            entry_raw, stop, tp1, tp2 = prices.entry, prices.stop, prices.tp1, prices.tp2
            direction = s["direction"]
            side = _norm_dir(direction)
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            continue

        if prices.risk == 0:
            continue

        # ── Live seeding guards (2026-10-10 review) ──
        # seed_trades rejects stale/crossed/drifted setups and de-dupes repeats
        # before seeding. This loop did none of that, so it simulated signals the
        # live engine would have refused — or seeded twice — and its numbers were
        # presented next to live ones. Same predicates, same order as seed_trades.
        report_price = float(current_price) if current_price else None
        parity_skip = _backtest_live_parity_skip(
            log, s, entry_raw, stop, side, report_price, _report_date(data))
        if parity_skip:
            print(f"  ⏭️  Skip {pattern} — {parity_skip} (live parity)")
            continue

        # ── Per-trade discipline check (own book, same as seed_trades) ──
        terms = _new_entry_terms(data, s, entry_raw, stop)
        if terms is None:
            continue
        vol = terms["lot_size"]
        ok, reason = discipline_check(_book_view(log, _is_experimental(s)),
                                      side, vol, stop, entry_raw, atr, now=seed_dt)
        if not ok:
            print(f"  {reason} ({pattern})")
            continue

        # Match backtest adverse entry fill: BUY pays ask, SELL sells bid.
        entry = entry_fill(entry_raw, side)

        sim = _simulate_staged_exit(
            bars, entry, stop, tp1, tp2, side, atr, seed_dt=seed_dt,
            data_source=data_source,
            exit_model=exit_pin,
        )
        status = sim["result"]
        pnl_r = sim["pnl_r"]
        bars_held = sim["bars_held"]
        verified = bool(sim.get("verified", True))
        scalp = " ⚠️SCALP" if bars_held < MIN_HOLDING_BARS else ""
        unv = "" if verified else " ❌UNVERIFIED"
        path = (f" MFE/MAE {sim['mfe_r']:.2f}/{sim['mae_r']:.2f}R"
                if verified and sim.get("mfe_r") is not None else "")
        print(f"  {pattern}: {direction} entry={_format_entry(entry)} SL={_format_entry(stop)} "
              f"TP1={_format_entry(tp1)} → {status} ({pnl_r:+.1f}R, {bars_held} bars){path}{scalp}{unv}")

        result_record = {
            "pattern": pattern,
            "direction": side,
            **terms,
            "entry": entry,
            "stop": stop,
            "tp1": tp1,
            "tp2": tp2,
            "result": status,
            "pnl_r": pnl_r,
            "bars_held": bars_held,
            "scalp_warning": bars_held < MIN_HOLDING_BARS,
            "verified": verified,
        }
        counted = (not sim.get("closed")) or verified
        if counted:
            results.append(result_record)
        # Feed trusted closes into history; unverified / LIVE stay as LIVE
        # placeholders so subsequent candidates cannot stack through a fake close.
        really_closed = bool(sim.get("closed") and verified)
        simulated = {
            # `pattern` / `entry_mode` are what `_signal_key` hashes; without
            # them `_existing_signal` can never see a row this loop appended, so
            # the same signal listed twice was simulated twice.
            "pattern": pattern,
            "entry_mode": s.get("entry_mode", "breakout"),
            "direction": side,
            "push_suppressed": _ledger_push_suppressed(s),
            "status": "CLOSED" if really_closed else "LIVE",
            "seeded_time": _iso_z(seed_dt),
            "seeded_date": _report_date(data),
            "pnl_r": pnl_r if really_closed else 0.0,
            "verified": verified,
            "exit_model": exit_pin,
            "entry_fill_model": "setup_price+adverse_slippage",
            **terms,
            # 2026-10-10 review: the live readers (`_consecutive_losses`,
            # `_last_close_dt`) key off `closed_time`; this record wrote
            # `close_time`, so a simulated close was only ever found through the
            # `seeded_time` fallback — and `seeded_time` is the OPEN, not the
            # close. Same key name as the live path now.
            #
            # 2026-10-10 外審 follow-up: write the bar that ACTUALLY decided the
            # close (`close_bar_time` from the sim), not the seed time. Writing
            # seed_dt put every simulated close on its OPEN day, so "today PnL"
            # attributed a whole backtest to the days it seeded — and it made the
            # key rename behaviourally identical to the old `seeded_time`
            # fallback (which is why a test that only checked the key name could
            # pass under the old code). seed_dt is only the fallback for a sim
            # that could not name the deciding bar.
            "closed_time": ((sim.get("close_bar_time") or _iso_z(seed_dt))
                            if really_closed else ""),
        }
        if simulated["status"] == "LIVE":
            log.setdefault("trades", []).append(simulated)
        else:
            log.setdefault("history", []).append(simulated)

    if results:
        closed = [r for r in results if r.get("verified", True) and r["result"] != "LIVE"]
        live_n = sum(1 for r in results if r["result"] == "LIVE")
        total_r = sum(r["pnl_r"] for r in closed)
        wins = sum(1 for r in closed if r["pnl_r"] > 0)
        losses = sum(1 for r in closed if r["pnl_r"] <= 0)
        scalps = sum(1 for r in closed if r["scalp_warning"])
        print(f"\n📊 Backtest: {len(closed)} closed | {wins}W/{losses}L | total: {total_r:.1f}R | {scalps} scalp warnings | {live_n} still LIVE")


if __name__ == "__main__":
    main()