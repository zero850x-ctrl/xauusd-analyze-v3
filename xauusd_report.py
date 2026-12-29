#!/usr/bin/env python3
"""xauusd_report.py — XAUUSD cron 報告 code 版生成器（2026-09-10）

將原本由 LLM 做嘅報告判斷邏輯全部 code 化（2026-09-10 決定）：
- 數據源完整性：GC=F fallback → 格式 B + ⚠️ 警告
- 格式判定：push_candidates 非空 → A；有 CLOSED → C；否則 B（C 可與 A/B 並存，但唔影響推送判定）
- 去重：今日已推送同 pattern+direction（entry 差 < 0.4%）→ 降做 B + 備註
- STATUS 組裝：價格 / M5 / M15 / paper / 馬丁
- 格式 A 時寫 /tmp/wa_push.txt（推送由 wa_conditional_push.sh 硬閘執行）

`wa_conditional_push.sh` 合約（去重記錄用）：
- 真正送出：stdout 含 `WA_PUSH_SENT`（建議 exit 0）
- 硬閘拒絕／冇發：stdout 含 `WA_PUSH_SKIPPED`（exit 0 亦唔記錄）
- 兩個標記都有：以最後出現嗰個為準
- 冇標記：預設唔記錄（rc=0 都唔信）；設 `WA_PUSH_TRUST_RC=1` 先當 rc=0 = 已送出

用法:
  python3 xauusd_report.py [--json PATH] [--no-dedup] [--skip-paper]

輸出: 純文字報告（stdout），無 markdown 代碼塊。
"""
import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone

from xauusd_accounting import (
    HKT, SetupPrices, is_experimental as _is_experimental, price_contract_ok, price_text, realized_r_on,
    setup_risk_text, setup_rr_text, trusted_closes,
)
from xauusd_diagnostics import REGIME_LABELS

REPORT_DIR = os.path.expanduser("~/.hermes/reports")
WA_PUSH_FILE = os.environ.get("XAUUSD_WA_PUSH_FILE") or "/tmp/wa_push.txt"
DEDUP_ENTRY_PCT = 0.004  # 0.4% — 同一訊號 entry 微調判重
# push_history.json 路徑 — env 覆寫（XAUUSD_PUSH_HISTORY）俾測試/驗證 script
# sandbox 用；unset（cron 正常情況）⇒ 照用 live 路徑，零改動。
# 2026-09-14：test_report_logic.py 之前會直接寫 live 檔（fixture 4434 污染去重記錄）。
HISTORY_LOG = os.environ.get("XAUUSD_PUSH_HISTORY") or os.path.join(REPORT_DIR, "push_history.json")
# 2026-09-14: a LIVE row whose entry is this far from spot is bad / fixture data —
# print ⚠️ STALE 而唔印由假 entry 算出嘅浮盈。Incident: two test-fixture BUYs at
# 3400 reported "2 LIVE … float +948" while XAUUSD traded ~4332.
MAX_ENTRY_DRIFT_PCT = 0.10


def load_json(path, required=True):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        if required:
            print(f"⚠️ 數據讀取失敗: {path} ({e})")
            sys.exit(1)
        return {}


def hkt_now_str():
    return datetime.now(HKT).strftime("%H:%M")


def m5m15_line(data):
    """M5/M15 一行：'M5: 🟢 | M15: 🟢' — 冇就省略。

    2026-10-10 review: each block now reads its OWN trend key. The old version
    tried `m5_trend` first for BOTH, so an M15 block that happened to carry a
    stale `m5_trend` printed the M5 trend under an `M15:` label — a wrong number
    wearing the right name. Missing own key ⇒ the part is omitted (the
    documented behaviour), never borrowed from the other timeframe.
    """
    parts = []
    for key, label, own in (("m5_analysis", "M5", "m5_trend"),
                            ("m15_analysis", "M15", "m15_trend")):
        a = data.get(key) or {}
        trend = a.get(own) or ""
        emoji = trend.split()[0] if trend.split() else None
        if emoji:
            parts.append(f"{label}: {emoji}")
    return " | ".join(parts) if parts else ""


