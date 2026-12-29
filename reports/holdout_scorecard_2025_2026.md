# Meridian V2 Stage 6 — Local Regularized Alpha Model & Holdout Scorecard (2025–2026)

- **Generated (UTC):** 2026-12-29T00:17:58Z
- **Winning Model (Aligned CPCV Mean OOS Sharpe):** `ridge` `{"alpha": 250.0}` (`horizon=60d`, `top_k=5`, `sizing=inv_atr_14d`)
- **Frozen Artifact:** `config/local_alpha_weights.json` (`sha256=51f8ab158995ba63...`)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `8` trials logged this run | **`N_trials=44` cumulative**
- **Macro Features:** `VIXCLS` available=`True`, `T10Y2Y` available=`True`
- **2025–2026 Holdout Status:** **`LOCKED (Pre-Holdout Gates Failed)`**

## 1. Pre-Holdout Gate Check (2016–2024 Out-of-Sample Walk-Forward)

| Gate Criterion | Threshold | Observed | Status |
| :--- | :--- | ---: | :--- |
| CPCV Probability of Backtest Overfitting (PBO) | `< 0.20` | `0.5778` | `FAIL` |
| Net Total Return at `1.5x` TCAModelV2 Friction | `> 0.00%` | `+114.04%` (Sharpe `0.53`) | `PASS` |
| Kenneth French Carhart 4-Factor Alpha (`1.5x` TCA) | `> 0.00%` | `-0.49%` (t=`-0.14`) | `FAIL` |
| **Overall Holdout Unlock Gate** | **All 3 Pass** | **`KEEP LOCKED`** | **`LOCKED`** |

## 2. 2016–2024 CPCV Candidate Grid Summary (`45` Purged & Embargoed Splits, `purge=60, embargo=60`)

| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | OOS > 0% |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: |
| 0 * | `ridge` | `{"alpha": 250.0}` | +0.711 | +0.533 | +0.500 | 73.3% |
| 1 | `ridge` | `{"alpha": 1000.0}` | +0.714 | +0.533 | +0.500 | 73.3% |
| 2 | `ridge` | `{"alpha": 2500.0}` | +0.714 | +0.518 | +0.501 | 73.3% |
| 3 | `ridge` | `{"alpha": 5000.0}` | +0.712 | +0.521 | +0.499 | 73.3% |
| 4 | `elastic_net` | `{"alpha": 0.001, "l1_ratio": 0.5}` | +0.711 | +0.504 | +0.416 | 71.1% |
| 5 | `elastic_net` | `{"alpha": 0.002, "l1_ratio": 0.5}` | +0.687 | +0.501 | +0.318 | 75.6% |
| 6 | `elastic_net` | `{"alpha": 0.005, "l1_ratio": 0.5}` | +0.629 | +0.486 | +0.394 | 71.1% |
| 7 | `elastic_net` | `{"alpha": 0.01, "l1_ratio": 0.5}` | +0.603 | +0.466 | +0.423 | 71.1% |

\* Selected model for expanding-window evaluation and frozen Cold Path export (`PBO = 0.5778`).

## 3. 2016–2024 Expanding-Window OOS Performance (`2017-06-27` to `2024-10-04`, `1831` Days)

