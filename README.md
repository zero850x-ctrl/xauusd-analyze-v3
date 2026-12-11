# XAUUSD Technical Analysis + Paper Trading Monitor

XAUUSD / 黃金技術分析 + 紙交易監控系統。由 Hermes Agent cron job 驅動，每 5 分鐘分析一次，偵測高質量形態 setup（Bull Flag、Double Bottom、Ascending Triangle 等），推送訊號至 Telegram / WhatsApp，並以紙交易模擬執行、追蹤績效。

## Cron Job 詳情

| 項目 | 值 |
|------|-----|
| Job ID | `904a8f1758b6` |
| Schedule | `*/15 7-23 * * 1-5`（週一至五 07:00–23:00 HKT，每 15 分鐘）|
| Model | `mimo-v2.5` @ `opencode-go` |
| Workdir | `~/.hermes/skills/trading/xauusd-technical-analysis` |
| 報告輸出 | `~/.hermes/cron/output/904a8f1758b6/`（Telegram）|
| 分析 JSON | `~/.hermes/reports/xauusd_v3_YYYY-MM-DD.json` |
| 紙交易 Log | `~/.hermes/reports/paper_trade_log.json` |

### 每輪執行流程

1. **分析**：`analyze_v3.py --json` 生成 setup（形態辨識、趨勢、K線確認、R:R 評級）
2. **新鮮度檢查**：報告檔案超過 5 分鐘 → 停止並回報
3. **讀取 setup**：提取 `setups[]`，只保留**推送閘**通過者 —— `analyze_v3.push_eligible()` = `cron_push_eligible == true` **且** `push_suppressed != true`。報告已預濾成 JSON `push_candidates[]`，cron 只讀呢個 list（唔好自己重新推導）
4. **數據源完整性檢查**（2026-08-24 新增）：
   - `TradingView (OANDA:XAUUSD)`：正常，可推送
   - `Yahoo Finance PAXG-USD (現貨錨定)`：可信，可推送（如實標註）
   - `Yahoo Finance GC=F (紐約期貨)`：**禁止推送**（premium $15-65 會造假訊號）
5. **訊號去重**（2026-08-24 新增）：同一 pattern + 方向、entry 變化 < 0.4% → 視為同一訊號重算，唔再推送
6. **推送**：格式 A（高質量訊號）→ WhatsApp；其他一律靜默
7. **紙交易**：`paper_trade.py` seed LIVE trade、檢查 TP/SL/trail close

### 數據源 Fallback 鏈（2026-08-24 起）

```
TradingView OANDA spot  →  PAXG-USD (yfinance, 現貨錨定, 差 ~$7)  →  GC=F (yfinance, 最後手段)
```

2026-08-24 20:09 事故：TV 連線失敗 → GC=F fallback → 假 Bull Flag $4717
（真實 spot $4655，GC=F premium $52）。加入 PAXG-USD 後，fallback 價同現貨差
< $10，唔會再移位出假訊號。

## Paper Trade Guards