def _clean_price(value):
    """剝走 JSON 值內嘅 $ 前綴同括號描述：'$4284 (1:1 RR, 止賺 1/3)' → '4284'"""
    if value is None:
        return None
    s = str(value).strip()
    if "$" in s:
        s = s.split("$")[-1]
    s = s.split(" (")[0].strip()  # 剝走 '(描述)'
    return s


def paper_stats(spot=None):
    """正統 paper：LIVE + CLOSED/W/L/勝率/sumR + 今日 PnL + CLOSED 明細行。

    `spot` = 報告現價。有現價時，LIVE 倉嘅 entry 離現價太遠（> MAX_ENTRY_DRIFT_PCT）
    就當壞數據：標 ⚠️ STALE、唔印浮盈（2026-09-14 fixture 污染事件）。

    2026-10-10 review: the headline numbers are now computed over the
    live-MIRROR population only (`push_suppressed` falsy — signals live would
    actually have pushed), and the experimental population is reported next to
    them instead of being silently averaged in. Seeding deliberately does not
    respect `push_suppressed` (limit-mode signals are seeded to collect real
    fills), so one blended win-rate was describing two different books.
    """
    d = load_json(os.path.join(REPORT_DIR, "paper_trade_log.json"), required=False)
    history = d.get("history", []) if isinstance(d, dict) else []
    live_all = d.get("trades", []) if isinstance(d, dict) else []
    live_all = [t for t in live_all if t.get("status") == "LIVE"]
    live = [t for t in live_all if not _is_experimental(t)]
    exp_live = [t for t in live_all if _is_experimental(t)]
    resting = [p for p in ((d.get("pending") or []) if isinstance(d, dict) else [])
               if p.get("status") == "PENDING"]
    closed_all = list(trusted_closes(d)) if isinstance(d, dict) else []
    closed = [t for t in closed_all if not _is_experimental(t)]
    experimental = [t for t in closed_all if _is_experimental(t)]
    wins = sum(1 for t in closed if (t.get("pnl_r") or 0) > 0)
    losses = sum(1 for t in closed if (t.get("pnl_r") or 0) < 0)
    sum_r = round(sum(t.get("pnl_r") or 0 for t in closed), 2)
    n = len(closed)
    win_pct = round(100 * wins / n, 1) if n else 0.0
    exp_n = len(experimental)
    exp_sum_r = round(sum(t.get("pnl_r") or 0 for t in experimental), 2)

    # 今日 PnL（closed_time 係今日 HKT）
    today = datetime.now(HKT).strftime("%Y-%m-%d")
    today_r = realized_r_on(closed, today)

    # 格式 C 行：✅/❌ [形態] [TP/SL/Timeout] ±xR
    lines = [_format_c_line(t)
             for t in sorted(closed, key=lambda x: x.get("closed_time") or x.get("close_time") or "")]

    # LIVE 明細行：🔴/🟢 [形態] [方向] @ entry (SL/TP1) float
    stale_live = []
    live_lines = [_live_line(t, spot, stale_live) for t in live]
    exp_live_lines = [_live_line(t, spot, stale_live) for t in exp_live]
    resting_lines = [
        f"{'🧪 ' if _is_experimental(p) else ''}📌 掛單 {_short_pattern(p)} {p.get('direction')} limit @ {p.get('entry')} "
        f"(SL {p.get('stop_loss')} / TP1 {p.get('tp1')}) — "
        f"等咗 {p.get('bars_waited', 0)} 支 bar"
        for p in resting
    ]

    open_live = len(live)
    return {
        "n": n, "wins": wins, "losses": losses, "win_pct": win_pct,
        "sum_r": sum_r, "today_r": today_r, "lines": lines,
        "unverified": sum(t.get("verified") is False for t in history),
        "open_live": open_live, "live_lines": live_lines, "stale_live": stale_live,
        # 2026-10-10 review: the experimental book, kept OUT of the headline.
        "exp_n": exp_n, "exp_sum_r": exp_sum_r,
        "exp_live": len(exp_live), "exp_live_lines": exp_live_lines,
        "resting": len(resting), "resting_lines": resting_lines,
    }


