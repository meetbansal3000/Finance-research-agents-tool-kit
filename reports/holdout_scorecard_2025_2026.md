# Meridian V2 Stage 6 — Local Regularized Alpha Model & Holdout Scorecard (2025–2026)

- **Generated (UTC):** 2026-12-28T13:34:39Z
- **Winning Model (CPCV Mean OOS Sharpe):** `shallow_tree` `{"max_depth": 2, "min_child_samples": 100}` (`horizon=20d`, `top_k=5`)
- **Frozen Artifact:** `config/local_alpha_weights.json` (`sha256=d34fcd30aa84ce90...`)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `12` trials logged this run | **`N_trials=24` cumulative**
- **Macro Features:** `VIXCLS` available=`True`, `T10Y2Y` available=`True`
- **2025–2026 Holdout Status:** **`LOCKED (Pre-Holdout Gates Failed)`**

## 1. Pre-Holdout Gate Check (2016–2024 Out-of-Sample Walk-Forward)

| Gate Criterion | Threshold | Observed | Status |
| :--- | :--- | ---: | :--- |
| CPCV Probability of Backtest Overfitting (PBO) | `< 0.20` | `0.3111` | `FAIL` |
| Net Total Return at `1.5x` TCAModelV2 Friction | `> 0.00%` | `+51.22%` (Sharpe `0.27`) | `PASS` |
| Kenneth French Carhart 4-Factor Alpha (`1.5x` TCA) | `> 0.00%` | `-4.69%` (t=`-1.20`) | `FAIL` |
| **Overall Holdout Unlock Gate** | **All 3 Pass** | **`KEEP LOCKED`** | **`LOCKED`** |

## 2. 2016–2024 CPCV Candidate Grid Summary (`45` Purged & Embargoed Splits, `purge=20, embargo=20`)

| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | OOS > 0% |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: |
| 0 | `ridge` | `{"alpha": 10.0}` | +0.700 | +0.744 | +0.875 | 80.0% |
| 1 | `ridge` | `{"alpha": 100.0}` | +0.698 | +0.742 | +0.875 | 80.0% |
| 2 | `ridge` | `{"alpha": 1000.0}` | +0.692 | +0.741 | +0.849 | 80.0% |
| 3 | `ridge` | `{"alpha": 5000.0}` | +0.707 | +0.756 | +0.711 | 86.7% |
| 4 | `elastic_net` | `{"alpha": 0.0005, "l1_ratio": 0.5}` | +0.692 | +0.723 | +0.738 | 80.0% |
| 5 | `elastic_net` | `{"alpha": 0.001, "l1_ratio": 0.5}` | +0.689 | +0.760 | +0.754 | 84.4% |
| 6 | `elastic_net` | `{"alpha": 0.002, "l1_ratio": 0.7}` | +0.674 | +0.783 | +0.789 | 84.4% |
| 7 | `elastic_net` | `{"alpha": 0.005, "l1_ratio": 0.5}` | +0.678 | +0.787 | +0.790 | 84.4% |
| 8 * | `shallow_tree` | `{"max_depth": 2, "min_child_samples": 100}` | +0.822 | +1.044 | +0.905 | 91.1% |
| 9 | `shallow_tree` | `{"max_depth": 2, "min_child_samples": 250}` | +0.823 | +1.038 | +0.905 | 88.9% |
| 10 | `shallow_tree` | `{"max_depth": 3, "min_child_samples": 100}` | +0.772 | +0.783 | +0.684 | 91.1% |
| 11 | `shallow_tree` | `{"max_depth": 3, "min_child_samples": 250}` | +0.744 | +0.797 | +0.714 | 88.9% |

\* Selected model for expanding-window evaluation and frozen Cold Path export (`PBO = 0.3111`).

## 3. 2016–2024 Expanding-Window OOS Performance (`2017-06-27` to `2024-12-02`, `1871` Days)

