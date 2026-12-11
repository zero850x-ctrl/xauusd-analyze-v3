# 日線 look-ahead 重跑 walk-forward — 2026-12-12

## 背景

- 2026-09-12 review（GPT-5.6）證實 `run_backtest` 嘅日線趨勢用咗**當日完整 K 線**（`legacy`：`df_day.index.date <= bar_date`），
  即係 01:00 已經知當日收市，直接影響 ALIGNED 閘同 priority。
- 當時刻意保留 legacy 做預設，「等 walk-forward 用新模式重跑先轉」；之後冇重跑，預設一直係 legacy。
- [walkforward-review-2026-09-08.md](walkforward-review-2026-09-08.md) 嘅「breakout = 真實 edge（PF 1.87 / 1.94）」
  係 09-12 之前、legacy 模式下嘅結果。

## 改動（同一個 PR）

- `backtest.daily_mode()` 預設 `legacy` → `partial`（已收市日線 + 當日由 intraday bar 砌出嚟嘅部分 K 線，同 live pipeline 一致）。
  `legacy` 要明示 `BT_DAILY_MODE=legacy`；`BT_DAILY_COMPLETED_ONLY=0` 唔再等於 legacy。
- `daily_window_at`：partial 模式冇 intraday context 時退去 `completed`（之前退去 `legacy`）。
- `walkforward_mode_analysis.py`：開頭印日線模式同出場模型、每個模式加 t 值、`--json` 輸出、TRAIN / TEST 標籤按實際數據計。
- live（`analyze_v3.py` / `paper_trade.py`）冇用 `daily_mode()`，唔受影響。

## 結果

2 年 H1 GC=F（2024-07-22 → 2026-12-11，13,793 支 bar；5 個 run 同一批數據，引擎 `51654fe`），spread $0.15/邊，
只有 breakout（限價模式按現行推送閘剔走），TRAIN（→ 2025-09-30）/ TEST 對半。

| 日線 | 出場 | TRAIN n | 勝率 | E(R) (t) | PF | net | TEST n | 勝率 | E(R) (t) | PF | net |
|---|---|---|---|---|---|---|---|---|---|---|---|
| legacy | fixed-TP2 | 63 | 55.6% | +0.137 (0.95) | 1.13 | +$163 | 65 | 53.8% | +0.154 (1.10) | 1.22 | +$725 |
| legacy | momentum-hold | 65 | 53.8% | +0.101 (0.67) | 1.06 | +$79 | 67 | 58.2% | +0.134 (1.02) | 1.16 | +$548 |
| completed | momentum-hold | 60 | 48.3% | +0.002 (0.01) | 0.86 | −$188 | 58 | 60.3% | +0.176 (1.22) | 1.32 | +$847 |
| **partial** | fixed-TP2 | 70 | 52.9% | +0.051 (0.38) | 1.02 | +$27 | 73 | 50.7% | +0.050 (0.38) | 1.01 | +$47 |
| **partial** | **momentum-hold**（新預設） | 72 | 51.4% | +0.023 (0.16) | 0.97 | −$50 | 75 | 53.3% | +0.028 (0.22) | 0.95 | −$214 |

原始輸出：`references/walkforward-2026-12-12/*.json`（`_meta` 記低日線模式、出場模型、數據時段、commit）。

## 解讀

1. **live 等效（partial）下 breakout 冇 edge。** 兩段 E(R) +0.02 ~ +0.05R、t < 0.4、PF 0.95–1.02。
   新預設（partial + momentum-hold）兩段合共 −$264。
2. **Look-ahead 每單虛增約 +0.08 ~ +0.11R。** 同一數據、同一出場，legacy → partial：
   momentum-hold TRAIN +0.101 → +0.023、TEST +0.134 → +0.028；fixed-TP2 +0.137 → +0.051、+0.154 → +0.050。
3. **09-08 嘅 PF 1.87 / 1.94 而家連 legacy 都重現唔到。** 同樣 legacy + fixed-TP2，今次得 PF 1.13 / 1.22
   （E(R) +0.14 / +0.15R，t ≈ 1）。差別嚟自數據窗口（09-08 用嘅係截至 2026-09 嘅 2 年）同 09-08 之後嘅引擎修正
   （例如推送閘 parity），今次冇逐項拆開。
4. `completed`（成日剔走當日）兩段差好遠（+0.002 / +0.176R）。佢唔係 live 會見到嘅狀態，只作對照。

## 旁證

- PAXG 5 年 H1（2021-09 → 2026-09，`verify_ab2_a.json` / `verify_ab2_b.json`）：completed PF 1.15、avg_rr +0.04（288 單）；
  **partial PF 1.09、avg_rr −0.01**（349 單）。
- 跨市場同引擎對照（[btc-analyze PR #17](https://github.com/zero850x-ctrl/btc-analyze/pull/17)，2.4 年 H1，每根 bar 餵最近 300 根）：
  黃金 completed +0.071R（t 0.71）vs legacy +0.157 ~ +0.183R；BTC completed +0.035R vs legacy +0.307 ~ +0.324R。
  兩個市場入面，look-ahead 都係影響最大嘅單一因素。

## 影響

- 2026-12-12 之前用預設跑嘅回測（包括 09-08 walk-forward）都係 legacy 出嘅。要重現舊數就設 `BT_DAILY_MODE=legacy`，
  唔好同新預設直接比；結果 JSON 嘅 `daily_mode` 記低實際模式。
- 「breakout = 真實 edge」唔應再引用。要保留策略，需要其他證據（例如 live ledger 按 `live_mirror` 分軌統計）。

## 限制

- GC=F 期貨（live 用 OANDA 現貨）；yfinance H1。
- 單倉 baseline；每段約 60–75 單，t 值低 —— 結論係「冇證據有 edge」，唔係「證實負 edge」。
- 冇重跑限價模式（`LIMIT_MODE_PUSH=1`）。

## 重跑

```bash
python3 walkforward_mode_analysis.py --json out.json                               # 新預設 partial
BT_DAILY_MODE=legacy EXIT_MODEL=fixed-tp2 python3 walkforward_mode_analysis.py     # 09-08 嘅設定
```