def _short_pattern(t):
    return (t.get("pattern") or "").replace("🚩 ", "").replace("🔺 ", "").replace("🔻 ", "")


def _format_c_line(t):
    """格式 C 一行。Emoji 跟實際入帳嘅 R（Timeout／trail 都可以係正或負），
    label 跟出場方式 —— 唔可以將所有非 TP 嘅結果都寫成 SL。"""
    pnl = t.get("pnl_r") or 0
    result = str(t.get("result") or "")
    emoji = "✅" if pnl > 0 else "❌" if pnl < 0 else "➖"
    if result in ("TP", "Trail"):
        label = "TP"
    elif result.startswith("Timeout"):
        label = "Timeout"
    else:
        label = result or "?"
    return f"{emoji} {_short_pattern(t)} {label} {'+' if pnl >= 0 else ''}{round(pnl, 2)}R"


def _live_line(t, spot, stale_live):
    """One LIVE row; a row whose entry is far from spot is flagged, not floated."""
    pat = _short_pattern(t)
    emoji = "🟢" if "BUY" in str(t.get("direction", "")).upper() else "🔴"
    drift = None
    if spot is not None:
        try:
            entry_v = float(str(t.get("entry")).replace("$", "").replace(",", ""))
            spot_v = float(spot)
            if spot_v > 0:
                drift = abs(entry_v - spot_v) / spot_v
        except (TypeError, ValueError):
            drift = None
    if drift is not None and drift > MAX_ENTRY_DRIFT_PCT:
        stale_live.append({"id": t.get("id"), "entry": t.get("entry"), "drift_pct": round(drift * 100, 1)})
        return (f"{emoji} {pat} {t.get('direction')} @ {t.get('entry')} — "
                f"⚠️ STALE 離現價 {drift * 100:.0f}%（疑似壞數據，唔計浮盈）")
    fp = t.get("floating_pnl")
    fp_txt = f" float {'+' if fp is not None and fp >= 0 else ''}{fp:.2f}" if fp is not None else ""
    return (f"{emoji} {pat} {t.get('direction')} @ {t.get('entry')} "
            f"(SL {t.get('stop_loss')} / TP1 {t.get('tp1')}){fp_txt}")


def _fixed_lot_comparison(trades, *, fixed_only=False):
    """Reprice the same S3 fills at 0.01 lot, scaling the recorded net and cost together."""
    booked, fixed = [], []
    unknown_source = 0
    for t in trades:
        if not isinstance(t, dict) or t.get("verified") is False:
            continue
        sources = (t.get("entry_data_source"), t.get("close_data_source"))
        if any(source not in (None, "tv") for source in sources):
            continue
        try:
            lot, pnl, cost = (float(t[k]) for k in ("lot", "pnl_usd", "cost_usd"))
        except (KeyError, TypeError, ValueError):
            continue  # pre-cost rows are not comparable
        if not all(map(math.isfinite, (lot, pnl, cost))) or lot <= 0 or cost < 0:
            continue
        if fixed_only and (t.get("sizing") != "fixed" or lot != 0.01 or None in sources):
            continue  # a first-level progression trade is NOT a fixed-policy trade
        booked.append(pnl)
        fixed.append(pnl * 0.01 / lot)
        unknown_source += None in sources
    return {"n": len(booked), "booked_usd": round(math.fsum(booked), 2),
            "fixed_usd": round(math.fsum(fixed), 2), "unknown_source": unknown_source}


def martingale_stats():
    d = load_json(os.path.join(REPORT_DIR, "paper_martingale.json"), required=False)
    if not d:
        return None
    n_w = d.get("n_wins", 0)
    n_l = d.get("n_losses", 0)
    n = n_w + n_l
    win_pct = round(100 * n_w / n, 1) if n else 0.0
    trades = d.get("trades") or []
    return {
        "n": n, "wins": n_w, "losses": n_l, "win_pct": win_pct,
        "equity": d.get("equity_usd"), "level": d.get("level"),
        "streak": d.get("longest_loss_streak"),
        "open_lot": (d.get("open") or {}).get("lot"),
        "comparison": _fixed_lot_comparison(trades),
        "fixed_actual": _fixed_lot_comparison(trades, fixed_only=True),
    }


