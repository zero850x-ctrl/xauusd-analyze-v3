# XAUUSD Technical Analysis + Paper Trading Monitor

XAUUSD / 黃金技術分析 + 紙交易監控系統。由 Hermes cron job 驅動，偵測形態 setup（Bull Flag、Double Bottom、Ascending Triangle 等），推送訊號至 Telegram / WhatsApp，並以紙交易模擬執行、追蹤績效。

## Cron Job 詳情

| 項目 | 值 |
|------|-----|
| Job ID | `904a8f1758b6` |
| Schedule | 以實際 job 設定為準；報價有效期同執行間隔係兩回事 |
| 執行方式 | no-agent script |
| Workdir | `~/.hermes/skills/trading/xauusd-technical-analysis` |
| 報告輸出 | `~/.hermes/cron/output/904a8f1758b6/`（Telegram）|
| 分析 JSON | `~/.hermes/reports/xauusd_v3_YYYY-MM-DD.json` |
| 紙交易 Log | `~/.hermes/reports/paper_trade_log.json` |
| S3 獨立帳簿 | `~/.hermes/reports/paper_martingale.json` |

部署時要將 `xauusd_accounting.py`、`xauusd_diagnostics.py` 同 `analyze_v3.py`、`paper_trade.py`、`xauusd_report.py`、`backtest.py` 放喺同一目錄。前兩個模組分別提供帳務／手數計算同入場診斷。`walkforward_entry.py`、`replay_controls.py`、`xauusd_entry.py` 同 `replay_entries.py` 只供離線研究，cron 唔需要執行。

### 每輪執行流程

1. **分析**：`analyze_v3.py --json` 生成 setup、模型、報告時間同報價來源。`--json --output name.json` 同時保留 `name.md`，唔會互相覆蓋。
2. **新鮮度檢查**：外層推送流程嘅檔案檢查同 paper 嘅報價檢查分開；新寫入嘅檔案仍可能係舊行情。
3. **讀取 setup**：提取 `setups[]`，只保留**推送閘**通過者 —— `analyze_v3.push_eligible()` = `cron_push_eligible == true` **且** `push_suppressed != true`。報告已預濾成 JSON `push_candidates[]`，cron 只讀呢個 list（唔好自己重新推導）
4. **數據源完整性檢查**（2026-08-24 新增）：
   - `TradingView (OANDA:XAUUSD)`：正常，可推送
   - `Yahoo Finance PAXG-USD (現貨錨定)`：報告可推送（如實標註），唔可以當 OANDA 成交價
   - `Yahoo Finance GC=F (紐約期貨)`：**禁止推送**（premium $15-65 會造假訊號）
5. **訊號去重**（2026-08-24 新增）：同一 pattern + 方向、entry 變化 < 0.4% → 視為同一訊號重算，唔再推送
6. **推送**：格式 A（高質量訊號）→ WhatsApp；其他一律靜默
7. **紙交易**：`paper_trade.py` 先用獨立 M30 資料檢查掛單同持倉，再按報告開新倉及處理 S3。報告過期唔會阻止檢查已有紙倉。

### 數據源 Fallback 鏈（2026-08-24 起）

```
TradingView OANDA spot  →  PAXG-USD (yfinance, 現貨錨定, 差 ~$7)  →  GC=F (yfinance, 最後手段)
```

2026-08-24 20:09 事故：TV 連線失敗 → GC=F fallback → 假 Bull Flag $4717
（真實 spot $4655，GC=F premium $52）。PAXG-USD 亦有基差，唔可以用一個市場入、另一個市場出嚟計 PnL。

## Paper Trade Guards