| Metric | Local Alpha (`1.0x` TCA) | Local Alpha (`1.5x` TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | $314,464.54 | $302,430.89 | $561,376.55 |
| Total Return | +57.23% | +51.22% | +180.69% |
| CAGR | +6.29% | +5.73% | +14.92% |
| Annualized Volatility | 18.75% | 18.77% | — |
| Net Sharpe (vs. FF RF) | 0.30 | 0.27 | 0.72 |
| Sharpe 95% Bootstrap CI | [-0.32, 0.97] | [-0.34, 0.94] | — |
| Sortino / Calmar | 0.41 / 0.18 | 0.38 / 0.16 | — |
| Max Drawdown | -34.65% | -34.77% | -33.80% |
| Max DD 95% Bootstrap CI | [-61.87%, -16.03%] | [-62.78%, -16.24%] | — |
| Trades / Win Rate / Profit Factor | 628 / 62.9% / 1.43 | 626 / 62.0% / 1.38 | — |
| Total TCA Friction Paid | $20,209.85 | $29,052.28 | $0.00 |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | -4.16% (-1.07, 0.2852) | -4.69% (-1.20, 0.2300) | +0.31% (+0.38, 0.7043) |
| Alpha HAC `t-stat` (`p-value`) | -1.10 (0.2732) | -1.23 (0.2192) | +0.56 (0.5764) |
| Mkt-RF Beta / `R²` | 0.763 / 0.681 | 0.763 / 0.681 | 0.949 / 0.986 |
| DSR (`N_trials=24` from JSONL) | 0.1243 (SR*=0.73) | 0.1083 (SR*=0.73) | — |

## 4. 2025–2026 Holdout Evaluation

> **2025–2026 Holdout Remains STRICTLY LOCKED.** Rows after `2024-12-31` were **never loaded, inspected, or evaluated** during Stage 6.

**Failed Gate(s):**
- PBO < 0.20 (observed 0.3111)
- Carhart 4-factor alpha > 0% at 1.5x TCA (observed -4.69%)

No hyperparameters, features, or portfolio rules were tuned after observing the gate result. The frozen 2016–2024 Cold Path artifact (`config/local_alpha_weights.json`) is exported for reproducibility and auditability, and 2025–2026 remains preserved untouched for future genuine research iterations.

## 5. Methodological & Audit Notes

- **Zero-Lookahead Feature Guarantee:** All `8` features (`xs_mom_20d, xs_mom_60d, xs_mom_120d, vol_adj_ret_20d, atr_pct_14d, rvol_20d, dist_50dma, macro_vix_term_regime`) shift OHLCV and FRED macro series (`VIXCLS`, `T10Y2Y`) strictly by `+1` bar prior to rolling windows and cross-sectional z-scoring (`compute_lagged_features`).
- **Trial Accounting:** Every candidate evaluation appends an immutable JSON line to `data/lake/experiment_trials.jsonl`; `N_trials` supplied to `compute_deflated_sharpe_ratio` is read directly from that file. Run 1 (`12` rows) uncovered a caller bug passing daily returns instead of the equity curve into `calculate_institutional_metrics`; Run 2 re-executed the identical pre-specified 12-config grid with zero feature, hyperparameter, or rule changes, preserving all `24` immutable lines (`N_trials=24`, conservative `SR*=0.73`).
- **Stage 5 Comparison:** Stage 5 AutoPilot baseline (2016–2024) returned `+8.35%` (Sharpe `-0.25`, MaxDD `-9.14%`, Carhart alpha `-1.85%`) at `1.0x` TCA and `+5.52%` (Sharpe `-0.34`, MaxDD `-11.78%`, alpha `-2.10%`) at `1.5x` TCA.
- **Cash Yield Convention:** Unallocated cash earns `0.0%` (conservative; matches Stage 5 baseline).
- **Production Safety:** `journal/paper_portfolio.json` and live production alerts were never accessed or modified.