def dedup_check(data, candidates, enabled=True):
    """今日已推送過（push_history.json）同 pattern+direction（entry 差 < 0.4%）→ 剔走。"""
    if not enabled:
        return candidates, []
    today = datetime.now(HKT).strftime("%Y-%m-%d")
    hist = _load_push_history()
    pushed = hist.get(today, [])
    if not pushed:
        return candidates, []
    keep, dup = [], []
    for s in candidates:
        pat = (s.get("pattern") or "").replace("🔺 ", "").replace("🔻 ", "").strip()
        raw_dir = str(s.get("direction") or "")
        clean_dir = raw_dir.split()[-1] if raw_dir.split() else raw_dir
        entry = s.get("entry_price") or 0
        is_dup = False
        for p in pushed:
            if p.get("direction") != clean_dir or (p.get("pattern") or "").strip() != pat:
                continue
            p_entry = p.get("entry")
            if p_entry and entry and abs(entry - p_entry) / max(p_entry, 1) < DEDUP_ENTRY_PCT:
                is_dup = True
                break
        if is_dup:
            dup.append(s)
        else:
            keep.append(s)
    return keep, dup


def _quarantine_corrupt(path):
    """壞檔改名保留（可人手救返）。回傳新路徑；失敗回 None。

    2026-10-19 review fix：原本 stamp 只到秒（`%Y%m%dT%H%M%SZ`），同一秒內
    兩次壞檔（或檔名已存在）`os.replace` 會**靜默覆蓋**上一個隔離檔 →
    頭一份證據消失。加 `%f` 微秒，並集中一處（原本兩個分支各抄一份）。
    """
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    quarantine = f"{path}.corrupt-{stamp}"
    try:
        os.replace(path, quarantine)
        return quarantine
    except Exception:
        return None


def _load_push_history():
    """讀 push_history.json。

    2026-10-19 fix：原本 `load_json(required=False)` 將「檔案唔存在」同
    「檔案存在但解析唔到」當成同一件事（都回 {}）。壞檔回 {} 之後，今次
    record_push 會用一個空 dict 覆寫真檔 → 成個去重歷史無聲清空。
    改為：唔存在 = 真係空（正常）；解析失敗 = 隔離保留 + 大聲報錯。

    2026-10-19 review fix 2：只驗到頂層係 dict 唔夠 —— 若某一日嘅值唔係
    list（例如人手改壞成 `"2026-10-19": {}`），`dedup_check` 會對佢做
    `in` 判斷（永遠 False → 漏去重），`record_push` 會 `dict.append` 直接
    AttributeError。改為逐日驗證：唔係 list 嘅日子丟棄 + 大聲報。
    """
    if not os.path.exists(HISTORY_LOG):
        return {}
    try:
        with open(HISTORY_LOG, encoding="utf-8") as f:
            hist = json.load(f)
    except Exception as e:
        moved = _quarantine_corrupt(HISTORY_LOG)
        print(f"⚠️ push_history 讀取失敗 → 隔離為 {moved or '(隔離失敗，原檔保留)'}: "
              f"{type(e).__name__}: {e}")
        return {}
    if not isinstance(hist, dict):
        moved = _quarantine_corrupt(HISTORY_LOG)
        print(f"⚠️ push_history 唔係 dict → 隔離為 {moved or '(隔離失敗，原檔保留)'}")
        return {}
    bad_days = sorted(k for k, v in hist.items() if not isinstance(v, list))
    if bad_days:
        print(f"⚠️ push_history 有 {len(bad_days)} 日嘅值唔係 list（"
              f"{', '.join(bad_days[:3])}{'…' if len(bad_days) > 3 else ''}）"
              " → 丟棄該日記錄，其餘保留（下次寫入會清走）")
        hist = {k: v for k, v in hist.items() if isinstance(v, list)}
    return hist