- **來源及時鐘**：新紙倉、掛單報價成交、S3／影子倉開平只接受 TradingView OANDA:XAUUSD 嘅正數現價（以 `intraday_source` 為先）。`generated_at` 必須可讀、唔可以超前多過 1 分鐘，最多 `XAUUSD_MAX_REPORT_AGE_MIN` 分鐘前（預設 10）。新報告另驗 `price_bar_time`：提供現價嘅 M30 開始時間最多 30 + 10 分鐘前；舊報告缺欄只驗報告時間。S3 開倉另驗 M15 來源同新報告嘅 `bar_time_utc`，只用最近已收市一支。重跑同一報告唔會縮短 10 分鐘持倉期。已開倉嘅 staged exit 同掛單嘅 M30 成交另有 `tv` 來源及 ±90 分鐘時鐘檢查。
- **模型同手數**：新紙倉、掛單及 `paper_trade.py --backtest` 以報告 JSON `exit_model` 為準，缺欄先用 process 預設；未知模型拒開。成交及重播沿用原模型。`risk_amount` 係每盎司價差，`risk_usd = abs(entry_price − stop_loss) × recommended_volume × 100`。例如 0.02 lot、價差 $10，預計止損風險 US$20，未計滑點、跳空同成本，唔係保證上限。
- **每日止蝕**：正統同實驗倉分開計。只計可信已平倉，按 `closed_time` 入帳日（HKT，唔係開倉日）加總，同一 ID 只計一次。舊記錄兼容 `close_time`，冇兩者先用 `seeded_date`。每本帳 `Today ≤ −3R` 就暫停該帳新倉／掛單成交，唔會強平現有倉，亦唔係 S3 嘅美元止蝕。格式 C 嘅 ✅／❌／➖ 跟實際入帳 R 正負。
- **Post-spike chase gate**（2026-09-04，mentor 9/1-9/4 sample）：最近 4 條已收市 M30 bar 累計變動 > 3×ATR（`SPIKE_WINDOW_BARS=4` / `SPIKE_ATR_MULT=3.0`，09-08 由 2.0 收緊 — 2.0 會誤擋正常趨勢延續；JSON `post_spike` 輸出命中率供調參）時，追同一方向嘅 setup `post_spike_blocked=true` 唔推送（V 型反彈陷阱 — 9/4 金價急插 4470→4375 後 2 小時內追沽 6 筆全滅 −$2,200+）。反方向（搏反彈）唔 block — 由 counter-trend severity gate 處理。
- **Momentum-hold exit**（2026-09-01，mentor 129-trade sample，merge 2026-09-04）：`MOMENTUM_HOLD_EXIT=1`（default）— TP1 成交後剩餘 2/3 倉位推去 breakeven + 1.5 ATR trail，固定 TP2 退休（贏家可以跑；當時 PAXG 研究 +5.19R vs 固定TP2 +2.41R，呢對數字係研究樣本，唔係而家 `backtest.py` 預設重跑嘅結果）。`MOMENTUM_HOLD_EXIT=0` 還原舊 fixed-TP2 行為。
- **回測出場跟 paper 同一個開關**（2026-10）：`backtest.py` 讀 `MOMENTUM_HOLD_EXIT`，預設 `1`。`=0` 兩邊一齊還原 fixed-TP2、冇 breakeven。2026-10 之前嘅回測（包括 `verify_tp_retest.py` 舊說明，同下面推送閘 PF 1.14／1.20）係 fixed-TP2 引擎出嘅，唔好拎去同而家預設 momentum-hold 嘅重跑直接比。`verify_tp_retest` 唔會自己鎖 `=0`；要重現舊數就要明確設 `MOMENTUM_HOLD_EXIT=0`，結果 JSON 嘅 `_meta.exit_model` 記低實際跑咗邊個。報告 JSON 由 `analyze_v3` 寫 `exit_model`；`xauusd_report.build_status` 只讀呢個欄，唔讀本進程環境變數（缺欄 →「未確認」）。
- **第三種出場模式 hybrid**（2026-11-10）：`EXIT_MODEL=hybrid` — TP1 止賺 1/3 後 SL→BE、trail 由 TP1 起 arm（同 momentum-hold），但固定 TP2 **照樣**止賺 1/3，尾倉 1/3 跟 `TRAIL_STOP_ATR`×ATR（預設 1.5）。`EXIT_MODEL=momentum-hold|fixed-tp2|hybrid` 優先；冇設或者空就跟舊開關 `MOMENTUM_HOLD_EXIT`，所以**預設仍然係 momentum-hold**，現有 cron 唔使改；打錯字 warn + 跟 `MOMENTUM_HOLD_EXIT`，唔會 import crash。paper（`paper_trade.py`）同回測（`backtest.py`，旗由 `analyze_v3` 同一份解析 import）同一套規則，同一支 bar 掂埋 stop 一樣唔准 claim TP2。每張單 seed 時 pin 模型：ledger `exit_model` 係 `true`（momentum-hold）／`false`（fixed-tp2）／`"hybrid"`，舊單格式唔變，之後改 env 唔會追溯改寫已開倉單。⚠️ rollback：hybrid 之前嘅版本將 `"hybrid"` 讀成 truthy，未平倉嘅 hybrid 單會變 momentum-hold 結算（TP2 退休）。顯示：`tp2_active`／`rr_tp2_active` 嘅真值改由 `tp2_is_active()` 出（hybrid → 推送印 `**TP2: $x (1/3)**`），`tp3`／`exit_plan`／法則表講 SL→BE + 尾倉 1/3，報告 JSON 同回測 stats 寫 `exit_model='hybrid'`（stats 另有 `hybrid_exit`），STATUS 照印 `hybrid`。測試 `test_exit_hybrid.py`；`run_tests.sh` 會 `unset EXIT_MODEL`，suite 驗嘅係 code 預設。**證據唔支持切換預設**：730 日 M30（2024-06 → 2026-11）同一批信號逐單配對，hybrid − momentum-hold = −1.15R（partial daily；95% CI −5.37..+1.96）、−1.76R（completed）、−1.18R（legacy daily）；剔走差距最大嗰一單（2024-09-12 Bull Flag 大贏單，TP2 減咗 1.50R）就變 +0.35／−0.26／+0.32R —— 係噪音，唔係 alpha。
- **回測收尾（data-end）係「標價」唔係出場**（2026-10-11，issue #56 Phase 1）：數據行完仲開住嘅單，用 `_mark_open_trades_at_data_end` 按最後一個 close ∓ slippage 標價（`exit_reason='End of data'`），**唔會**再行 stop/TP/BE tail/timeout，亦唔加 `bars_held`。舊版先用一支 H=L=C 嘅假 bar 行一次出場引擎：令最後一支 bar 數兩次（`bars_held` 多 1，可早一支 bar 出 `Timeout`），而且 momentum-hold 下最後一支真 bar 觸 TP1 → BE tail 要下一支 bar 先生效，假 bar 就俾咗呢支「下一支」，記一個市場冇行過嘅 breakeven／`Trailing stop`。呢個**會改尾單 PnL**（breakeven scratch → 按 close 標價），亦令 `exit_reason` 分佈、`avg_bars_held`、最後一支 bar 入場單嘅 `bars_held`（0）改變；所以 2026-10-11 前後嘅回測唔好直接逐單比。最後一支 bar 入場／成交嘅單、同 ATR 係 NaN 嘅最後一支 bar，本來就冇行過 stop 檢查，係刻意（pre-entry wick 唔可以止損）。
- **回測日線預設改 partial**（2026-12-12）：`backtest.py` 嘅日線趨勢／kline 窗口（`BT_DAILY_MODE`）預設由 `legacy`（當日完整日線 = look-ahead，2026-09-12 review 發現）改做 `partial`（已收市日 + 當日 intraday bar 砌出嚟嘅部分 K 線，同 live 一致）。`legacy` 要明示 `BT_DAILY_MODE=legacy`；`BT_DAILY_COMPLETED_ONLY=0` 唔再等於 legacy。用 partial 重跑 2 年 H1 walk-forward，breakout 兩段 E(R) 得 +0.02 ~ +0.05R、PF 0.95–1.02，09-08 嘅「breakout = 真實 edge（PF 1.87／1.94）」唔再成立（`references/daily-lookahead-walkforward-2026-12-12.md`）。2026-12-12 之前用預設跑嘅回測都係 legacy，唔好同新預設直接比。live（`analyze_v3`／`paper_trade`）唔受影響。
- **出場計劃顯示一致性**（2026-09-28）：momentum-hold 之下 TP1 一觸 TP2 即退休（`paper_trade.py` 條件 `not (momentum_hold and tp1_hit)` 短路），但報告仍然三處寫住「TP2 ... 止賺 1/3」（`tp2` 欄、`exit_plan` 自相矛盾、Telegram `**TP2: $x (1/3)**`）—— 用戶據此以為仲有第二級止賺，睇錯風險。修法係抽單一入口 `exit_fields()`（`analyze_v3.py`）產生 `tp2`/`tp3`/`exit_plan` 三個欄，令佢哋**唔可能互相矛盾**；producer 另出機器可讀 `tp2_active` 俾報告層（`xauusd_report.py` 唔自己讀環境變數，避免第四份實作）。報告層係**三態**：`True`→`(1/3)`、`False`→`⚠️ 停用`、缺欄位→「狀態未確認」—— 二態唔夠：印「(1/3)」重演事故，印「停用」係鏡像版假主張（legacy 之下 TP2 真係會 fire）。⚠️ 「停用」係**有界**嘅：實測 gap 開盤跳過 TP1 都會先 register TP1（同一支 bar TP1 先檢查，而 TP1 喺 entry 同 TP2 之間）⇒ TP2 照樣唔 fire；但退化 setup（`tp1 <= 0`）之下 momentum-hold 唔短路，TP2 **真係會 fire**。所以準確講法係「TP1 後唔會 fire」而唔係「永久唔 fire」（test D1b/D1c 釘住兩邊界）。原本 momentum-hold 嘅 trail 距離喺 `paper_trade.py` 係硬編碼 `1.5`；而家顯示同行為都讀 `TRAIL_STOP_ATR`（預設仍然 1.5）。legacy `exit_plan` 唔再講「SL→BE」（嗰步只存在於 momentum-hold），trail 倍數亦唔再寫死 1.5。Markdown 信號表嘅 TP2／TP3 份額跟 `tp2_active`（停用 → 尾倉餘下 2/3；缺欄位 → 未確認），法則表同日誌範本跟 `MOMENTUM_HOLD_EXIT`，唔再無條件印「(1/3)」。`--trail-stop` 會一齊更新 `TRAIL_STOP_ATR` 同 `MOM_HOLD_TRAIL_ATR`。另抽出 `paper_trade._setup_price()` 消滅 4 處重複嘅 inline 抽價表達式（顯示格式一改就會靜靜爆）。測試 `test_exit_plan_display.py`（78 斷言；行為驗證用真 sim、解析驗證用真 helper 對真 setup 逐值比對，唔靠複製品）。
- **出場參數唔再係 dead config**（2026-09-28，同上一條同一類病）：`TRAIL_STOP_ATR`（trail 距離）同 `TRAIL_PROFIT_ATR`（legacy arm 門檻）兩個環境變數**以前完全冇效** —— `paper_trade.py` 喺 momentum-hold 路徑寫死 `1.5`，arm 門檻寫死 `2.0`。改成讀模組常數；`analyze_v3.MOM_HOLD_TRAIL_ATR = TRAIL_STOP_ATR`（顯示直接引用行為來源，唔可以再各自寫死一個數而無人發覺）。⚠️ 單獨一句 `MOM_HOLD_TRAIL_ATR == TRAIL_STOP_ATR` 係**假守衛**（default 之下兩邊都係 1.5，寫死數字一樣 pass）—— 另加 source 守衛釘住「係引用，唔係寫死」。`_env_float()` 提升成兩個模組共用契約並加 `allow_zero`：`nan`/`inf`/負值**唔可以**靜默接受（`nan` 令所有比較變 False ⇒ 止損永遠唔觸發；`inf` 令規則永遠觸發；`0×ATR` trail = 即時止損，唔係「停用」），無效值一律 warn + 用預設 —— `analyze_v3` 係 cron signal producer，一個 typo 令 import crash 就等於**完全冇信號**。兩模組嘅 `_env_float` 用**逐個壞值真 call 對比**（行為守衛，唔係對比源碼字面，改寫法繞唔過）。
- **`rr_tp2` 唔可以係「永遠唔會實現嘅回報風險比」**（2026-09-28）：momentum-hold 之下 TP2 唔會 fire，但 5 個 setup 生產點照出 `rr_tp2`，markdown 表亦無條件印 `R:R TP2 = x:1`。修法同 `tp2` 一致：生產點加 `rr_tp2_active`（真值同 `tp2_active` 一樣由 `tp2_is_active()` 出），markdown 改用可測 helper `rr_tp2_cell()` **三態**（生效／停用／未確認）。`rr_tp2` **唔入推送閘**（`_quality_from_rr` 收但唔用）—— 呢個係純顯示修正，冇改推送或下單行為。
- **Anti-martingale**：同一 HKT 日內 3 次連續虧損（`ANTI_MART_LOSS_LIMIT=3`）後拒絕 volume > 0.01 嘅 setup；較小手數仍要過每日止蝕等檢查。
- **成交驗證**：非現貨或無法核實嘅 M30 行情唔會平倉或更新 trail，保留 LIVE 等下次現貨資料。`verified=false` 嘅歷史記錄唔計入績效。
- **Anti-stacking**：相反方向禁止；同方向最多 `SAME_DIR_MAX_CONCURRENT=3`（2026-09-04 放寬至 3）。**金字塔規則**（2026-09-08）：第 3 注起要求至少一張同方向 LIVE 浮盈 ≥ `PYRAMID_MIN_R=1.0`R（`PYRAMID_FREE_TRANCHES=2`）— 只可加注贏家，唔可溝貨
- **S3 紙倉**：新倉預設固定 **0.01 lot**，連蝕唔加碼。舊倉按原手數結算，唔會重寫舊單或清零累計盈虧。只有明確設 `MART_FIXED_LOT=0` 先重啟三級實驗（0.01 → 0.02 → 0.04，最高級再輸就重設）。用 cron tick 現價入場，唔倒填信號 bar close；每 oz 扣 `MART_COST_PER_OZ=0.30`。固定手數只限制加碼風險，唔保證轉盈。
- **S3 手數對照**：STATUS 分開顯示累計、明確記為固定手數並有現貨來源同成本記錄嘅紙倉、以及同樣成交折算至 0.01 lot 嘅推算。推算排除明確異源、未驗證及缺成本記錄，另標示來源未知筆數。新 S3／影子倉嘅 `quote_path` 只量度開倉後逐個有效報價（包括平倉）觀察到嘅最大毛浮盈／毛浮虧（美元），唔係 K 線內極值；S3 冇初始止損，唔混入主策略 R。
- **Momentum-hold 續算**（2026-09-08）：`check_outcomes` 每次 cron 持久化 `sim_state`（tp1_hit / trail_stop / r_tp1 …）；若 M30 bar window 唔夠追溯到 seed bar，由持久化狀態續算，唔會忘記 TP1/BE 而喺 −1R 平倉
- **SL floor**：`SL_MIN_ATR_MULT=0.8`（2026-08-22 由 0.5 提高，減少 noise stop-out）
- **Seed dedup**（2026-08-24 / PR #28）：同 pattern+direction+entry_mode 已 LIVE（任何日）或今日 CLOSED → skip；trade ID 用 trades+history max suffix +1
- **推送閘 vs 紀律閘（2026-09-24，唔可以互換）**：兩個唔同問題，各自一個入口 ——
  - `analyze_v3.push_eligible(setup)` = **推送閘**：「會被推去 WhatsApp／Hermes 嗎」。報告層（`push_candidates[]`）、cron、**回測**一律讀呢個。
  - `analyze_v3.cron_push_eligible(setup)` = **紀律閘**：「可執行嗎」。`paper_trade.py` seed 讀呢個。
  兩者刻意唔一致：四個限價模式（`boundary`/`pullback`/`fib`/`fib0786`）預設**唔推送**，只收集紙倉成交。舊版 `pullback`／`fib` 曾受狀態文字或不足 1R 嘅 TP1 阻擋，舊樣本成交少唔代表市場從未觸價。
  事故：`backtest.py` 原本只讀 `cron_push_eligible`，漏咗 `push_suppressed` ⇒ 回測 trade 咗現行策略唔推嘅限價單。同一 6 個月實測：**97 單／勝率 45.4%／PF 1.14（舊）vs 82 單／53.7%／PF 1.20（修好後）** —— 15 單（15%）係推唔到嘅。呢對 PF 係當時 fixed-TP2 回測引擎出嘅，只說明推送閘，唔係而家 momentum-hold 預設嘅績效。⚠️ n=15 本身喺**噪音範圍**，呢個修嘅價值係 **fidelity**（回測要 mirror live 實際會推嘅嘢），**唔係 alpha 證據**，唔好引用嚟講「回測變好」。缺口會傳染全部經 `run_backtest` 嘅 harness（`yearly_breakdown`、`analyze_entry_split`、`walkforward_*`、`reconcile_boundary`、`verify_*`）。回歸保護 = `test_backtest_push_gate_parity.py`（fixture `testdata/push_gate/`，唔靠 `~/.hermes/reports`）。回測 mirror **現行**推送政策，唔係 09-08 之前嘅日曆。研究限價模式要設 `LIMIT_MODE_PUSH=1`（`walkforward_mode_analysis`、`reconcile_boundary`、`walkforward_trace`、`analyze_entry_split`）。`trades_5y.json` / `entry_split.json` / `yearly_breakdown.json` 係閘之前嘅 dump（見 `research_artifacts_provenance.json`），唔好當現行 live-mirror。
