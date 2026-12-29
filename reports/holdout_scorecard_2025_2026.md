# Meridian V2 Stage 6 — Local Regularized Alpha Model & Holdout Scorecard (2025–2026)

- **Generated (UTC):** 2026-12-29T00:43:16Z
- **Winning Model (Aligned CPCV Mean OOS Sharpe):** `ridge` `{"alpha": 500.0}` (`horizon=60d`, `top_k=5`, `sizing=inv_atr_14d`)
- **Frozen Artifact:** `config/local_alpha_weights.json` (`sha256=757a3306d1a63bf1...`)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `3` trials logged this run | **`N_trials=47` cumulative**
- **Macro Features:** `VIXCLS` available=`True`, `T10Y2Y` available=`True`
- **2025–2026 Holdout Status:** **`LOCKED (Pre-Holdout Gates Failed)`**

## 1. Pre-Holdout Gate Check (2016–2024 Out-of-Sample Walk-Forward)

| Gate Criterion | Threshold | Observed | Status |
| :--- | :--- | ---: | :--- |
| CPCV Probability of Backtest Overfitting (PBO) | `< 0.20` | `0.8444` | `FAIL` |
| Net Total Return at `1.5x` TCAModelV2 Friction | `> 0.00%` | `+130.50%` (Sharpe `0.87`) | `PASS` |
| Kenneth French Carhart 4-Factor Alpha (`1.5x` TCA) | `> 0.00%` | `+5.28%` (t=`+1.56`) | `PASS` |
| **Overall Holdout Unlock Gate** | **All 3 Pass** | **`KEEP LOCKED`** | **`LOCKED`** |

## 2. 2016–2024 CPCV Candidate Grid Summary (`45` Purged & Embargoed Splits, `purge=60, embargo=60`)

| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | OOS > 0% |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: |
| 0 | `xs_momentum_rule` | `{"feature_name": "xs_mom_60d"}` | +0.577 | +0.481 | +0.498 | 77.8% |
| 1 * | `ridge` | `{"alpha": 500.0}` | +0.713 | +0.526 | +0.408 | 73.3% |
| 2 | `elastic_net` | `{"alpha": 0.01, "l1_ratio": 0.5}` | +0.601 | +0.472 | +0.408 | 64.4% |

\* Selected model for expanding-window evaluation and frozen Cold Path export (`PBO = 0.8444`).

## 3. 2016–2024 Expanding-Window OOS Performance (`2017-06-27` to `2024-10-04`, `1831` Days)

| Metric | Local Alpha (`1.0x` TCA) | Local Alpha (`1.5x` TCA) | XS Mom+InvVol (`1.5x` TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | $469,878.93 | $460,998.78 | $430,560.11 | $532,871.94 |
| Total Return | +134.94% | +130.50% | +115.28% | +166.44% |
| CAGR | +12.48% | +12.19% | +11.14% | +14.45% |
| Annualized Volatility | 11.61% | 11.62% | 17.69% | — |
| Net Sharpe (vs. FF RF) | 0.89 | 0.87 | 0.57 | 0.70 |
| Sharpe 95% Bootstrap CI | [0.21, 1.58] | [0.19, 1.56] | [-0.06, 1.25] | — |
| Sortino / Calmar | 1.27 / 0.97 | 1.24 / 0.93 | 0.80 / 0.36 | — |
| Max Drawdown | -12.94% | -13.22% | -31.15% | -33.80% |
| Max DD 95% Bootstrap CI | [-25.89%, -9.79%] | [-26.14%, -9.79%] | [-48.67%, -13.55%] | — |
| Trades / Win Rate / Profit Factor | 245 / 73.8% / 3.50 | 245 / 73.0% / 3.39 | 245 / 71.8% / 2.56 | — |
| Total TCA Friction Paid | $11,333.80 | $16,643.52 | $25,237.68 | $0.00 |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | +5.54% (+1.63, 0.1027) | +5.28% (+1.56, 0.1200) | -0.18% (-0.05, 0.9610) | +0.39% (+0.48, 0.6320) |
| Alpha HAC `t-stat` (`p-value`) | +1.71 (0.0865) | +1.63 (0.1027) | -0.05 (0.9573) | +0.72 (0.4747) |
| Mkt-RF Beta / `R²` | 0.361 / 0.383 | 0.361 / 0.382 | 0.748 / 0.673 | 0.948 / 0.986 |
| DSR (`N_trials=47` from JSONL) | 0.5570 (SR*=0.84) | 0.5360 (SR*=0.84) | — | — |

*(Zero-parameter XS Momentum + InvVol `1.0x` TCA reference: Return `+121.21%`, Net Sharpe `0.59`, Max DD `-31.15%`, Carhart Alpha `+0.19%`.)*

## 4. 2025–2026 Holdout Evaluation

> **2025–2026 Holdout Remains STRICTLY LOCKED.** Rows after `2024-12-31` were **never loaded, inspected, or evaluated** during Stage 6.

**Failed Gate(s):**
- PBO < 0.20 (observed 0.8444)

No hyperparameters, features, or portfolio rules were tuned after observing the gate result. The frozen 2016–2024 Cold Path artifact (`config/local_alpha_weights.json`) is exported for reproducibility and auditability, and 2025–2026 remains preserved untouched for future genuine research iterations.

## 5. Methodological & Audit Notes

- **Zero-Lookahead Feature Guarantee:** All `7` return-prediction features (`xs_mom_20d, xs_mom_60d, xs_mom_120d, vol_adj_ret_20d, rvol_20d, dist_50dma, macro_vix_term_regime`) shift OHLCV and FRED macro series (`VIXCLS`, `T10Y2Y`) strictly by `+1` bar prior to rolling windows and cross-sectional z-scoring (`compute_lagged_features`); `atr_pct_14d` is excluded from `X` and retained strictly in `compute_lagged_exec_inputs` for `1 / atr_pct_14d` sizing.
- **Stage 6 Refinement (`horizon=60d` + `dist_50dma > 0` Trend Gate):** Quarterly `60d` horizon matches `xs_mom_60d`/`xs_mom_120d` and cuts rebalance turnover 3x; gating out assets below their lagged 50-DMA lowers max drawdown while preserving strict zero lookahead.
- **Trial Accounting:** Every candidate evaluation appends an immutable JSON line to `data/lake/experiment_trials.jsonl`; `N_trials` supplied to `compute_deflated_sharpe_ratio` is read directly from that file.
- **Stage 5 Comparison:** Stage 5 AutoPilot baseline (2016–2024) returned `+8.35%` (Sharpe `-0.25`, MaxDD `-9.14%`, Carhart alpha `-1.85%`) at `1.0x` TCA and `+5.52%` (Sharpe `-0.34`, MaxDD `-11.78%`, alpha `-2.10%`) at `1.5x` TCA.
- **Cash Yield Convention:** Idle cash earns strictly `t-1` lagged daily 3-month T-bill yield (`DGS3MO / 100.0 / 252.0`, forward-filled and clipped `>= 0.0`, falling back to `ff_factors_daily` `RF`) on `cash_weight = max(0.0, 1.0 - sum(abs(weights)))`.
- **Production Safety:** `journal/paper_portfolio.json` and live production alerts were never accessed or modified.