def _wa_push_delivered(run_result):
    """True iff Hermes script reports an actual WhatsApp send (see module docstring).

    2026-10-19 review fix（2 個 model 共識）：
      · 原本 `WA_PUSH_SKIPPED` 判斷排喺 `WA_PUSH_SENT` 前面 —— 腳本一旦分幾段
        推送（先 SENT 後 SKIPPED），會當成未送出 → 下個 tick 重推已送出嘅部分。
        改為**以最後一個標記為準**（最後出現嘅標記就係最終結果）。
      · 原本 `WA_PUSH_TRUST_RC` 預設 '1'：rc=0 但**冇任何標記**（舊腳本、
        或腳本靜靜死掉但 rc=0）都會當已送出 → 寫入去重歷史 → 之後真正推送
        被永久擋掉（漏 alert）。改為預設**唔信任** rc：必須見到
        `WA_PUSH_SENT` 才記錄；要舊行為就明設 `WA_PUSH_TRUST_RC=1`。
        （live 嘅 wa_conditional_push.sh 已於同日補上標記，所以預設收緊安全。）
    """
    blob = (run_result.stdout or '') + (run_result.stderr or '')
    last_marker = None
    for marker in ('WA_PUSH_SENT', 'WA_PUSH_SKIPPED'):
        at = blob.rfind(marker)
        if at >= 0 and (last_marker is None or at > last_marker[0]):
            last_marker = (at, marker)
    if last_marker is not None:
        return last_marker[1] == 'WA_PUSH_SENT'
    if run_result.returncode != 0:
        return False
    if os.environ.get('WA_PUSH_TRUST_RC', '0') != '1':
        print('⚠️ 推送 rc=0 但冇 WA_PUSH_SENT／WA_PUSH_SKIPPED 標記 → 唔記錄'
              '（wa_conditional_push.sh 應印標記；要信任 rc 就設 WA_PUSH_TRUST_RC=1）')
        return False
    return True


def record_push(data, candidates):
    """格式 A 推送過嘅 setup 記入 push_history.json。"""
    today = datetime.now(HKT).strftime("%Y-%m-%d")
    hist = _load_push_history()
    today_list = hist.get(today, [])
    for s in candidates:
        raw_dir = str(s.get("direction") or "")
        clean_dir = raw_dir.split()[-1] if raw_dir.split() else raw_dir
        today_list.append({
            "pattern": (s.get("pattern") or "").replace("🔺 ", "").replace("🔻 ", ""),
            "direction": clean_dir,
            "entry": s.get("entry_price"),
            "time": datetime.now(HKT).strftime("%H:%M"),
        })
    hist[today] = today_list
    parent = os.path.dirname(HISTORY_LOG) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".push_history.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, HISTORY_LOG)
        return True
    except OSError as e:
        print(f"⚠️ push_history 寫入失敗: {e}")
        return False
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def build_format_a(data, candidates):
    candidates = [s for s in candidates if price_contract_ok(s)]
    if not candidates:
        return ""
    lines = []
    n = len(candidates)
    lines.append("🚨 HIGH QUALITY SIGNAL — XAUUSD")
    lines.append(f"✅ {n} 個高質量 setup 符合推送條件")
    lines.append("")
    for s in candidates:
        raw_dir = str(s.get("direction") or "")
        # 剝走 emoji 前綴（'🟢 BUY' → 'BUY'）
        clean_dir = raw_dir.split()[-1] if raw_dir.split() else raw_dir
        is_buy = "BUY" in clean_dir.upper()
        emoji = "🟢" if is_buy else "🔴"
        pat = (s.get("pattern") or "").replace("🔺 ", "").replace("🔻 ", "")
        lines.append(f"{emoji} {clean_dir} {pat} {s.get('confidence') or ''}".rstrip())
        prices = SetupPrices.from_setup(s)
        if prices is not None:
            entry, stop, tp1, tp2 = map(price_text, (prices.entry, prices.stop, prices.tp1, prices.tp2))
            s = {**s, **prices.fields()}
        else:
            entry, stop, tp1, tp2 = (_clean_price(s.get(k)) for k in ("entry_price", "stop_loss", "tp1", "tp2"))
        lines.append(f"**入場: ${entry}**")
        lines.append(f"**止損: ${stop}**")
        lines.append(f"**TP1: ${tp1} (1/3)**")
        if tp2:
            # 2026-09-28: momentum-hold 之下 TP2 已經停用（paper_trade 條件短路），
            # 唔可以再寫死「(1/3)」—— 用戶就係睇住呢行以為仲有第二級止賺（真事故）。
            # 讀 producer 出嘅 tp2_active，唔喺呢度自己讀環境變數推導（唔要第四份實作）。
            # ⚠️ 缺欄位時**兩邊都唔主張**：印「(1/3)」= 重演今次事故；印「停用」= 鏡像版
            # 假主張（legacy 之下 TP2 真係會 fire）。所以三態，唔係二態。
            _tp2_active = s.get("tp2_active")
            if _tp2_active is True:
                lines.append(f"**TP2: ${tp2} (1/3)**")
            elif _tp2_active is False:
                lines.append(f"**TP2: ${tp2} — ⚠️ 停用**")
            else:
                lines.append(f"**TP2: ${tp2} (狀態未確認 — 以引擎為準)**")
        # 尾倉計劃（momentum-hold: 餘下 2/3 移動止損；hybrid: SL→BE + trail，
        # TP2 後尾倉 1/3；legacy: 放飛尾倉）—— 由 exit_fields 產生，三個模式都
        # 準確，所以直接照印。
        if s.get("tp3"):
            lines.append(f"**{s.get('tp3')}**")
        lines.append(f"R:R {setup_rr_text(s)} | 入場方式: {s.get('entry_mode')}")
        lines.append(f"⚠️ 預計止損風險: {setup_risk_text(s)}")
        lines.append("")
    lines.append("👉 請手動確認後再入場")
    return "\n".join(lines)


