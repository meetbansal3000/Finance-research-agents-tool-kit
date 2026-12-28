# Meridian V2 Stage 6 — Local Regularized Alpha Model & Holdout Scorecard (2025–2026)

- **Generated (UTC):** 2026-12-28T23:33:47Z
- **Winning Model (CPCV Mean OOS Sharpe):** `shallow_tree` `{"max_depth": 3, "min_child_samples": 250}` (`horizon=60d`, `top_k=5`)
- **Frozen Artifact:** `config/local_alpha_weights.json` (`sha256=ac212945d8451fa5...`)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `12` trials logged this run | **`N_trials=36` cumulative**
- **Macro Features:** `VIXCLS` available=`True`, `T10Y2Y` available=`True`
- **2025–2026 Holdout Status:** **`LOCKED (Pre-Holdout Gates Failed)`**

## 1. Pre-Holdout Gate Check (2016–2024 Out-of-Sample Walk-Forward)

| Gate Criterion | Threshold | Observed | Status |
| :--- | :--- | ---: | :--- |
| CPCV Probability of Backtest Overfitting (PBO) | `< 0.20` | `0.5333` | `FAIL` |
| Net Total Return at `1.5x` TCAModelV2 Friction | `> 0.00%` | `+79.69%` (Sharpe `0.48`) | `PASS` |
| Kenneth French Carhart 4-Factor Alpha (`1.5x` TCA) | `> 0.00%` | `+0.24%` (t=`+0.06`) | `PASS` |
| **Overall Holdout Unlock Gate** | **All 3 Pass** | **`KEEP LOCKED`** | **`LOCKED`** |

## 2. 2016–2024 CPCV Candidate Grid Summary (`45` Purged & Embargoed Splits, `purge=60, embargo=60`)

| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | OOS > 0% |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: |
| 0 | `ridge` | `{"alpha": 10.0}` | +0.892 | +1.013 | +1.181 | 82.2% |
| 1 | `ridge` | `{"alpha": 100.0}` | +0.891 | +1.009 | +1.181 | 82.2% |
| 2 | `ridge` | `{"alpha": 1000.0}` | +0.896 | +0.985 | +1.041 | 80.0% |
| 3 | `ridge` | `{"alpha": 5000.0}` | +0.898 | +0.975 | +1.006 | 82.2% |
| 4 | `elastic_net` | `{"alpha": 0.0005, "l1_ratio": 0.5}` | +0.883 | +0.995 | +1.041 | 82.2% |
| 5 | `elastic_net` | `{"alpha": 0.001, "l1_ratio": 0.5}` | +0.878 | +0.971 | +1.041 | 82.2% |
| 6 | `elastic_net` | `{"alpha": 0.002, "l1_ratio": 0.7}` | +0.856 | +0.888 | +0.972 | 80.0% |
| 7 | `elastic_net` | `{"alpha": 0.005, "l1_ratio": 0.5}` | +0.811 | +0.837 | +0.914 | 77.8% |
| 8 | `shallow_tree` | `{"max_depth": 2, "min_child_samples": 100}` | +0.873 | +1.201 | +1.274 | 93.3% |
| 9 | `shallow_tree` | `{"max_depth": 2, "min_child_samples": 250}` | +0.873 | +1.206 | +1.274 | 93.3% |
| 10 | `shallow_tree` | `{"max_depth": 3, "min_child_samples": 100}` | +0.841 | +1.383 | +1.261 | 88.9% |
| 11 * | `shallow_tree` | `{"max_depth": 3, "min_child_samples": 250}` | +0.845 | +1.387 | +1.261 | 88.9% |

\* Selected model for expanding-window evaluation and frozen Cold Path export (`PBO = 0.5333`).

## 3. 2016–2024 Expanding-Window OOS Performance (`2017-06-27` to `2024-10-04`, `1831` Days)

| Metric | Local Alpha (`1.0x` TCA) | Local Alpha (`1.5x` TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | $367,357.17 | $359,376.16 | $532,871.94 |
| Total Return | +83.68% | +79.69% | +166.44% |
| CAGR | +8.73% | +8.40% | +14.45% |
| Annualized Volatility | 14.93% | 14.94% | — |
| Net Sharpe (vs. FF RF) | 0.50 | 0.48 | 0.70 |
| Sharpe 95% Bootstrap CI | [-0.16, 1.16] | [-0.18, 1.13] | — |
| Sortino / Calmar | 0.69 / 0.46 | 0.66 / 0.43 | — |
| Max Drawdown | -19.02% | -19.65% | -33.80% |
| Max DD 95% Bootstrap CI | [-43.64%, -14.10%] | [-43.95%, -14.18%] | — |
| Trades / Win Rate / Profit Factor | 213 / 67.9% / 2.13 | 213 / 67.9% / 2.07 | — |
| Total TCA Friction Paid | $11,979.38 | $17,554.89 | $0.00 |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | +0.54% (+0.15, 0.8840) | +0.24% (+0.06, 0.9484) | +0.39% (+0.48, 0.6320) |
| Alpha HAC `t-stat` (`p-value`) | +0.15 (0.8779) | +0.07 (0.9458) | +0.72 (0.4747) |
| Mkt-RF Beta / `R²` | 0.550 / 0.549 | 0.551 / 0.549 | 0.948 / 0.986 |
| DSR (`N_trials=36` from JSONL) | 0.2140 (SR*=0.80) | 0.1987 (SR*=0.80) | — |

## 4. 2025–2026 Holdout Evaluation

> **2025–2026 Holdout Remains STRICTLY LOCKED.** Rows after `2024-12-31` were **never loaded, inspected, or evaluated** during Stage 6.

**Failed Gate(s):**
- PBO < 0.20 (observed 0.5333)

No hyperparameters, features, or portfolio rules were tuned after observing the gate result. The frozen 2016–2024 Cold Path artifact (`config/local_alpha_weights.json`) is exported for reproducibility and auditability, and 2025–2026 remains preserved untouched for future genuine research iterations.

## 5. Methodological & Audit Notes

- **Zero-Lookahead Feature Guarantee:** All `8` features (`xs_mom_20d, xs_mom_60d, xs_mom_120d, vol_adj_ret_20d, atr_pct_14d, rvol_20d, dist_50dma, macro_vix_term_regime`) shift OHLCV and FRED macro series (`VIXCLS`, `T10Y2Y`) strictly by `+1` bar prior to rolling windows and cross-sectional z-scoring (`compute_lagged_features`).
- **Stage 6 Refinement (`horizon=60d` + `dist_50dma > 0` Trend Gate):** Quarterly `60d` horizon matches `xs_mom_60d`/`xs_mom_120d` and cuts rebalance turnover 3x; gating out assets below their lagged 50-DMA lowers max drawdown and turns 1.5x TCA Carhart alpha positive while preserving strict zero lookahead.
- **Trial Accounting:** Every candidate evaluation appends an immutable JSON line to `data/lake/experiment_trials.jsonl`; `N_trials` supplied to `compute_deflated_sharpe_ratio` is read directly from that file.
- **Stage 5 Comparison:** Stage 5 AutoPilot baseline (2016–2024) returned `+8.35%` (Sharpe `-0.25`, MaxDD `-9.14%`, Carhart alpha `-1.85%`) at `1.0x` TCA and `+5.52%` (Sharpe `-0.34`, MaxDD `-11.78%`, alpha `-2.10%`) at `1.5x` TCA.
- **Cash Yield Convention:** Unallocated cash earns `0.0%` (conservative; matches Stage 5 baseline).
- **Production Safety:** `journal/paper_portfolio.json` and live production alerts were never accessed or modified.