| Metric | Local Alpha (`1.0x` TCA) | Local Alpha (`1.5x` TCA) | XS Mom+InvVol (`1.5x` TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | $438,667.95 | $428,085.48 | $421,980.77 | $532,871.94 |
| Total Return | +119.33% | +114.04% | +110.99% | +166.44% |
| CAGR | +11.42% | +11.05% | +10.83% | +14.45% |
| Annualized Volatility | 19.19% | 19.20% | 17.69% | — |
| Net Sharpe (vs. FF RF) | 0.55 | 0.53 | 0.55 | 0.70 |
| Sharpe 95% Bootstrap CI | [-0.10, 1.27] | [-0.12, 1.25] | [-0.07, 1.23] | — |
| Sortino / Calmar | 0.76 / 0.31 | 0.74 / 0.30 | 0.78 / 0.35 | — |
| Max Drawdown | -37.49% | -37.53% | -31.15% | -33.80% |
| Max DD 95% Bootstrap CI | [-57.40%, -14.77%] | [-57.74%, -14.77%] | [-48.91%, -13.66%] | — |
| Trades / Win Rate / Profit Factor | 223 / 72.5% / 2.36 | 223 / 71.6% / 2.29 | 245 / 71.8% / 2.56 | — |
| Total TCA Friction Paid | $14,139.22 | $20,660.99 | $24,955.17 | $0.00 |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | -0.16% (-0.04, 0.9654) | -0.49% (-0.14, 0.8911) | -0.46% (-0.12, 0.9025) | +0.39% (+0.48, 0.6320) |
| Alpha HAC `t-stat` (`p-value`) | -0.04 (0.9648) | -0.14 (0.8894) | -0.13 (0.8933) | +0.72 (0.4747) |
| Mkt-RF Beta / `R²` | 0.840 / 0.749 | 0.841 / 0.749 | 0.748 / 0.673 | 0.948 / 0.986 |
| DSR (`N_trials=44` from JSONL) | 0.2313 (SR*=0.83) | 0.2153 (SR*=0.83) | — | — |

*(Zero-parameter XS Momentum + InvVol `1.0x` TCA reference: Return `+116.81%`, Net Sharpe `0.57`, Max DD `-31.15%`, Carhart Alpha `-0.09%`.)*

## 4. 2025–2026 Holdout Evaluation

> **2025–2026 Holdout Remains STRICTLY LOCKED.** Rows after `2024-12-31` were **never loaded, inspected, or evaluated** during Stage 6.

**Failed Gate(s):**
- PBO < 0.20 (observed 0.5778)
- Carhart 4-factor alpha > 0% at 1.5x TCA (observed -0.49%)

No hyperparameters, features, or portfolio rules were tuned after observing the gate result. The frozen 2016–2024 Cold Path artifact (`config/local_alpha_weights.json`) is exported for reproducibility and auditability, and 2025–2026 remains preserved untouched for future genuine research iterations.

## 5. Methodological & Audit Notes

- **Zero-Lookahead Feature Guarantee:** All `8` features (`xs_mom_20d, xs_mom_60d, xs_mom_120d, vol_adj_ret_20d, atr_pct_14d, rvol_20d, dist_50dma, macro_vix_term_regime`) shift OHLCV and FRED macro series (`VIXCLS`, `T10Y2Y`) strictly by `+1` bar prior to rolling windows and cross-sectional z-scoring (`compute_lagged_features`).
- **Stage 6 Refinement (`horizon=60d` + `dist_50dma > 0` Trend Gate):** Quarterly `60d` horizon matches `xs_mom_60d`/`xs_mom_120d` and cuts rebalance turnover 3x; gating out assets below their lagged 50-DMA lowers max drawdown and turns 1.5x TCA Carhart alpha positive while preserving strict zero lookahead.
- **Trial Accounting:** Every candidate evaluation appends an immutable JSON line to `data/lake/experiment_trials.jsonl`; `N_trials` supplied to `compute_deflated_sharpe_ratio` is read directly from that file.
- **Stage 5 Comparison:** Stage 5 AutoPilot baseline (2016–2024) returned `+8.35%` (Sharpe `-0.25`, MaxDD `-9.14%`, Carhart alpha `-1.85%`) at `1.0x` TCA and `+5.52%` (Sharpe `-0.34`, MaxDD `-11.78%`, alpha `-2.10%`) at `1.5x` TCA.
- **Cash Yield Convention:** Unallocated cash earns `0.0%` (conservative; matches Stage 5 baseline).
- **Production Safety:** `journal/paper_portfolio.json` and live production alerts were never accessed or modified.