- **分帳**：`push_suppressed=true` 係實驗倉；其他（包括缺欄舊單）歸入正統。勝率、每日止蝕、冷卻、疊倉及連蝕分開計；訊號去重同交易 ID 仍共用。正統係「符合推送政策」嘅紙倉，唔等於實際送達或真錢成交。
- **限價實驗**：`pullback`／`fib` 要實際觸價；`boundary` 止損向外取整，符合 0.8 ATR 下限。Fib TP1 取結構端點同 1R 較近者，低過 1R 仍然唔合格。只有通過紀律閘、已有入場價但未觸價嘅 `boundary`／`fib0786` 先寫入 `pending`。其後同訊號報價觸及原價，或之後已收市嘅 M30 觸價（BUY 睇 low、SELL 睇 high），重驗紀律先成交。成交 bar 同時穿 SL 就按跳空及滑點計止損，唔計同 bar TP。等滿 48 支已評估 bar 到期；窗口截斷無法核實成交就取消。結果記入 `pending_history`，未成交唔計勝率。

### 新單方向及美元風險預算（預設不啟用）

只影響主策略新訊號，包括新實驗掛單；唔改現有倉、已掛單嘅成交條款、舊帳或 S3。分析程式同紙倉應用相同設定；紙倉及單份報告重播會重新計算，取報告 `entry_controls` 同本機限制之中較嚴一方。設定錯誤、手數步長互不兼容或預算買唔到最小單位就拒開，唔會自動放寬或向上取整。

- `XAUUSD_ENTRY_POLICY=baseline` 沿用原閘。`long_only` 拒絕 SELL；`strict_sell` 保留原 BUY，SELL 必須係已跌穿嘅 `breakout`、D1 同 H1 都係 `BEARISH`、`breakout_distance_atr` 喺 `[0, 0.5]`。中性、已收復跌穿位、追價或缺資料均唔沽。全部規則只可以收窄原入場條件。
- 唔設 `XAUUSD_RISK_USD` 就沿用分級手數；啟用時設正數（例如 `20`），空字串同 `0` 都係無效設定。`XAUUSD_LOT_STEP` 預設 `0.01`，係預算模式下嘅最小入場量及步長，要按經紀商規格確認。每筆手數 = `min(原手數, 預算 / ((入場至止損價差 + 0.30) × 100))` 再向下取整至步長。唔為用盡預算加碼。例：$10 價差、0.02 lot、US$20 預算 → 0.01 lot，`risk_usd` 為 $10，另記 `planned_loss_usd` 為 $10.30（預留進出各 $0.15/oz）。`risk_amount` 仍然係每盎司價差。
- 呢個係**逐筆計劃風險**，唔係組合或保證止蝕額。跳空可以超額；回測分段止賺仍以理論 1/3 計，冇模擬經紀商平倉步長。紙倉沿用報告價入場，風控仍會預留雙邊滑點。唔好將帳簿上嘅 R 當成固定 $20。

### 回測對照（唔改 cron）

`backtest.py` 預設保留舊基準：`BT_DAILY_MODE=legacy` 會睇到當日完整日線，有前視偏差。比較策略時用 `BT_DAILY_MODE=partial`，只用當刻已見嘅即日資料。以下選項預設關閉，逐項比較時保持同一批行情、成本、併發設定同出場模型：

- `BT_PAPER_INPUTS=1`：用自適應 swing lookback 同鎖定 setup ATR，唔代表成交價或整個流程等同 paper。
- `BT_REQUIRE_TREND=1`：D1／H1 至少一個方向明確支持交易，另一個唔可以相反。
- `BT_DELAY_TRAIL=1`：hybrid／momentum-hold 照於 TP1 保本，等收市浮盈達 `TRAIL_PROFIT_ATR`（預設 2 ATR）先再收緊 trail。

### 入場診斷

`xauusd_diagnostics.py --paper` 只讀帳簿，分開正統同實驗倉。`backtest.py --entry-stats` 顯示同一套統計，回測 JSON 嘅 `entry_diagnostics` 亦有結果。按形態、時段、方向、市況分別列出樣本數、淨 R、每筆期望值、勝率同曾達 +1R 比例。期望值 = 合計淨 R ÷ 已平倉筆數（包括打和），按各引擎記錄嘅成交成本計。唔計未驗證、重複 ID 或回測期末標價 `End of data`。

- `mfe_r`／`mae_r`：持倉期間觀察到嘅最大有利／不利價差，除以初始入場至止損距離，兩者都用正數表示，未扣出場成本。止損 bar 只計開市、模型判定先成交嘅 TP1 同止損／跳空價，避免計埋平倉後嘅高低位。同 bar 限價成交兼止損就只計止損路徑。呢啲係保守估算，唔係逐 tick 重建。
- `entry_session`：按成交時間（回測用成交 bar 時戳）分為香港時間 08–15、16–20、21–04、05–07 點，唔跟夏令時間改。掛單等到成交先定時段，市況則保留落單時所見。
- `market_regime`：信號 bar **之前** 20 段收市價變動，淨位移絕對值除以逐段絕對變動總和（`efficiency_20`）。比率 ≥ 0.30 按方向分升勢／跌勢，其餘為震盪。資料不足係 `UNKNOWN`；舊單缺乏浮盈浮虧資料唔當 0，另列有效樣本數。市況標籤唔改推送閘。

### Walk-forward 入場驗證

先定測試起日，保留之前嘅訓練資料。`--csv` 用單一來源 M30 或 H1，欄位 `datetime,Open,High,Low,Close,Volume`，時間係 UTC K 線開始時間，由舊至新、不重複。日線由同一批資料合成。`--days 60` 改用 Yahoo GC=F M30 期貨，**唔代表 OANDA 現貨**；超過 60 日轉 H1。日期按輸入數據時區，`--through` 包括指定嘅完整日，預設剔除今日。重現同一結果應保留相同 CSV 及配置，Yahoo 滾動窗口會變。

研究程式預設 `hybrid`，固定 `partial` 日線、paper 輸入、單倉、只做市價。基準同兩個候選分開重跑：`trend` 只做上述市況同向突破；`no_chase` 拒絕沿突破方向超過原突破位 0.5 ATR 或缺乏距離資料嘅訊號。只可以否決首選，唔會即場換第二個 setup。

每段只睇起點前已入場**且已平倉**嘅過去交易。基準同候選各至少 30 筆，候選累計淨 R 要大過 0 同基準，先可以喺下一段採用，否則沿用基準。逐段擴闊訓練窗口，持倉同冷卻跨段延續；測試結果按入場日歸段。`forward_r` 另量度入場後 1／3／6 支 bar 嘅扣成本方向回報，忽略止賺止蝕，只作事後診斷，唔參與揀策略。程式只輸出結果，唔寫帳簿或自動套用篩選；用過嚟改規則嘅日期唔可以再當新樣本外測試。

### 第三輪：固定規則獨立重播

`replay_controls.py` 只讀單一來源 UTC M30 CSV（同上欄位）。先喺每支 bar 記低首選，每次均否決落單，連原本有倉期間嘅機會都保留。再逐個方案獨立跑持倉、6 支冷卻同下一支先生效嘅新止損。受閘擋嘅首選唔會用同 bar 第二名補位。歷史單倉模型唔等於可疊倉嘅 cron。先前持倉會延續過 `--start`；按入場日歸段，剔除期末標價。`--folds` 只分段評估，**唔揀贏家或自動套用**。

- `baseline`、`long_only`、`strict_sell` 各用原分級手數同 `_budget` 風控版重跑。研究 CLI 預算預設 US$20，步長 0.01；兩個研究 CLI 都會隔離外部新單設定。`net_usd` 用模擬成交手數；`usd_if_one_r_equals_budget` 只係 `淨 R × 預算` 嘅等風險折算，唔係實際手數盈虧。
- 以 `hybrid` 為準，另逐項比較 `no_tp2`（TP1 後取消 TP2）、`no_be`（取消 TP1 保本底線，但同時啟動原 ATR trail，唔放寬原 SL）及 `delay_trail`（保留保本，等收市浮盈達 2 ATR 先收緊）。`same_entry_diagnostics` 固定同一批基準入場再計出場差額，可能重疊，唔可以當成組合盈利。
- 固定 `partial` 日線、原引擎 H1 重採樣、鎖定入場 ATR、1.5 ATR trail、broker UTC−3、進出滑點各 $0.15/oz、零佣金。冇模擬可變點差、隔夜息或真實落單延遲。`--json` 輸出逐段、逐筆同拒單原因；全歷史重算需時。