- **Post-spike chase gate**（2026-09-04，mentor 9/1-9/4 sample）：最近 4 條已收市 M30 bar 累計變動 > 3×ATR（`SPIKE_WINDOW_BARS=4` / `SPIKE_ATR_MULT=3.0`，09-08 由 2.0 收緊 — 2.0 會誤擋正常趨勢延續；JSON `post_spike` 輸出命中率供調參）時，追同一方向嘅 setup `post_spike_blocked=true` 唔推送（V 型反彈陷阱 — 9/4 金價急插 4470→4375 後 2 小時內追沽 6 筆全滅 −$2,200+）。反方向（搏反彈）唔 block — 由 counter-trend severity gate 處理。
- **Momentum-hold exit**（2026-09-01，mentor 129-trade sample，merge 2026-09-04）：`MOMENTUM_HOLD_EXIT=1`（default）— TP1 成交後剩餘 2/3 倉位推去 breakeven + 1.5 ATR trail，固定 TP2 退休（贏家可以跑；當時 PAXG 研究 +5.19R vs 固定TP2 +2.41R，呢對數字係研究樣本，唔係而家 `backtest.py` 預設重跑嘅結果）。`MOMENTUM_HOLD_EXIT=0` 還原舊 fixed-TP2 行為。
- **回測出場跟 paper 同一個開關**（2026-10）：`backtest.py` 讀 `MOMENTUM_HOLD_EXIT`，預設 `1`。`=0` 兩邊一齊還原 fixed-TP2、冇 breakeven。2026-10 之前嘅回測（包括 `verify_tp_retest.py` 舊說明，同下面推送閘 PF 1.14／1.20）係 fixed-TP2 引擎出嘅，唔好拎去同而家預設 momentum-hold 嘅重跑直接比。`verify_tp_retest` 唔會自己鎖 `=0`；要重現舊數就要明確設 `MOMENTUM_HOLD_EXIT=0`，結果 JSON 嘅 `_meta.exit_model` 記低實際跑咗邊個。報告 JSON 由 `analyze_v3` 寫 `exit_model`；`xauusd_report.build_status` 只讀呢個欄，唔讀本進程環境變數（缺欄 →「未確認」）。
- **第三種出場模式 hybrid**（2026-11-10）：`EXIT_MODEL=hybrid` — TP1 止賺 1/3 後 SL→BE、trail 由 TP1 起 arm（同 momentum-hold），但固定 TP2 **照樣**止賺 1/3，尾倉 1/3 跟 `TRAIL_STOP_ATR`×ATR（預設 1.5）。`EXIT_MODEL=momentum-hold|fixed-tp2|hybrid` 優先；冇設或者空就跟舊開關 `MOMENTUM_HOLD_EXIT`，所以**預設仍然係 momentum-hold**，現有 cron 唔使改；打錯字 warn + 跟 `MOMENTUM_HOLD_EXIT`，唔會 import crash。paper（`paper_trade.py`）同回測（`backtest.py`，旗由 `analyze_v3` 同一份解析 import）同一套規則，同一支 bar 掂埋 stop 一樣唔准 claim TP2。每張單 seed 時 pin 模型：ledger `exit_model` 係 `true`（momentum-hold）／`false`（fixed-tp2）／`"hybrid"`，舊單格式唔變，之後改 env 唔會追溯改寫已開倉單。⚠️ rollback：hybrid 之前嘅版本將 `"hybrid"` 讀成 truthy，未平倉嘅 hybrid 單會變 momentum-hold 結算（TP2 退休）。顯示：`tp2_active`／`rr_tp2_active` 嘅真值改由 `tp2_is_active()` 出（hybrid → 推送印 `**TP2: $x (1/3)**`），`tp3`／`exit_plan`／法則表講 SL→BE + 尾倉 1/3，報告 JSON 同回測 stats 寫 `exit_model='hybrid'`（stats 另有 `hybrid_exit`），STATUS 照印 `hybrid`。測試 `test_exit_hybrid.py`；`run_tests.sh` 會 `unset EXIT_MODEL`，suite 驗嘅係 code 預設。**證據唔支持切換預設**：730 日 M30（2024-06 → 2026-11）同一批信號逐單配對，hybrid − momentum-hold = −1.15R（partial daily；95% CI −5.37..+1.96）、−1.76R（completed）、−1.18R（legacy daily）；剔走差距最大嗰一單（2024-09-12 Bull Flag 大贏單，TP2 減咗 1.50R）就變 +0.35／−0.26／+0.32R —— 係噪音，唔係 alpha。
- **回測收尾（data-end）係「標價」唔係出場**（2026-10-11，issue #56 Phase 1）：數據行完仲開住嘅單，用 `_mark_open_trades_at_data_end` 按最後一個 close ∓ slippage 標價（`exit_reason='End of data'`），**唔會**再行 stop/TP/BE tail/timeout，亦唔加 `bars_held`。舊版先用一支 H=L=C 嘅假 bar 行一次出場引擎：令最後一支 bar 數兩次（`bars_held` 多 1，可早一支 bar 出 `Timeout`），而且 momentum-hold 下最後一支真 bar 觸 TP1 → BE tail 要下一支 bar 先生效，假 bar 就俾咗呢支「下一支」，記一個市場冇行過嘅 breakeven／`Trailing stop`。呢個**會改尾單 PnL**（breakeven scratch → 按 close 標價），亦令 `exit_reason` 分佈、`avg_bars_held`、最後一支 bar 入場單嘅 `bars_held`（0）改變；所以 2026-10-11 前後嘅回測唔好直接逐單比。最後一支 bar 入場／成交嘅單、同 ATR 係 NaN 嘅最後一支 bar，本來就冇行過 stop 檢查，係刻意（pre-entry wick 唔可以止損）。
- **回測日線預設改 partial**（2026-12-12）：`backtest.py` 嘅日線趨勢／kline 窗口（`BT_DAILY_MODE`）預設由 `legacy`（當日完整日線 = look-ahead，2026-09-12 review 發現）改做 `partial`（已收市日 + 當日 intraday bar 砌出嚟嘅部分 K 線，同 live 一致）。`legacy` 要明示 `BT_DAILY_MODE=legacy`；`BT_DAILY_COMPLETED_ONLY=0` 唔再等於 legacy。用 partial 重跑 2 年 H1 walk-forward，breakout 兩段 E(R) 得 +0.02 ~ +0.05R、PF 0.95–1.02，09-08 嘅「breakout = 真實 edge（PF 1.87／1.94）」唔再成立（`references/daily-lookahead-walkforward-2026-12-12.md`）。2026-12-12 之前用預設跑嘅回測都係 legacy，唔好同新預設直接比。live（`analyze_v3`／`paper_trade`）唔受影響。
- **出場計劃顯示一致性**（2026-09-28）：momentum-hold 之下 TP1 一觸 TP2 即退休（`paper_trade.py` 條件 `not (momentum_hold and tp1_hit)` 短路），但報告仍然三處寫住「TP2 ... 止賺 1/3」（`tp2` 欄、`exit_plan` 自相矛盾、Telegram `**TP2: $x (1/3)**`）—— 用戶據此以為仲有第二級止賺，睇錯風險。修法係抽單一入口 `exit_fields()`（`analyze_v3.py`）產生 `tp2`/`tp3`/`exit_plan` 三個欄，令佢哋**唔可能互相矛盾**；producer 另出機器可讀 `tp2_active` 俾報告層（`xauusd_report.py` 唔自己讀環境變數，避免第四份實作）。報告層係**三態**：`True`→`(1/3)`、`False`→`⚠️ 停用`、缺欄位→「狀態未確認」—— 二態唔夠：印「(1/3)」重演事故，印「停用」係鏡像版假主張（legacy 之下 TP2 真係會 fire）。⚠️ 「停用」係**有界**嘅：實測 gap 開盤跳過 TP1 都會先 register TP1（同一支 bar TP1 先檢查，而 TP1 喺 entry 同 TP2 之間）⇒ TP2 照樣唔 fire；但退化 setup（`tp1 <= 0`）之下 momentum-hold 唔短路，TP2 **真係會 fire**。所以準確講法係「TP1 後唔會 fire」而唔係「永久唔 fire」（test D1b/D1c 釘住兩邊界）。原本 momentum-hold 嘅 trail 距離喺 `paper_trade.py` 係硬編碼 `1.5`；而家顯示同行為都讀 `TRAIL_STOP_ATR`（預設仍然 1.5）。legacy `exit_plan` 唔再講「SL→BE」（嗰步只存在於 momentum-hold），trail 倍數亦唔再寫死 1.5。Markdown 信號表嘅 TP2／TP3 份額跟 `tp2_active`（停用 → 尾倉餘下 2/3；缺欄位 → 未確認），法則表同日誌範本跟 `MOMENTUM_HOLD_EXIT`，唔再無條件印「(1/3)」。`--trail-stop` 會一齊更新 `TRAIL_STOP_ATR` 同 `MOM_HOLD_TRAIL_ATR`。另抽出 `paper_trade._setup_price()` 消滅 4 處重複嘅 inline 抽價表達式（顯示格式一改就會靜靜爆）。測試 `test_exit_plan_display.py`（78 斷言；行為驗證用真 sim、解析驗證用真 helper 對真 setup 逐值比對，唔靠複製品）。
- **出場參數唔再係 dead config**（2026-09-28，同上一條同一類病）：`TRAIL_STOP_ATR`（trail 距離）同 `TRAIL_PROFIT_ATR`（legacy arm 門檻）兩個環境變數**以前完全冇效** —— `paper_trade.py` 喺 momentum-hold 路徑寫死 `1.5`，arm 門檻寫死 `2.0`。改成讀模組常數；`analyze_v3.MOM_HOLD_TRAIL_ATR = TRAIL_STOP_ATR`（顯示直接引用行為來源，唔可以再各自寫死一個數而無人發覺）。⚠️ 單獨一句 `MOM_HOLD_TRAIL_ATR == TRAIL_STOP_ATR` 係**假守衛**（default 之下兩邊都係 1.5，寫死數字一樣 pass）—— 另加 source 守衛釘住「係引用，唔係寫死」。`_env_float()` 提升成兩個模組共用契約並加 `allow_zero`：`nan`/`inf`/負值**唔可以**靜默接受（`nan` 令所有比較變 False ⇒ 止損永遠唔觸發；`inf` 令規則永遠觸發；`0×ATR` trail = 即時止損，唔係「停用」），無效值一律 warn + 用預設 —— `analyze_v3` 係 cron signal producer，一個 typo 令 import crash 就等於**完全冇信號**。兩模組嘅 `_env_float` 用**逐個壞值真 call 對比**（行為守衛，唔係對比源碼字面，改寫法繞唔過）。
- **`rr_tp2` 唔可以係「永遠唔會實現嘅回報風險比」**（2026-09-28）：momentum-hold 之下 TP2 唔會 fire，但 5 個 setup 生產點照出 `rr_tp2`，markdown 表亦無條件印 `R:R TP2 = x:1`。修法同 `tp2` 一致：生產點加 `rr_tp2_active`（真值同 `tp2_active` 一樣由 `tp2_is_active()` 出），markdown 改用可測 helper `rr_tp2_cell()` **三態**（生效／停用／未確認）。`rr_tp2` **唔入推送閘**（`_quality_from_rr` 收但唔用）—— 呢個係純顯示修正，冇改推送或下單行為。
- **Anti-martingale**（方案 C，2026-09-03）：同一 UTC 日內 **3+ 連續虧損**（`ANTI_MART_LOSS_LIMIT=3`；09-04 曾放寬至 5，09-08 review 發現 5 係 dead config — `MAX_DAILY_LOSS_R=3` 永遠先觸發 — 故收回 3）先觸發，之後所有 volume > 0.01 嘅 setup 拒絶（0.01 lot 照入）；贏一注或過 UTC 午夜自動解除。跨日虧損唔算連續（原版數晒成個 history 會死鎖）
- **Traded-range 驗證**：GC=F close 超出實際 OHLC traded range → 標記 `UNVERIFIED`，唔計入績效
- **Series-basis 驗證**：GC=F 最新 close vs spot 超過 `GC_F_BASIS_FAIL_USD=40` → `UNVERIFIED`，保持 LIVE
- **Anti-stacking**：相反方向禁止；同方向最多 `SAME_DIR_MAX_CONCURRENT=3`（2026-09-04 放寬至 3）。**金字塔規則**（2026-09-08）：第 3 注起要求至少一張同方向 LIVE 浮盈 ≥ `PYRAMID_MIN_R=1.0`R（`PYRAMID_FREE_TRANCHES=2`）— 只可加注贏家，唔可溝貨
- **S3 馬丁 paper sim**（2026-09-08 修正）：入場價改用 cron tick 現價（唔係信號 bar close — 該 close 早於分析最多 10 分鐘，係 look-ahead）；每 oz 扣 `MART_COST_PER_OZ=0.30` 點差成本；第 3 級輸完重設回級 1（`MART_RESET_AFTER_MAX=True`，之前會無限停留 0.04）
- **Momentum-hold 續算**（2026-09-08）：`check_outcomes` 每次 cron 持久化 `sim_state`（tp1_hit / trail_stop / r_tp1 …）；若 M30 bar window 唔夠追溯到 seed bar，由持久化狀態續算，唔會忘記 TP1/BE 而喺 −1R 平倉
- **SL floor**：`SL_MIN_ATR_MULT=0.8`（2026-08-22 由 0.5 提高，減少 noise stop-out）
- **Seed dedup**（2026-08-24 / PR #28）：同 pattern+direction+entry_mode 已 LIVE（任何日）或今日 CLOSED → skip；trade ID 用 trades+history max suffix +1
- **推送閘 vs 紀律閘（2026-09-24，唔可以互換）**：兩個唔同問題，各自一個入口 ——
  - `analyze_v3.push_eligible(setup)` = **推送閘**：「會被推去 WhatsApp／Hermes 嗎」。報告層（`push_candidates[]`）、cron、**回測**一律讀呢個。
  - `analyze_v3.cron_push_eligible(setup)` = **紀律閘**：「可執行嗎」。`paper_trade.py` seed 讀呢個。
  兩者刻意唔一致：四個限價模式（`boundary`/`pullback`/`fib`/`fib0786`）經 2026-09-08 walk-forward 裁決**唔推送**（真 fill 後 0-15% 勝率、近乎零成交；**09-08 之前係有推**，真 fill 樣本正係嗰時累積），但**照樣 seed** 去累積三個月真 fill 樣本。唔好「順手對齊」—— 對齊 seeding 就等於放棄嗰批樣本。
  事故：`backtest.py` 原本只讀 `cron_push_eligible`，漏咗 `push_suppressed` ⇒ 回測 trade 咗現行策略唔推嘅限價單。同一 6 個月實測：**97 單／勝率 45.4%／PF 1.14（舊）vs 82 單／53.7%／PF 1.20（修好後）** —— 15 單（15%）係推唔到嘅。呢對 PF 係當時 fixed-TP2 回測引擎出嘅，只說明推送閘，唔係而家 momentum-hold 預設嘅績效。⚠️ n=15 本身喺**噪音範圍**，呢個修嘅價值係 **fidelity**（回測要 mirror live 實際會推嘅嘢），**唔係 alpha 證據**，唔好引用嚟講「回測變好」。缺口會傳染全部經 `run_backtest` 嘅 harness（`yearly_breakdown`、`analyze_entry_split`、`walkforward_*`、`reconcile_boundary`、`verify_*`）。回歸保護 = `test_backtest_push_gate_parity.py`（fixture `testdata/push_gate/`，唔靠 `~/.hermes/reports`）。回測 mirror **現行**推送政策，唔係 09-08 之前嘅日曆。研究限價模式要設 `LIMIT_MODE_PUSH=1`（`walkforward_mode_analysis`、`reconcile_boundary`、`walkforward_trace`、`analyze_entry_split`）。`trades_5y.json` / `entry_split.json` / `yearly_breakdown.json` 係閘之前嘅 dump（見 `research_artifacts_provenance.json`），唔好當現行 live-mirror。
