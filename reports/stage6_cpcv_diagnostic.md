# Stage 6 CPCV-vs-OOS Sharpe Diagnostic Report (`2016–2024`, Pre-Holdout)

## 1. Executive Summary

Prior Stage 6 validation (`207bca8`) reported a **2.89× discrepancy** between Combinatorial Purged Cross-Validation (CPCV) mean OOS Sharpe (**`+1.3873`**) and realized expanding-window OOS portfolio Sharpe (**`0.4800`** at `1.5× TCAModelV2`, **`0.5000`** at `1.0× TCAModelV2`) for the selected `shallow_tree` (`max_depth=3, min_child_samples=250`) model.

Empirical ablation on the locked `2016–2024` research lake (`date <= 2024-12-31`, 45 purged/embargoed CPCV splits with `purge=60, embargo=60`) isolates the exact structural causes and closes the gap from **`+1.3873` vs `0.4800`** down to **`+0.4344` vs `0.4800`** (aligned within `0.046` Sharpe).

---

## 2. Step-by-Step Empirical Decomposition (`shallow_tree`, `max_depth=3, min_child_samples=250`)

| Ablation Stage | Evaluation Rules | CPCV Mean OOS Sharpe | CPCV Median OOS Sharpe | Delta vs. Previous |
| :--- | :--- | ---: | ---: | ---: |
| 1. Legacy `_score_predictions_by_date` | 60d non-overlapping excess return blocks, no trend gate, `1/k` concentration, flat 12 bps cost, concatenated test groups | **`+1.3873`** | `+1.2605` | — |
| 2. + `dist_50dma > 0` Trend Gate | Filters out assets below lagged 50-DMA (`_score_with_trend_gate`) | `+1.2224` | `+1.0388` | `-0.1649` |
| 3. + Fixed `1/top_k` (`1/5`) Slot Weights | Cash drag on unallocated slots when fewer than 5 ETFs pass gate | `+1.2388` | `+1.0461` | `+0.0164` |
| 4. + Split Non-Contiguous Test Blocks | Evaluates each contiguous test block independently from its first date instead of stepping across 2-group seams | `+0.5681` | `+0.3930` | **`-0.6707`** |
| 5. + Daily MTM + `1.0× TCAModelV2` + `0%` Cash | Daily mark-to-market equity (`252/yr` vs `4.2/yr`), `RF` subtracted from daily returns, `TCAModelV2` fees/spread/impact, integer shares | `+0.4477` | `+0.3688` | `-0.1204` |
| 6. + `1.5× TCAModelV2` Friction (Aligned CPCV) | Exact `1.5×` TCA parity with OOS portfolio simulator | **`+0.4344`** | **`+0.3574`** | `-0.0133` |
| **Reference: Expanding WF OOS (`1.5×` TCA)** | **`scripts/run_local_alpha_stage6.py` (`2017-06-27` to `2024-10-04`)** | **`+0.4800`** | — | `+0.0456` vs. Stage 6 |

---

## 3. Root Causes Identified

1. **Concatenated Non-Contiguous CPCV Test Blocks (`-0.671` Sharpe inflation):**
   - In 36 of the 45 `(10, 2)` CPCV splits, the two test groups are non-contiguous (`len ≈ 417` dates with a multi-year gap at index `209`, e.g., Split 2).
   - Stepping `range(0, n_dates, 60)` across the concatenated array (`pos = 0, 60, 120, 180, 240, ...`) caused the second block's first 31–59 days (`pos = 209..239`) to be skipped entirely and phase-shifted rebalance dates across multi-year seams. Evaluating each contiguous test block from its own start index immediately cuts mean OOS Sharpe from `+1.2388` to `+0.5681`.
2. **60-Day Block Smoothing vs. Daily Mark-to-Market Volatility & `0%` Cash Yield (`-0.120` Sharpe):**
   - `_score_predictions_by_date` computed Sharpe across ~6–7 discrete 60-day `target_fwd_ret` blocks (`sqrt(252/60)` scaling), masking intra-quarter drawdowns (e.g., Feb–Mar 2020) and implicitly earning `RF` on cash (because `target_fwd_ret` already subtracted `rf_fwd`).
   - The OOS simulator marks portfolio equity daily at `Close` (`sqrt(252)` scaling), earns `0%` on unallocated cash during trend-off regimes, and incurs `mean(r_t - RF_t) / std(r_t)` daily Sharpe drag.
3. **Missing `dist_50dma > 0` Trend Gate in Legacy CPCV (`-0.165` Sharpe):**
   - `scripts/run_local_alpha_stage6.py` applied `_score_with_trend_gate` (`dist_50dma > 0`), whereas `_score_predictions_by_date` inside `evaluate_candidates_cpcv` did not apply the 50-DMA gate, scoring a different strategy during model selection than during walk-forward execution.
4. **`TCAModelV2` (`1.5×`) vs. Flat 12 bps & Integer Share Rounding (`-0.013` Sharpe):**
   - Realized execution pays tiered half-spreads, Almgren-Chriss ADV impact, regulatory/TAF fees (`× 1.5`), and whole-share cash constraints rather than a flat `12 bps` approximation.
5. **Model Variance (`shallow_tree` vs. Regularized Linear Models):**
   - Once evaluated under the aligned daily `1.5×` TCA simulator, `shallow_tree` (`max_depth=3, min_child_samples=250`) drops to **`+0.4344`** CPCV mean OOS Sharpe, underperforming strongly regularized `RidgeAlphaModel` (`+0.4952` to `+0.5075` equal-weight; `+0.5184` to `+0.5340` inverse-volatility weighted).

---

## 4. Remediation Implemented

`evaluate_candidates_cpcv` in `tools/calc/local_alpha_model.py` and `scripts/run_local_alpha_stage6.py` now share a single canonical daily portfolio simulator (`simulate_portfolio_from_panels`):
- Enforces identical `t-1` lagging, `dist_50dma > 0` trend gating, `60d` rebalance cadence, `1/top_k` slot cash budget (with `1/atr_pct_14d` inverse-volatility weighting), `0%` cash yield, and `1.5× TCAModelV2` friction.
- Evaluates each contiguous train/test block independently without stepping across CPCV group seams.