2026-12-23 覆核：已見過嘅 [五年資料](https://www.kaggle.com/datasets/ibnusabilputrautama/xauusd-oanda-2020-01-01-to-2026-07-06/versions/1)（2021-07-01 至 2026-06-30）原策略 −26.09R、只買 −0.27R、嚴格沽單 −2.63R。[另一份歷史匯出](https://huggingface.co/datasets/bunqi/OANDA_XAUUSD_Gold/tree/3b2c751e94a0bb45dd527554014d522bf3ebd7fd/1) 單獨重播 2026-07-01 至 11-29，三者分別為 −8.33R（53 筆）、−3.12R（18 筆）、−7.29R（35 筆）。兩份均係標示 OANDA 嘅第三方資料，未核實為券商成交。新增時段只買同嚴格沽單嘅每筆期望均差過基準；**冇證據支持改預設**。

### 第四輪：重建 M30 入場，固定 hybrid

`xauusd_entry.py` 直接由行情搵新機會，唔靠舊策略嘅成交紀錄。`replay_entries.py` 只讀同一來源嘅 UTC M30 CSV，唔連 TradingView、唔寫報告或帳簿、唔改推送。預設兩個方案獨立持倉，唔會一個突破開兩注。以下整美元價位同數字係第四輪歷史口徑；第六輪後重跑用 US$0.001。

- `fresh`：用突破之前 20 支已收市 K 線定高低位。開市未越過該邊，收市越過多於上一支 ATR14 嘅 0.1 倍先成立，向下規則對稱。之前 6 支唔可以有任何一邊嘅越界收市（包括跳空越界），防止連續新高／新低重複起計。
- `first_retest`：鎖住原突破位，只等之後 6 支內第一次回到距離 0.1 ATR 以內或穿過該位嘅影線。買入要陽燭，沽出要陰燭，收市仍喺突破方向 `(0, 0.5] ATR`。觸及原 SL／TP1、回試失敗、過期或者中途斷 bar 就取消，唔會用第二次回試補位。
- 突破收市時用原有 `_breakout_stop`、`_staged_targets` 鎖定 SL、TP1、TP2 同突破 ATR。兩組都用確認後相鄰下一支 **Open**，唔倒填突破位。開市仍要喺突破一側，回試最多延伸 0.5 ATR。按報告整美元價位重驗止損距離 ≥ 0.8 ATR、TP 次序同未扣成本 TP1 回報風險比 ≥ 1。保留 K 線確認、趨勢、時段、急升跌及推送閘；只睇已完結 UTC 日線、齊兩支 M30 嘅完整 H1 同已收市 M30，時段按成交時刻計。前置歷史至少 30 個有行情嘅 UTC 日。
- 成交 bar 已經會行原 `simulate_trade_on_bar`，該 bar 內稍後平倉唔會令同一個 Open 可以再入。單倉、入場後 6 支冷卻、進出各 US$0.15/oz、原分級手數、保本／trail 下一支生效。持倉跨段延續，按入場日計，剔除 `End of data`。`--policy`、`--risk-usd`、`--lot-step` 可明確指定第三輪入場限制；唔繼承 cron 環境設定。
- `--preview` 只展示 CSV 最後一支**開市時**嘅訊號狀態，未計持倉／冷卻，唔係即時落單指示。`--json` 重播列出拒單原因、分段同逐筆；`breakout_bar`、`signal_date`、`entry_date` 分別係突破、確認同成交 bar 嘅 UTC 起始時間。`--with-legacy` 另重掃原策略（耗時）：`legacy_close` 重現舊基準，`legacy_open` 保留原訊號、部分日線、原 H1 及手數級別，改用下一支相鄰開市，跳過已穿止損或過咗 TP1 嘅報價。新舊同時改咗形態同趨勢取樣，所以唔可以將全部差額歸功於成交時點。

2026-12-23 覆核：原五年（2021-07 至 2026-06）`legacy_open` 556 筆 −25.26R，`fresh` 61 筆 +0.72R。其中 27 筆嘅 TP1 回報風險比要取整價位先達 1；固定成交，額外每盎司來回扣 US$0.30 就變 −0.80R。較早、之前未用過嘅 [2015–2019 歷史](https://huggingface.co/datasets/bunqi/OANDA_XAUUSD_Gold/tree/3b2c751e94a0bb45dd527554014d522bf3ebd7fd/1) 中，`fresh` 52 筆 −13.39R，每筆 −0.2575R，差過同期 `legacy_open` 嘅 −0.0791R。2026-07 至 11-29 只有 5 筆 +2.10R。`first_retest` 三段合計只得 3 筆。**未證實有穩定盈利優勢，保留研究用途。**

### 第六輪：價位精度 + 等價入場（研究）

報告、紙倉、回測同分析器而家用 `xauusd_accounting.SetupPrices` 鎖到 **US$0.001**，新 JSON 帶 `stop_price` / `tp1_price` / `tp2_price`；舊只有 `$` 字串嘅紀錄照舊讀。**TP1 毛 ≥ 1:1** 同 **hybrid** 出場冇放寬。限價觸價用相同 mill 格，回測掛單用 `quoted_entry` 觸發。

舊版逐筆 shadow 嘅 +1.31R／+2.34R **唔係組合回報**：容許重疊、漏計限價成交同一支嘅止損，亦未扣清錯失機會。以第七輪重播為準。

### 第七輪：入場空間、等價成本同 hybrid 出場

`replay_wait.py` 只讀 UTC M30 CSV，唔會落單、推送、寫帳簿或自動選策略。用 `--structure` 比較原版、以下三項各自及全部組合；等價另用原版 hybrid。預設 US$20 逐筆預算、0.01 lot 步長；`--uncapped` 用原分級手數。兩套手數嘅可成交訊號可以唔同。

```bash
python3 replay_wait.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --structure --uncapped
python3 replay_wait.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --start 2026-07-01 --through 2026-11-29 --structure --risk-usd 20 --horizons 1,3,6 --folds 5 --json
```

- `room`：用形態原突破位投射 `structure_target`，唔跟追價移遠。由報價至投射位嘅順向空間 G、至 SL 嘅距離 L 要滿足 `G − 0.30 ≥ L + 0.30`（US$/oz）。呢個只係額外入場條件，**唔會改 TP1**。原突破 TP1 最遠只去到 1R，毛 1:1 唔等於扣滑點後有 1:1。
- `fail`：TP1 前，後續 M30 收市返到或越過原突破位，下一支實際開市先平倉，計跳空同滑點；單靠影線唔走。`tp2`：取消 TP1 前嘅 2 ATR 啟動，TP1 先平 1/3 及保本，TP2 再平 1/3 後先以 1.5 ATR 追蹤尾倉。新止損下一支先生效。
- `wait_1/3/6`：原報價先過 TP1 毛 ≥ 1:1、止損 ≥ 0.8 ATR 同預算。鎖住 SL、TP、ATR，買平／沽高 US$0.30 後重驗，唔加碼。只等之後連續 1、3、6 支，斷 bar 或入場前已到 TP1 就取消。按未滑點報價觸發，成交同一支穿 SL 即計止損；高低位同時到入場及 TP1，唔假設先賺到 TP1。
- 同一條首選訊號序列，各方案獨立單倉，掛單佔位，成交起計冷卻 6 支。預熱期持倉、掛單同冷卻跨段延續，五段按原訊號日期歸類，期末未平／仍掛單唔計已實現 R。用部分 D1、原 H1、鎖定 ATR、broker UTC−3。每邊 US$0.15/oz，分段以理論 1/3 計；1R 用滑點後入場至原 SL 距離，唔係固定 US$20。回撤只計已平倉。`before_cost_r` 加回滑點、`stress_r` 額外扣 US$0.30/oz，兩者固定成交路徑同 R 分母，唔係重新撮合。
- JSON `comparisons`：組合差額 = 共同成交差額 + 新增單 R − 只得基準成交嘅 R。後者分未成交、持倉／冷卻擋單、拒單及未完結；錯失盈利同避開虧損已反映，唔再扣一次。`same_entry_exits` 固定 `immediate` 或 `room` 原入場，單獨比較出場（可能重疊，唔係組合回報）。`forward_r` 忽略止賺止蝕，量度 1／3／6 支後扣成本方向，只作事後診斷。

**2026-12-29 覆核：未證實有正期望，保留原 hybrid。** 2021-07 至 2026-06 原手數 554 筆 −22.94R，勝率 49.46%，平均贏 0.954R、輸 1.016R，按呢個盈虧分佈要約 51.56% 先打和。`room` 349 筆 −7.51R，最大回撤由 53.12R 降至 37.06R；固定路徑加回成本得 +5.06R，唔夠付 12.57R 滑點。分級手數嘅模擬美元盈虧反而由 +US$5.44 變 −US$77.03。固定原 554 筆入場，`fail`／`tp2` 分別少 21.84R／7.37R。三項合併獨立重播 −26.07R。

同樣用原手數，2015–19 基準／`room` 為 −16.53／−13.99R；2009–13 為 −38.61／−33.26R。最後一段只作敏感度測試：保留由 2008 年起嘅預熱，先按 UTC 剔除星期五 22:00 至星期日 21:00 前嘅異常週末時段，再重建日線同指標。2026-07-01 至 11-29 用第六輪 **US$20 預算**，即入 7 筆 +0.02R，等 3 支 6 筆 −0.94R（共同成交改善 0.08R，錯失 1.04R）。全部來自上述第三方歷史資料，已經用過，唔係新樣本外驗證；M30 無法還原逐 tick 次序，亦唔等同可疊倉嘅 cron。

### 第八輪：同一套 hybrid，比較三種 M30 入場訊號

`replay_entries.py --sources` 只做離線研究，同 `--with-legacy` 互斥。三組用同一份 UTC M30 CSV（`datetime,Open,High,Low,Close,Volume`，時間係開市，保留至少 30 個之前嘅交易日）。預設用原分級手數；`--risk-usd 20` 另跑每筆 US$20 計劃風險上限、最少 0.01 手。`--preview` 只檢查最後一支開市時是否合資格，未計持倉同冷卻。

```bash
python3 replay_entries.py --sources --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --folds 5
python3 replay_entries.py --sources --csv XAUUSD_M30_HF_202601_202611_UTC.csv --start 2026-07-01 --through 2026-11-29 --risk-usd 20 --json
python3 replay_entries.py --sources --csv XAUUSD_M30_HF_202601_202611_UTC.csv --preview --risk-usd 20
```

以下用買入做例，沽出相反。區間用訊號前 20 支高低，緩衝用前一支 ATR14 × 0.1。每種訊號獨立計之前 6 支有冇同類事件（兩個方向都計），唔會因為落唔到單就重設。

- `fresh` 對照：開市未越過上沿，收市突破上沿超過緩衝。唔係舊 cron 或第七輪 `immediate`。
- `sweep_reclaim` 掃穿收復：區間內開市，下影穿底超過緩衝，未掂上沿，陽燭收返區間內。
- `ma_reclaim` 順勢收復：事前 SMA20 高過 SMA50 同 6 支前嘅 SMA20。上支收市低過事前 SMA20，今支開市未重上，收市高過該線超過緩衝；全支不越出舊區間。

訊號收市鎖住 ATR、`_breakout_stop`、`_staged_targets`，SL 要喺訊號影線外。收市同相鄰下一支開市都要過毛 TP1 ≥ 1:1、SL 距離 ≥ 0.8 ATR；唔用有利開市補救不合格訊號。用 US$0.001 報價，開市仍要企喺訊號方向，收復組亦要留喺區間內。只用完結嘅 UTC D1、齊兩支 M30 嘅 H1、已收市嘅 M30。保留趨勢、K 線、時段（broker UTC−3）及急升跌閘。三組各自單倉，成交起冷卻 6 支，成交當支已計出場，持倉跨預熱同分段延續。按入場日分五段，排除期末標價。

`--json` 分開原始事件 `signals`、過閘 `eligible`、成交 `fills`、已平倉 `n` 同各階段首個拒單原因。`forward_atr` 事後量度原始事件／成交樣本由開市至第 1、3、6 支收市嘅平均順向變動（訊號 ATR，成交當支係第 1 支，缺 bar 唔計）。忽略止賺止蝕，**唔係策略回報**。`net_r` 每邊已扣 US$0.15/oz；`before_cost_r` 加回滑點，`stress_r` 額外扣 US$0.30/oz，固定同一路徑同 1R 分母。零平倉唔代表打和。

**2026-12-29：兩種新訊號都未過關，唔接入推送。** 事前要求三段五年各有至少 30 筆已平倉、加費後仍賺、原成本已平倉最大回撤不高於 `fresh`。以下按 `fresh`／`sweep_reclaim`／`ma_reclaim` 排列，用原分級手數：

- 2021-07 至 2026-06：62 筆 −4.01R／11 筆 −3.11R／22 筆 −4.75R。加回滑點仍分別 −2.65R／−2.49R／−4.21R。三組都冇一筆以成交報價計嘅 TP1 **淨**回報風險比達 1。均線組 1,134 個訊號，880 個收市、124 個開市未過盈虧比；其餘閘後剩 23 個，再因持倉擋 1 個。可量度 3 支方向嘅原始事件平均 +0.028 ATR（1,092 個），成交樣本 −0.186 ATR（21 個），唔足以推斷某一個閘造成損失。
- 2015–19：33 筆 −6.07R／16 筆 −4.06R／22 筆 −8.43R。2009–13（沿用週末過濾）：36 筆 +2.94R／6 筆 −3.09R／31 筆 +0.83R；均線組加費後 −0.31R。改用 US$20 預算，均線組亦只喺 2009–13 達標。
- 2026-07-01 至 11-29：US$20 預算下 7／0／6 個過閘訊號全部冇成交，13 個都超出最小手數可承受風險。另取[同一歷史庫](https://huggingface.co/datasets/bunqi/OANDA_XAUUSD_Gold/tree/3b2c751e94a0bb45dd527554014d522bf3ebd7fd/1) 2006-03 起預熱、2006-07 至 2007-12 測試，先剔除上述週末時段。18,347 支之中有 4,850 支不足 30 條分鐘紀錄，原手數各只得 6／3／16 筆，只作敏感度參考。五段共 202,687 支測試 M30，唔係連續實盤或前瞻驗證。

### 第九輪：止損放邊、目標有幾遠、扣成本夠唔夠 1:1？

`replay_brackets.py` 只做離線對照。沿用第八輪三種訊號、行情及風險閘、US$0.001 報價同 hybrid 出場。由**過盈虧比篩選之前**嘅原始訊號開始，每組分開重播 `original`（第八輪）、`stop`（只換止損，保留原 TP1/TP2 價位）、`target`（只換目標，保留原止損）、`both`（兩者都換）。每組各自單倉及冷卻，另跑一份加淨門檻嘅 `_net`，唔係事後從成交表剔走輸單。

```bash
python3 replay_brackets.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --folds 5
python3 replay_brackets.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --start 2026-07-01 --through 2026-11-29 --risk-usd 20 --json
python3 replay_brackets.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --preview --risk-usd 20
```

以下用買入做例，沽出相反。訊號收市鎖價，下一支相鄰 M30 開市重驗，兩次都要過 TP1 **毛** ≥ 1:1。唔會為咗過閘喺開市移止損或者拉遠目標。

- **止損**：取訊號同上一支最低位，再向外留 0.1 訊號 ATR。收市時距離不足 0.8 ATR 就向外擴；收市或開市超過 3 ATR、開市不足 0.8 ATR 就拒單，唔會截返入影線。
- **空間**：首次突破由觸發位投射之前 20 支區間嘅闊度；兩組收復只望到原區間對面。再受觸發位前方最近未突破阻力限制：只睇訊號前 60 支，高點要高過左邊兩支、右邊已有至少兩支收市，之後冇更高影線。取較近上限，退 0.1 ATR 做 TP2；由觸發位至 TP2 行 61.8% 做 TP1。訊號影線已掂新 TP1 就唔追。
- **入場淨比**：由開市報價到 TP1 同 SL 嘅距離分別為 G、L（US$/oz）。假設正常止損冇跳空，每邊滑點 US$0.15，`rr_tp1_net = (G − 0.30) / (L + 0.30)`。`_net` 在持倉、冷卻及手數檢查前，用整數毫美元判斷 `G ≥ L + 0.60`。舊 TP1 喺訊號收市最多毛 1R，開市價不變就唔夠淨 1:1。
- **分段收支**：`tp1_then_be` 假設 TP1 先平 1/3、餘倉剛好保本，整筆只得淨比嘅 1/3。`planned_r` 用實際模擬盈虧除以 `(L + 0.30) × 手數 × 100`；組合 `net_r` 沿用第八輪以滑點後入場至原 SL 計 1R。`stress_r` 固定成交路徑同分母，每盎司另扣 US$0.30。跳空可能蝕多過計劃額。

`--preview` 只睇最後開市，顯示鎖定價位、阻力／支持、`margin_per_oz`（淨回報減計劃風險）同 `status`／`net_status`，未計持倉及冷卻。`--json` 內 `strategies` 按訊號及方案分組，例如 `fresh.both_net`。`vs_original`／`vs_gross` 按同一開市配對，分開共同交易差額、新增同錯失交易，分別核對 R 同美元。

**2026-12-29：紙面淨比有改善，未證實有穩定優勢。** 沿用第八輪五段已研究過嘅歷史，唔係新樣本外測試。兩套手數逐筆對上原版 509 筆已平倉紀錄。以下除註明外用原分級手數：

- 2021-07 至 2026-06 首次突破：原版 62 筆 −4.01R，冇一筆入場淨比達 1。`both` 146 筆 +3.23R。`both_net` 由 2,461 個訊號，159 個過基本閘，140 個淨比達標，持倉或冷卻擋 8 個，132 筆平倉。相對原版，止損距離中位數由 3.00 降至 1.42 ATR，TP1 淨比中位數由 0.96 升至 1.65。
- 132 筆中，73 筆未到 TP1 已止損，47 筆到 TP1（35.6%），19 筆到 TP2。若 TP1 後餘倉保本，整筆回報中位數只係計劃風險嘅 0.55 倍；按實際 hybrid 平倉，36 筆賺到至少一份計劃風險。組合 +5.16R，但每筆美元風險不同，合計 **−US$7.92**。加費後 −1.59R，已平倉最大回撤由 7.61 升至 15.08R。改用 US$20 預算，112 筆 +3.91R（+US$31.87），加費後 −2.64R。
- 首次突破 `both_net` 喺 2015–19 得 +10.61R，2009–13 得 −13.54R。只改止損再加淨門檻 `stop_net` 喺 2021-07 至 2026-06 雖有 +27.02R，但前兩段分別 −28.19R 同 −20.10R。同期只改目標再加淨門檻 `target_net` 得 −6.55R；掃穿收復同均線收復嘅 `both_net` 分別只得 7、19 筆。

驗收要求每段五年最少 30 筆平倉、加費後仍賺、原成本已平倉最大回撤不高於同訊號同手數嘅 `original`。兩套手數都冇新方案三段全過，保留現行規則，唔接入 cron。

### 第十輪：TP1 到價率、分段止賺同保本

`replay_tp1.py` 係離線研究。預設固定第九輪 `fresh.both_net` 嘅訊號、開市報價、止損、TP1、TP2、ATR 同入場手數，對照組係原 hybrid，**唔係 cron 成績**。沿用上輪 CSV 同預熱要求，收市及開市毛 TP1 ≥ 1:1、開市淨 TP1 ≥ 1:1。`--bracket stop` 保留舊目標，`--source` 亦可指定 `sweep_reclaim` 或 `ma_reclaim`。

```bash
python3 replay_tp1.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --folds 5
python3 replay_tp1.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --bracket stop --risk-usd 20 --json
python3 replay_tp1.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --preview --risk-usd 20
```

**到價唔等於盈利。** `probability` 分開計原止損前觸及 TP1（忽略追蹤，只作事後對照）同 hybrid 實際先平第一段。入場當支係第 1 支，計到第 1、3、6、12、24、100 支嘅累計到價率。期末未平但已食 TP1 算已到價，未到又未平嘅剔出未能判定嘅期限；所有期末標價均不計已實現盈虧。同支穿兩邊沿用近開市價優先、同距先止損；`stop_first_r` 另將開市喺兩者之間嘅衝突一律當先止損。

- `--preview` 只睇最後開市，未計持倉同冷卻。淨比過關兼手數合資格先估 `tp1_probability`。按開市至 TP1 距離分 `<2`、`[2,3)`、`≥3` 訊號 ATR。只用開市前已平倉嘅同組 hybrid（包括預熱），少過 30 筆唔估。整體率 `p = (命中 + 1)/(筆數 + 2)`；分組估計 `(組內命中 + 20p)/(組內筆數 + 20)`。`validation` 同一批逐筆比較預測平方誤差（Brier，越低越好）。**唔用估計值揀單**。Wilson 95% 區間只供描述，交易未必獨立。
- `hybrid` 按 TP1／TP2／尾倉各 1/3。`half`、`front` 先平 1/2、2/3，餘倉對半分。`all_tp1` 一次平清。`bank_one` 先平 `1 / rr_tp1_net`，餘倉對半分；預計首段收一份計劃風險，唔保證整單實收。`lot_thirds` 同 `lot_bank_one` 按手數步長拆，首段向上取整，餘下單數多一份畀 TP2，唔加碼。最後一份成交即平倉。`on_grid` 係成個分段計劃都可按該步長執行嘅筆數。
- 保本對照維持三等份同原 2 ATR 啟動、1.5 ATR 追蹤。原版觸及 TP1 就保餘倉；`close_be` 要收市到達或越過 TP1；`basket_be` 只用首段淨利抵消餘倉損失，TP2 後先保尾倉；`trail_only` 唔另加保本底線；`early_be` 喺 TP1 前，收市扣雙邊滑點已有一份計劃風險嘅浮盈，就提早保本。止損只收緊、下一支先生效，跳空仍可蝕。
- `--json` 嘅 `same_entries` 固定原版入場逐筆配對，可能重疊，唔係組合回報。`vs_hybrid` 各自單倉重播，成交後冷卻 6 支，分共同、新增、錯失。`tp1_banked_r + after_tp1_r + miss_r` 還原組合 R。`planned_one` 數最終盈利達計劃風險額嘅交易，唔要求掂過 TP1。打和所需到價率按已到／未到兩組最終平均盈虧 `A > 0 > B` 倒算 `−B / (A − B)`，唔係預測。`stress_r` 同 `stress_usd` 都係固定路徑再扣 US$0.30/oz。

**2026-12-30 結果：冇新方案通過全部三段五年，保留原 hybrid。** 五段歷史已經用過，唔係新樣本外驗證。兩種手數、四個入場組合、11 個出場對照共 440 次獨立重播，原版逐筆對上第九輪 2,398 筆紀錄。驗收每段最少 30 筆、加費後 R 為正、原成本已平倉最大回撤不高於同組 hybrid，另核對美元是否轉正兼改善。

2021-07 至 2026-06，`fresh.both_net` 原分級手數：

- 原止損前到價 53/132，hybrid 食到 TP1 有 47/132（35.61%），另 6 筆已先追蹤離場。淨比由 `[1,1.5)`、`[1.5,2)` 到 `≥2`，到價率分別 25/51、13/39、9/42。按 ATR 距離預測 Brier 0.2311，整體率 0.2324，2009–13 反而較差。按本段最終收支倒算，R 同美元分別要 33.89% 同 35.72% 先打和，解釋到原版 +5.16R 但 −US$7.92。
- TP1 先平 1/2、2/3 分別 +6.18R、+7.19R，但 122 筆係 0.02 手、10 筆係 0.03 手，按 0.01 手步長兩種三段比例都拆唔到。`lot_thirds` +6.37R（+US$71.77），加費後 −0.39R。`lot_bank_one` +7.12R（+US$123.91），回撤由 15.08 增至 16.33R。
- `all_tp1` 固定 132 筆改善 4.06R；獨立重播多 1 筆蝕 1.02R，合計 133 筆 +8.21R（+US$169.65），回撤 16.12R。2015–19 +16.71R，2009–13 −15.92R。`early_be` 近五年救回 4 次原止損、錯失 1 次 TP1，+7.41R（+US$33.72），回撤 13.01R；加費後仍有 +0.65R 但 −US$48.48。2015–19 由 +10.61 降至 +8.36R，2009–13 仍蝕 7.34R。

### 第十一輪：入場訊號能否預測 TP1？兩段止賺同提前保本

`replay_selection.py` 只做離線研究。沿用第九輪 `fresh.both_net` 嘅已收市訊號、下一支開市價、固定止損同目標，唔放寬毛／淨盈虧比門檻。CSV、預熱、`--source`、`--bracket` 同上輪。`--preview` 只按最後開市前已知資料列出分段手數、保本觸發價同預測，未計持倉及冷卻，唔會落單。

```bash
python3 replay_selection.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --folds 5
python3 replay_selection.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --risk-usd 20 --lot-step 0.01 --json
python3 replay_selection.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --preview
```

- **手數同出場**：先套用原分級及可選風險上限。須符合手數步長兼至少有兩份，否則跳過，唔加碼。單數多一份畀 TP1；0.02 手拆 0.01＋0.01，0.03 手拆 0.02＋0.01，TP2 平清。`.two` 沿用 hybrid 嘅 TP1 保本及追蹤。`.early` 額外容許 TP1 前，M30 收市扣雙邊滑點後浮盈達一份計劃風險就保本。止損只收緊，下一支生效，唔會提早啟動 1.5 ATR 追蹤。跳空仍可蝕。`hybrid`、`lot_thirds` 係第十輪對照，後者容許只得一份時喺 TP1 全平。
- **逐次預測**：每個可拆候選都獨立模擬 `.early`，包括持倉中或被篩走嘅訊號。以實際先食到 TP1 為命中；未到又未平倉唔當失敗。每筆由入場起經過完整 100 支 M30 先可加入訓練，快贏快輸一視同仁。每段歷史、訊號來源、止損目標組合及手數設定獨立累積，計埋預熱，至少 30 筆先估。
- **入場對照**：`all` 收全部可拆候選，`ready` 只等夠歷史，`geometry`、`signal` 再要求預測率 ≥ 過去整體率 `(命中+1)/(筆數+2)`。兩個模型都用固定 `log(開市至止損距離 / 開市至 TP1 距離)` 作對數勝算起點，加 `log(TP1 距離 / 2 ATR)`（限於 ±1）。`signal` 另加順交易方向嘅訊號棒收市位置、訊號前 20 支價格變化嘅淨移動／總路程、開市超越觸發位嘅 ATR 距離（最多 1）。邏輯迴歸 L2 係數固定 5，截距 1。兩個出場版本共用同一批預測。
- **點睇 JSON**：`validation` 喺同一批候選比較 Brier（平均預測平方誤差，越低越好），`opportunities` 有逐筆預測、手數拒單、實際入選組別同假設成交結果，可能重疊，唔可加總。`strategies` 先篩選再各自重播單倉，入場相隔至少 6 支，持倉跨分段，期末標價剔除。`comparisons` 分共同、新增、錯失嘅盈虧；`foregone_usd` 同 `avoided_usd` 係被剔除盈利同虧損嘅絕對額，已反映喺差額。`.early` 嘅 `same_entries` 固定對應 `.two` 入場，單獨量度提早保本效果。每邊滑點 US$0.15/oz，壓力測試固定成交路徑再扣 US$0.30/oz。

**2026-12-30 結果：提高 TP1 命中率，唔等於提高淨盈利。** 沿用五段已見歷史共 202,687 支評分 M30，唔係新樣本外驗證。兩種手數、四組訊號／目標、十個對照共 400 次重播；兩個第十輪基準逐筆對上 4,818 筆平倉。主測係 `fresh.both_net` 原分級、`signal.early`，唔係 cron 成績。

- 2021-07 至 2026-06，140 個可拆候選，過去整體率／純價位／加訊號嘅 Brier 為 0.22565／0.21016／0.20987。後兩者各揀 81 個、命中 34 個，共同揀中 77 個。加訊號後入選組平均淨 TP1 空間由全部候選嘅 1.85 降至 1.36 倍計劃風險。
- 單倉 `all.two` 132 筆 +6.37R（+US$71.60）。`all.early` 同批 4 筆改善、1 筆錯失 TP1，+8.49R（+US$112.29），最大回撤 15.27 → 13.20R，加費後 +1.73R（+US$30.09）。按 20 個入場季度配對重抽 10,000 次，提前保本美元差額嘅 95% 區間約 −8.98 至 +116.25，未能確認優勢。
- 同期 `ready.early` 同 `all.early` 一樣。加訊號篩選後 TP1 由 46/132（34.85%）升至 33/79（41.77%），但只得 +0.16R、**−US$96.68**。命中／未命中每筆平均 +US$34.41／−US$26.78，按呢組盈虧倒算要 43.77% 先打和。少咗 54 筆，避開 US$492.784 虧損、錯失 US$689.365 盈利，新增 1 筆蝕 US$12.394。篩選後提前保本對 79 筆都冇改變盈虧。
- 2015–19、2009–13，`signal.early` 分別 +US$68.40、−US$85.39，均低過同樣等夠歷史嘅 `ready.early`（+US$102.89、+US$18.30）。`all.early` 加費後分別 −US$25.27、−US$30.86。另用 US$20 上限，2026-07 至 11-29 九個淨比過關訊號有六個只夠一份、三個不足一份，冇兩段成交，唔算打和。

驗收要求三段五年各至少 30 筆、加費後 R 同美元為正、回撤不高於同出場未篩選組、淨美元改善；另要求訊號預測誤差低過純價位、成交 TP1 率高過純價位同 `ready`。冇訊號方案三段全過，保留原 hybrid，唔接入 cron。

### 第十二輪：入場時嘅淨期望值

`replay_selection.py --net-ev` 只做離線研究。固定第十一輪嘅價位閘、手數限制、兩段止賺同提前保本（`.early`），改用**今筆交易自己嘅打和門檻**。唔加 `--net-ev` 就沿用第十一輪。`--preview` 只用最後一支開市時已知嘅資料，`ev_early_status` 未計持倉同冷卻，唔係落單指示。

```bash
python3 replay_selection.py --net-ev --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --folds 5
python3 replay_selection.py --net-ev --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --risk-usd 20 --json
python3 replay_selection.py --net-ev --csv XAUUSD_M30_HF_202601_202611_UTC.csv --preview
```

每筆先按實際手數分段。用 `p` 表示入場預測嘅 TP1 命中概率，`A`、`B` 分別係命中、未命中時估計嘅**整單淨美元盈虧**。`EV = p × A + (1 − p) × B`；當 `A > 0 > B`，打和所需概率係 `−B / (A − B)`。命中唔代表全倉食足 TP1，未命中亦唔一定蝕足止損。

- `opportunities[].ev`：每手 100 oz。由開市報價至 TP1、TP2 嘅距離各減 US$0.30/oz，再乘該段盎司數，得 `tp1_net_usd`、`tp2_net_usd`。`stop_usd` 係止損距離加 US$0.30/oz 再乘全倉盎司數，未計跳空。`cost_usd` 係已計嘅雙邊滑點（每邊 US$0.15/oz），唔再扣一次；佣金假設為零。
- 同上輪一樣，每個可拆候選（包括被篩走或被持倉擋住嘅）等足 100 支 M30 先加入歷史；至少 30 筆，命中同未命中各至少 5 筆先估值。`A` = 今次首段淨利 + 今次第二段目標淨利 × 過往命中後第二段實收／該段目標淨利嘅平均比例。`B` = 今次 `stop_usd` × 過往未命中整單淨盈虧／計劃止損額嘅平均比例。保留保本、追蹤、超時同跳空，唔將虧損截到 −1R。兩個比例係歷史平均，未必適用於今次市況。
- `ev_ready` 只等夠歷史；`geometry_ev` 同 `signal_ev` 分別用純價位及加訊號嘅 `p`，要求 EV > 0，唔再要求 `p` 高過歷史整體率。`stress_ev` 要求 `signal_ev` 再預留 US$0.30/oz 後仍為正。各組先篩選再獨立單倉重播。`stress_usd` 係固定各組成交再扣額外費用，唔會重複扣預留額。
- `validation.ev` 只比較同一批有預測、已平倉嘅候選，未完結嘅即使已到 TP1 亦唔計。`mse_planned_r` 係用每筆計劃止損額標準化後嘅預測均方誤差，`zero` 代表每次都估打和。候選可重疊，組合回報以 `strategies` 為準。

**2026-12-30：正 EV 篩選未過關，保留原 hybrid，唔改 cron。** 固定 `fresh.both_net`，沿用五段已見歷史共 202,687 支測試 M30，兩套手數、14 個組合；開關新選項前後，原有十組共 4,925 筆平倉紀錄同分段結果一致。主測係原分級手數 `signal_ev.early` 對 `all.early`，三段五年各要求至少 30 筆平倉、加費後 R 同美元皆正、原成本淨美元改善兼已平倉最大回撤唔增加。以下係歷史模擬，唔係新樣本外驗證。

- 2021-07 至 2026-06：140 個可估值候選，入選 45 個平均預測 +US$3.40，模擬 −US$0.94；剔除 95 個平均預測 −US$1.41，模擬 +US$0.95。訊號 EV 均方誤差 1.4941，略低於純價位 1.4968，但高過每筆估打和嘅 1.4799。
- 同期單倉：未篩選 132 筆 +US$112.29，只睇命中率 79 筆 −US$96.68，正 EV 43 筆 **−US$70.92**（−1.45R），加費後 −US$97.92。相對未篩選，回撤由 13.20R 降至 7.43R，但避開 US$572.338 損失、錯失 US$714.255 盈利、新增一筆蝕 US$41.296，合計少 US$183.213。按 20 個入場季度配對重抽 10,000 次，差額 95% 區間約 −US$510.84 至 +US$158.04。
- 2015–19、2009–13 正 EV 分別 45／67 筆，加費後 −0.80R（−US$2.56）／−6.80R（+US$8.15）。三段主測都未過。加費後仍有正 EV 先入場嘅 `stress_ev.early` 三段加費後都賺，但 2015–19 只有 16 筆，2021-07 至 2026-06 原成本 +US$47.14，低過未篩選組。2006-07 至 2007-12 同 2026-07 至 11-29 都未夠歷史估值，唔當打和。

### 第十三輪：預留額外成本後仍有正 EV，優勢穩唔穩定？

**結論：`stress_ev.early` 可以減少部分虧損，但未證實有正期望，唔接入 cron。** 固定第十二輪 `fresh.both_net`、可執行兩段止賺、提前保本同原本訓練規則。入場要求訊號 EV 扣多 US$0.30/oz 後仍為正。原成本係來回 US$0.30/oz，加費測試合計 US$0.60/oz；入場預留額唔係第三次扣費。

`stress_ev_study.py` 只讀上輪完整 JSON（亦支援 `.json.gz` 或 stdin），唔重新揀單。第一例重現上輪近五年；第二例用另備嘅同源長歷史，保留 2008 年預熱，持倉、冷卻同訓練跨年延續。

```bash
python3 replay_selection.py --net-ev --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --json | python3 stress_ev_study.py -
python3 replay_selection.py --net-ev --csv HF_M30_200801_202611.csv --start 2009-01-01 --through 2026-11-29 --json | python3 stress_ev_study.py - --json
```

長歷史取自[同一份第三方 OANDA 標籤快照](https://huggingface.co/datasets/bunqi/OANDA_XAUUSD_Gold/tree/3b2c751e94a0bb45dd527554014d522bf3ebd7fd/1)，2020–25 補齊 72 個月並核對各月 SHA-256。M1 按 UTC 半小時開市分組，聚合 OHLCV，唔補空 bar。沿用第八輪 2008–13 嘅週末過濾，剔除未完整嘅 2026-11-30，共 226,287 支，評分 214,010 支。以下重用已見歷史，唔係新樣本外測試。

- **固定評分期，只改歷史起點。** 2015–19 原本由 2014 年起訓練，16 筆加費後 +US$43.97；改由 2008 年起，114 個候選嘅價位同假設成交結果不變，但只保留 10 筆原成交，新增 13 筆，合計 23 筆 −US$23.15。2021-07 至 2026-06 同樣由 2020 年起訓練，換來源後 140 個候選同 32 筆成交都對得上；再將歷史延長至 2008 年，成交變 61 筆，加費後由 +US$27.04 變 −US$26.49。
- **連續重播。** 原分級手數三段五年分開訓練，加費後合計 +US$136.18；連續訓練、只計同三段就得 +US$15.54。再計 2014 年、2020-01 至 2021-06、2026-07 至 11-29 共 31 筆 −US$203.54，全期 174 筆 **−US$188.00（−9.76R）**。同一批成交平均預測 +US$2.12，模擬平均 −US$1.08。固定路徑加回成本得 +US$28.00，360 oz 嘅原成本已要 US$108.00，即原成本仍蝕 US$80.00。按 US$20 計劃風險上限獨立重播，146 筆原成本 +US$51.80，但加費後 −US$37.90（−12.68R）。
- **集中度同對照。** 原近五年 32 筆只分佈喺 20 季中嘅 6 季，最大贏單 +US$242.68、最大輸單 −US$315.13；固定其餘成交，剔除最大贏單變 −US$215.65。連續全期加費後比只要求正 EV 嘅 `signal_ev.early` 少蝕 US$122.35，但按 UTC 入場季度配對重抽 10,000 次（包括空季），差額 95% 區間為 −US$149.89 至 +US$357.35，未能確認改善。

`candidates` 分開原 EV 非正、原 EV 正但唔夠額外成本、加費後仍正三組，只計已結算候選平均值，可能重疊。`comparisons` 按各自單倉嘅共同、新增及剔除成交核對加費後差額。`diagnostics` 嘅兩個 `break_even_cost_*_per_oz` 分別係美元同 R 打和嘅**總來回成本**；`headroom_per_oz` 取較低者減 US$0.60。成本、刪除最大贏單／最佳季度同衝突當先止損都係固定成交嘅敏感度測試，唔係重撮合或可事前執行嘅篩選。

### 第十四輪：舊紀錄會唔會拖低現時命中率同盈虧預測？

**未有足夠證據支持刪走三年前嘅紀錄。** 等量比較，近期資料有優勢跡象；但保留全部歷史再同 36 個月滾動比較，結果隨時段同風險上限改變。市況調整喺最近一段五年有幫助，全期未重現。只作離線研究，唔改 cron、入場門檻、手數或出場方式。

```bash
python3 replay_adaptive.py --csv HF_M30_200801_202611.csv --start 2009-01-01 --through 2026-11-29
python3 replay_adaptive.py --csv HF_M30_200801_202611.csv --start 2021-07-01 --through 2026-06-30 --json
python3 replay_adaptive.py --csv HF_M30_200801_202611.csv --start 2021-07-01 --through 2026-06-30 --risk-usd 20 --json
```

沿用第十三輪同一份 UTC M30 歷史，保留 2008 年預熱。`--start` 只改評分起點，唔重置訓練、持倉或冷卻。每次開市只用早至少 100 支、已平倉嘅兩段影子交易，包括當時受持倉限制嘅候選。每組最少 30 筆，TP1 命中／未中各最少 5 筆；不足唔估。`--preview` 只評估最後一支開市，唔落單。

- `full` 重現第十三輪 `stress_ev.early`。`roll36` 用入場時間往前 36 個曆月（含下界），`roll60` 做敏感度測試。`older_equal` 只用緊接 36 個月窗口之前、同樣筆數嘅成熟紀錄，唔夠就略過，唔用嚟交易。
- `state` 同 `roll36_state` 分別喺全歷史、36 個月加市況調整。訊號前 ER20 絕對值 ≥ 0.30 算趨勢，ATR14／收市價高過之前 960 支嘅中位數算高波幅。命中模型加入同市況指標；第二段回收比例同未命中盈虧各用 20 筆整體平均作先驗。未確認市況或冇對照就沿用原估計。
- `validation.common` 只比同一批已結算、五組都有預測嘅候選；`stale_test` 再限確實有舊資料被截走，`by_state` 按同一範圍分組。Brier 係 TP1 概率均方誤差；盈虧 MSE 係每筆加費後預測同模擬嘅差額除以計劃止損美元，再平方取平均。兩者愈低愈好。`paired` 按 UTC 入場季度配對重抽 10,000 次（種子 20261230），每次按抽中候選總數計平均；少過四個有觀測嘅季度唔報區間。`strategies` 另行獨立單倉重播，`shared_full` 只容許 36 個月組亦有估值嘅入場。來回總成本 US$0.60/oz。

**原分級手數，重用已見歷史：**

- 2009-01 至 2026-11-29 有 393 個共同預測，當中 367 個實際截走舊資料。全歷史 → 36 個月，Brier 由 0.21492 降至 0.21411，盈虧 MSE 由 1.44324 升至 1.44822。另有 301 個可做等量對照，近期減舊資料嘅 Brier 差 −0.00981（95% 區間 −0.02410 至 +0.00479），盈虧 MSE 差 −0.03473（−0.10406 至 +0.03477），兩者都未排除零。
- 2021-07 至 2026-06 共 140 個候選，模擬 TP1 命中 33.57%，每筆平均 −US$0.28。全歷史估 34.23%、+US$1.04；36 個月估 32.20%、+US$2.84。Brier 由 0.20933 升至 0.21031，盈虧 MSE 由 1.49207 升至 1.49493，兩個差額嘅季度區間都跨零。只更新概率係 1.50354，只更新命中／未中嘅盈虧係 1.48494；每筆估打和係 1.48201。雖然單倉由 61 筆 −US$26.49 變 57 筆 +US$70.53，唔代表預測變準。
- 同期全歷史加市況後，Brier 0.20882、盈虧 MSE 1.47095，單倉 68 筆 +US$472.96。高波幅震盪 25 個候選只中 5 個，平均預測由 37.66% 降到 33.02%，仍然高估。單係避過 2026-02-02 06:00 UTC 一筆 −US$315.13 已佔同期單倉改善約 63%。2015–19 兩項誤差反而上升；全期 196 筆 +US$282.94，但按每筆風險計係 −7.09R，改用 US$20 上限係 −US$2.48。
- 2026-07 至 11-29 只有 9 個候選，中 3 個，平均 −US$10.01。全歷史預測 39.17%、+US$3.96，36 個月預測 42.90%、+US$9.12，兩組都成交 9 筆、合計 −US$90.05。US$20 上限拆唔到兩段，冇可評分樣本。呢段唔足以判定新市況。

### 第十五輪：高波幅震盪入面，係命中率高估，定係提早保本太快？

**近五年嘅高估主要來自 TP1 命中概率。** 只喺高波幅震盪修正預測，同直接跳過呢類入場，呢段嘅成交完全一樣。改善集中喺少數季度，未足以改實盤規則。

```bash
python3 replay_range_high.py --csv HF_M30_200801_202611.csv --start 2021-07-01 --through 2026-06-30
python3 replay_range_high.py --csv HF_M30_200801_202611.csv --start 2009-01-01 --through 2026-11-29 --json
python3 replay_range_high.py --csv HF_M30_200801_202611.csv --start 2009-01-01 --through 2026-11-29 --risk-usd 20 --json
```

沿用第十四輪同一份 226,287 支 M30（2008 年起預熱）。`range.high` 固定為**訊號前** ER20 絕對值 < 0.30，同時 ATR14／收市價高過之前 960 支嘅中位數。全部方案沿用 `fresh.both_net`、100 支訓練延遲、兩段止賺、提早保本同加費後 EV > 0（來回 US$0.60/oz）。`full` 用全歷史；`adjust` 只喺呢個市況套用第十四輪嘅市況估計；`skip` 只跳過呢個市況；`state` 係所有市況都調整嘅上輪對照。跳過嘅訊號照樣產生訓練樣本。每組由預熱期獨立重播單倉同冷卻，唔係從成交表刪單。

**2021-07 至 2026-06，原分級手數：**

- **候選同成交分開。** 140 個可估值候選有 25 個屬於高波幅震盪，TP1 中 5 個（20%），原估 37.66%，修正後 33.02%。每筆加費後模擬 −US$20.65，原估 +US$1.60，修正後 −US$4.33。原估平均高咗 US$22.25，按每筆預測命中／未中盈虧差加權，概率部分佔 +US$21.71，命中後盈虧估計佔 −US$0.59，未中佔 +US$1.13。呢個係誤差分解，唔係因果證明。
- **出場路徑。** 20 次未中有 18 次原止損、2 次移動止損。忽略提早保本同追蹤，只比原止損同 TP1 邊個先到（最多 100 支），仍然只中 5 次。入場起首 6 支內、嚴格早過 TP1 或平倉嗰支，有 15 個候選曾經收市回到突破線或另一邊，最後只中 1 個。呢個訊息開市時未有，只作事後診斷。
- **單倉。** 原本通過 EV 閘嘅 11 筆中 3 筆；局部修正後 25 個都唔過閘。`adjust` 同 `skip` 各保留 50 筆其他市況成交，冇新增單，加費後由 −US$26.49（−2.12R）變 +US$371.66（+0.62R）。避過 US$581.671 損失、錯失 US$183.526 盈利，淨改善 US$398.145。扣走 2026-02-02 單筆避過嘅 US$315.134，差額剩 US$83.011。20 季只有 5 季成交有變，季度重抽差額 95% 區間 −US$158.22 至 +US$1,179.61。

**跨期反例。** 2009–13 局部修正／跳過分別少賺 US$25.49／US$10.29；2015–19 呢類候選反而中 8/15，原模型已經全部拒絕，兩個方案都冇改變成交，市況修正令預測更差。2026-07 至 11-29 得 1 個，唔足夠判斷。連續全期 64 個候選中 17 個，`adjust`／`skip` 加費後各 +US$235.10／+US$250.30，但按每筆風險計仍係 −6.46R／−5.12R；改用 US$20 上限只得 +US$3.59／+US$12.02。用過嘅歷史唔係新樣本外驗證。

`validation.focus` 計所有已結算、可估值嘅目標候選（包括持倉擋單）；`r14_stale_subset` 先限三年窗口確實截過舊資料，所以全期係 59 個。`bias_parts_usd` 將每筆預測減模擬拆成 `(p−y)×(A−B)`、`y×(A−P)`、`(1−y)×(B−P)`，再各自取平均。`y` 係 TP1 命中指標，`A/B` 係估計命中／未中盈虧，`P` 係模擬盈虧，三者同樣未扣額外成本。`comparisons` 按 UTC 入場季度配對重抽 10,000 次；候選誤差按抽中筆數加權，單倉計全段差額、保留空季。少過四個有觀測或成交有變嘅季度，對應區間留空。`--preview` 嘅 `plan.range_gates` 只列最後開市時通過入場閘嘅方案，未計持倉限制。

### 第十六輪：假突破可唔可以及早識別？

**收市警報有時可以減蝕，但新行情入面 3 次逆向先到價都冇預警。未通過前向驗證，唔改 cron。** [事前鎖定嘅規則同驗收條件](references/false-breakout-2026-12-30.md) 分開交易重播、原始突破價格測試同鎖定後前瞻。

`replay_false_break.py` 沿用第十五輪 `full` 嘅入場、訓練標籤同來回 US$0.60/oz。`early` 只喺高波幅震盪入場後頭 6 支 M30 觀察：仍持倉、未到 TP1，首次收市返到原突破線或另一邊先報警，下一個開市按實價加滑點平倉。到價支收市唔可以救返同一支嘅止損，影線唔算，跳空照計。`skip` 事先避開呢個市況；`all_early` 套用所有市況，只作敏感度對照。四組獨立重播，期末未平唔計，配對未齊唔算節省。

```bash
python3 replay_false_break.py --csv HF_M30_200801_202611.csv --start 2009-01-01 --through 2026-11-29 --json
python3 replay_false_break.py --csv HF_extended_m30.csv --start 2026-12-01 --through 2026-12-10
python3 replay_false_break.py --price-only --csv dukascopy_m30.csv --start 2026-12-23 --through 2026-12-27 --json
python3 replay_false_break.py --price-only --csv biquote_m30.csv --start 2026-12-28 --through 2026-12-29 --json
```

- **已見歷史，交易標籤係原單未到 TP1。** 2009-01 至 2026-11-29，64 個高波幅震盪候選報警 37 次，34 次原本未中，誤報 3 次。原單倉實際入咗 24 筆，17 筆未中，警報捉到 12 筆，漏咗 5 筆；12 次提早出場有 10 次改善、2 次反而更差。整個單倉 174 筆由 −US$188.00 變 +US$151.19，最大已平倉回撤由 US$624.18 降到 US$385.37，但仍係 −4.61R。改用 `--risk-usd 20` 係 −US$16.40。
- **改善集中。** 2021-07 至 2026-06，`full`／`early`／`skip` 係 −US$26.49／+US$249.07／+US$371.66。`early` 改善 US$275.56，當中 US$237.75（86%）來自 2026-02-02 一筆。按季度配對重抽嘅差額 95% 區間約 +US$10.03 至 +US$733.04，只有 4 季改變，唔係新樣本證據。
- **價格測試唔係交易盈虧。** `--price-only` 用未過交易閘篩選嘅 `fresh` 突破，由下一開市起 12 支內先逆行 1 個訊號 ATR 算失敗，先順行 1 ATR 算成功。同支兩邊到、缺支、逾時、未決分開列。已見全期 8,062 個可判定（另排除 564 個），1,658 次可評警報捉到 1,309 次失敗（準確率 79.0%），但總共 4,077 次失敗只捉到 32.1%。當中 1,507 次喺入場支已經失敗，等收市一定太遲。
- **同源延伸，唔算嚴格留出。** 同一份 OANDA 標籤快照用 5 秒線補齊 11-30 暖機，重疊 5,957 支 M1 及 913 支 M30 嘅 OHLCV 完全吻合。12-01 至 12-10 共 368 支，冇通過 `fresh.both_net` 嘅候選，唔當打和。價格測試 14 次突破，5 次失敗都漏報，另有 1 次誤報。12-11 未完整；另一輪用過截至 12-22 嘅 GC=F。
- **未用過嘅歷史留出，2026-12-23 至 12-29。** [Dukascopy 報價封存](https://cdn.jsdelivr.net/gh/Touhid-HZ/xauusd-tick-data-2026@main/DATA_STATUS.json) 第 51–52 週共 2,294,088 個 tick，以買賣中間價砌 UTC M30，12-23 至 27 得 4 個突破、2 次失敗。[Biquote](https://biquote.io/docs/) 獨立暖機，12-28 頭 6 支補足 80 支歷史，由 03:00 UTC 至 12-29 得 2 個突破、1 次失敗。兩組都冇報警，唔可以估警報準確率。2 次失敗發生喺入場支，另 1 次喺第 2 支。兩份短行情唔拼接，唔借原模型訓練資料；只驗證價格警報。

**真正前瞻由 2026-12-31 UTC 起。** 待取得同源完整行情，由 12-11 起接續 `HF_extended_m30.csv`，先核實來源同交易時段，唔補假 bar。`--forward` 驗證原有 226,701 支連標題嘅位元組 SHA-256（`FROZEN_SHA`），只計鎖定後嘅訊號及入場。`--through` 要用已完結、有完整數據嘅 UTC 交易日。首次用 `python3 replay_false_break.py --forward --csv HF_extended_m30.csv --through YYYY-MM-DD --json > first.json`，之後加 `--previous first.json` 並另存結果，核對舊前綴無改同有新日期。每次係累計報告，唔好相加。日期同雜湊唔能夠自行證明新增報價來源；研究工具唔會連線落單或排程。

## 已知事故記錄

- 2026-08-10：GC=F rollover premium $60 → 假 close（已加 traded-range guard）
- 2026-08-21：假 Double Bottom TP +1.8R（history[] 已 purge）
- 2026-08-24 20:09：GC=F fallback 推假 Bull Flag $4717（已加 PAXG fallback + cron 停推規則）

## 快速開始

```bash
# 完整分析（JSON）
python3 analyze_v3.py --json --output ~/.hermes/reports/xauusd_v3_$(date +%Y-%m-%d).json

# 紙交易全循環（check + seed + S3，會寫入帳簿）
python3 paper_trade.py

# 單份報告重播
python3 paper_trade.py --backtest

# 檢視現有紙倉（只讀；可加 --json）
python3 xauusd_diagnostics.py --paper ~/.hermes/reports/paper_trade_log.json

# 歷史行情對照（會寫回測報告到 ~/.hermes/reports）
BT_DAILY_MODE=partial BT_PAPER_INPUTS=1 EXIT_MODEL=hybrid python3 backtest.py --days 60 --entry-stats

# 入場驗證（日期為例；可加 --json，或將 --csv 檔名換成 --days 60）
python3 walkforward_entry.py --csv xauusd_m30.csv --oos-start 2026-12-02 --through 2026-12-22 --folds 3

# 固定策略對照（兩份 CSV 各自保留由 2020-01、2026-01 開始嘅前置歷史）
python3 replay_controls.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30 --folds 5 --risk-usd 20 --lot-step 0.01
python3 replay_controls.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --start 2026-07-01 --through 2026-11-29 --folds 5 --json

# 新入場（各自保留 2014-01、2020-01、2026-01 起嘅預熱資料；加 --with-legacy 跑埋舊基準）
python3 replay_entries.py --csv XAUUSD_M30_201401_201912_UTC.csv --start 2015-01-01 --through 2019-12-31
python3 replay_entries.py --csv XAUUSD_M30_202001_202606_UTC.csv --start 2021-07-01 --through 2026-06-30
python3 replay_entries.py --csv XAUUSD_M30_HF_202601_202611_UTC.csv --start 2026-07-01 --through 2026-11-29 --json
python3 replay_entries.py --csv xauusd_m30.csv --preview

# Guard 離線測試（單一檔）
bash run_tests.sh test_execution_controls.py

# 全部測試 —— 掃 repo root 同 scripts/ 兩邊
bash run_tests.sh
```
> 跑測試一律用 `bash run_tests.sh`（root glob 會漏 `scripts/` 入面嘅測試）。預設缺歷史 CSV 嘅測試可標示 `SKIPPED-data` 並以 0 退出，要另睇跳過清單同 live state 檢查。`RUN_TESTS_STRICT_DATA=1 bash run_tests.sh` 會將缺數據視為失敗。