- **Ledger provenance（2026-09-24，未完成 — follow-up）**：`push_suppressed` 已經寫入 paper trade 記錄，但**統計仍然混軌**。因為 seeding 刻意唔受 suppression 影響，ledger 同時裝住「live 會推」同「live 唔會推（實驗）」兩個 population；任何人將 paper 績效讀做 would-be-live 表現，數字都係污染嘅（同上面 backtest 事故係同一種病，只係搬咗去 ledger）。**待做**：所有 ledger 統計雙軌 —— per-mode 裁決讀 `experimental`（`push_suppressed=True`），aggregate 績效讀 `live_mirror`。

## 已知事故記錄

- 2026-08-10：GC=F rollover premium $60 → 假 close（已加 traded-range guard）
- 2026-08-21：假 Double Bottom TP +1.8R（history[] 已 purge）
- 2026-08-24 20:09：GC=F fallback 推假 Bull Flag $4717（已加 PAXG fallback + cron 停推規則）

## 快速開始

```bash
# 完整分析（JSON）
python3 analyze_v3.py --json --output ~/.hermes/reports/xauusd_v3_$(date +%Y-%m-%d).json

# 紙交易全循環（seed + check）
python3 paper_trade.py

# 歷史 backtest
python3 paper_trade.py --backtest

# Guard 離線測試（單一檔；全部測試請用下面嘅 run_tests.sh）
python3 scripts/test_paper_trade_guards.py

# 全部測試 —— 掃 repo root 同 scripts/ 兩邊
bash run_tests.sh
```
> 跑測試一律用 `bash run_tests.sh`（唔好自己 `python3 test_*.py`：root glob 會漏晒 `scripts/` 嗰批 stacking / seed / path-overlay 斷言）。exit 0 = 全部 test pass 而且 run 期間冇 test 寫到 `~/.hermes/reports/*.json`。