def exit_model_label(data):
    """Status-line exit model. The producer writes `exit_model` into the JSON.

    Do not read MOMENTUM_HOLD_EXIT here. The report process and the engine
    process are not the same, and a missing field must not be printed as
    momentum-hold (that is the mirror of the false-TP2 claim).
    """
    model = data.get("exit_model") if isinstance(data, dict) else None
    if model in ("momentum-hold", "fixed-tp2", "hybrid"):
        return model
    return "未確認（記錄缺 exit_model）"


def build_status(data, gc_note=None, dedup_note=None):
    source = data.get("data_source") or "TradingView"
    m5m15 = m5m15_line(data)
    paper = paper_stats(data.get("price"))
    mart = martingale_stats()

    lines = ["📊 STATUS",
             f"數據源: {source}",
             f"時間: {hkt_now_str()} HKT",
             f"現價: ${data.get('price')}"]
    # Exit model comes from the report JSON, not this process's environment.
    lines.append(f"出場模型: {exit_model_label(data)}"
                 "（以報告 JSON 為準）")
    setups = [s for s in (data.get("setups") or []) if isinstance(s, dict)]
    limits = setups[0].get("entry_controls") if setups else None
    blocked = sum(bool(s.get("entry_block_reason")) for s in setups)
    if isinstance(limits, dict):
        budget = limits.get("risk_usd")
        sizing = f" | 每筆預算 US${budget}（跳空可超額）" if budget is not None else ""
        lines.append(f"主策略入場: {limits.get('policy')}{sizing} | 擋 {blocked} 個 setup")
    elif blocked:
        lines.append("⛔ 新倉設定無效，請檢查分析報告")
    regime = data.get("market_regime")
    if regime in REGIME_LABELS:
        lines.append(f"M30 市況: {REGIME_LABELS[regime]}")
    if m5m15:
        lines.append(m5m15)
    # 正統 paper
    pt = (f"📋 正統: {paper['n']}筆已平倉 ({paper['wins']}W/{paper['losses']}L, "
          f"勝率{paper['win_pct']}%) | total: {paper['sum_r']}R"
          f"{' | Today: ' + str(paper['today_r']) + 'R' if paper['today_r'] else ''}")
    if paper["n"]:
        pt += f" | 每筆 {paper['sum_r']/paper['n']:+.3f}R"
    if paper["open_live"]:
        pt += f" | {paper['open_live']} LIVE"
    lines.append(pt)
    # LIVE 明細行（每倉一行）—— 2026-09-10 用戶要求：淨睇數字唔知個倉係咩
    for ll in paper["live_lines"]:
        lines.append(f"  {ll}")
    # 2026-10-10 review: 上面嘅數只計 live-mirror（`push_suppressed` 假）。
    # 實驗倉（限價模式：live 永遠唔會推，但照 seed 收真 fill）另外一行列明，
    # 唔混入 headline —— 否則「would-be-live 表現」係被污染嘅數。持倉同掛單
    # 一樣：唔計入上面 `N LIVE`。
    if paper.get("exp_n") or paper.get("exp_live"):
        extra = f" | {paper['exp_live']} LIVE" if paper.get("exp_live") else ""
        lines.append(f"🧪 實驗倉（live 唔會推）: {paper['exp_n']}筆已平倉 | "
                     f"total: {paper['exp_sum_r']}R{extra} — 研究用途，唔計入上面勝率")
        for ll in paper.get("exp_live_lines", []):
            lines.append(f"  🧪 {ll}")
    for ll in paper.get("resting_lines", []):
        lines.append(f"  {ll}")
    if paper.get("unverified"):
        lines.append(f"⚠️ {paper['unverified']} 筆 UNVERIFIED，唔計入績效")
    # 壞數據警示（2026-09-14）：LIVE 倉 entry 離現價 >10% ⇒ 唔可以靜靜咁當正常倉
    if paper["stale_live"]:
        ids = ", ".join(str(s.get("id")) for s in paper["stale_live"])
        lines.append(f"⚠️ {len(paper['stale_live'])} 個 LIVE 倉離現價 "
                     f"> {MAX_ENTRY_DRIFT_PCT * 100:.0f}%（{ids}）— 疑似壞數據，請查 paper_trade_log.json")
    # 馬丁
    if mart:
        live_lot = f" | 持倉 {mart['open_lot']} lot" if mart.get("open_lot") else ""
        lines.append(f"📋 S3 累計: {mart['n']}筆已平倉 ({mart['wins']}W/{mart['losses']}L, "
                     f"勝率{mart['win_pct']}%) | equity ${mart['equity']:.2f} | "
                     f"最長連蝕 {mart['streak']}{live_lot}")
        actual = mart.get("fixed_actual") or {}
        if actual.get("n"):
            lines.append(f"  固定 0.01 lot 紙倉: {actual['n']} 筆 | 淨額 ${actual['booked_usd']:+.2f}"
                         f" | 每筆 ${actual['booked_usd']/actual['n']:+.2f}")
        comp = mart.get("comparison")
        if comp and comp["n"] > actual.get("n", 0):
            note = f"（{comp['unknown_source']} 筆來源未記錄）" if comp["unknown_source"] else ""
            lines.append(f"🧪 S3 同樣 {comp['n']} 筆扣成本後：原手數 ${comp['booked_usd']:+.2f}"
                         f" | 固定 0.01 lot 推算 ${comp['fixed_usd']:+.2f}{note}")
    else:
        lines.append("📋 S3: 未有記錄")
    if gc_note:
        lines.append(gc_note)
    if dedup_note:
        lines.append(dedup_note)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None, help="analyze report JSON 路徑")
    ap.add_argument("--no-dedup", action="store_true", help="跳過去重")
    ap.add_argument("--skip-paper", action="store_true", help="唔讀 paper 狀態")
    ap.add_argument("--no-send", action="store_true", help="唔 call wa_conditional_push.sh（測試用）")
    args = ap.parse_args()

    json_path = args.json or os.path.join(REPORT_DIR, f"xauusd_v3_{datetime.now(HKT).strftime('%Y-%m-%d')}.json")
    data = load_json(json_path)
    source = str(data.get("data_source") or "")

    # 1. 數據源完整性：GC=F → 格式 B 唔推（同 8/24 規則，code 化）
    gc_note = None
    if "GC=F" in source or "期貨" in source or "futures" in source:
        gc_note = "⚠️ 數據源: GC=F fallback — 訊號不可靠，僅供參考"

    # 2. 候選 = push_candidates（code 已預濾 cron_push_eligible && !push_suppressed）
    # Check before dedup/send, not only in the text formatter. A stale flag
    # must not make an invalid numeric order suppress the next valid one.
    candidates = [s for s in data.get("push_candidates") or [] if price_contract_ok(s)]
    if gc_note:
        candidates = []  # GC=F fallback 一律唔推

    # 3. 去重
    dedup_note = None
    candidates, dups = dedup_check(data, candidates, enabled=not args.no_dedup)
    if dups:
        s = dups[0]
        dedup_note = (f"⚠️ 同一 {(s.get('pattern') or '').strip()} {s.get('direction')} "
                      f"訊號已推送（entry ${s.get('entry_price')} 微調，非新訊號）")

    # 4. Paper/馬丁狀態（格式 C 行）
    paper = paper_stats(data.get("price"))
    mart = martingale_stats()
    c_lines = list(paper["lines"])
    if args.skip_paper:
        c_lines = []

    # 5. 組裝報告
    out = []
    if c_lines:
        # 格式 C 行置頂（只係報告內容，唔影響推送判定）
        for l in c_lines:
            out.append(l)
        out.append("")
    if candidates and not gc_note:
        out.append(build_format_a(data, candidates))
        out.append("")
        out.append(build_status(data, gc_note, dedup_note))
        # 寫 /tmp/wa_push.txt — wa_conditional_push.sh 會 check push_candidates 先 send
        body = "\n".join(out)
        try:
            with open(WA_PUSH_FILE, "w", encoding="utf-8") as f:
                f.write(body)
        except OSError as e:
            print(f"⚠️ {WA_PUSH_FILE} 寫入失敗: {e}")
        # 格式 A → 自動 call 硬閘（code 層推送，唔經 LLM 判斷）
        #
        # 2026-10-19 fix: 去重記錄由「發送前」搬到「發送成功後」。
        # 原本 record_push() 喺送出之前寫，而送出失敗係 `except: pass` ——
        # 即係發送失敗嘅 setup 已經被當成「推過」，永遠唔會再推，而且冇任何訊號。
        # 語義應該係：記錄 ⟺ 真正送出咗。失敗就唔記錄，下個 tick 重試。
        delivered = False
        if not args.no_send:
            import subprocess
            try:
                r = subprocess.run(
                    ["bash", os.path.expanduser("~/.hermes/scripts/wa_conditional_push.sh"), body],
                    capture_output=True, text=True, timeout=60)
                delivered = _wa_push_delivered(r)
                if not delivered:
                    snippet = (r.stderr or r.stdout or '').strip()[:200]
                    if r.returncode != 0:
                        print(f"⚠️ 推送失敗 (rc={r.returncode}) → 唔記錄，下個 tick 重試: {snippet}")
                    else:
                        print(f"⚠️ 推送未送出（硬閘／無 WA_PUSH_SENT）→ 唔記錄: {snippet}")
            except subprocess.TimeoutExpired:
                print("⚠️ 推送逾時 (60s) → 唔記錄；若訊息可能已送出，下個 tick 可能重複推送")
            except Exception as e:
                print(f"⚠️ 推送例外 → 唔記錄，下個 tick 重試: {type(e).__name__}: {e}")
        else:
            # 2026-10-20 fix（3 個 model co-review 共識，必須 merge 前修）：
            # 乾跑（--no-send）唔可以寫真去重歷史。原本 `delivered = True` 會照行
            # `record_push` → 用 `--no-send` 做 debug／驗 gate 會把當日 setup 寫入
            # push_history.json，之後**真正**推送被 `dedup_check` 當重複擋死 =
            # 靜默漏 alert，而且同「記錄 ⟺ 真正送出咗」直接矛盾。
            # 乾跑只報告「本來會推乜」，唔 call 推送、唔改任何狀態。
            print("ℹ️ --no-send 乾跑：唔 call 推送、唔寫去重歷史（狀態不變）")
        if delivered:
            wrote = record_push(data, candidates)
            if wrote is False:
                print("⚠️ 去重歷史寫入失敗 → 下個 tick 可能重複推送")
    else:
        out.append("⏳ 無符合推送條件的高質量信號")
        if candidates == [] and not gc_note and not dups:
            pass
        out.append("")
        out.append(build_status(data, gc_note, dedup_note))

    print("\n".join(out))


if __name__ == "__main__":
    main()