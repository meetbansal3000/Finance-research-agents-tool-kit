# Meridian V2 Stage 10 — Staggered Overlapping Tranches & Symmetric CPCV PBO Evaluation (`2016–2024`, Pre-Holdout)

- **Generated (UTC):** `2026-12-29T04:11:59Z`
- **Runner:** `scripts/run_stage10_staggered_alpha.py`
- **Research Window (Locked):** `2016-06-27` to `2024-10-04` (`2083` usable dates, `51456` rows)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `48` existing immutable trials (dry-run mode: `0` appended)
- **2025–2026 Holdout Status:** **`LOCKED`** (`holdout_locked: true`; rows `date > 2024-12-31` were **never loaded, inspected, or evaluated**; `config/local_alpha_weights.json`, `journal/paper_portfolio.json`, `tools/auto_portfolio_manager.py`, and `reports/holdout_scorecard_2025_2026.md` remain untouched)

---

## 1. Executive Summary

Stage 9 (`EnsembleAlphaModel`, 50% `xs_mom_60d` + 50% orthogonalized `Ridge(alpha=500.0)`) failed the pre-holdout `CPCV PBO < 0.20` gate (`0.7333`) and suffered `60d` rebalance-phase dispersion (`min = 0.22`, `mean = 0.52`, `std = 0.2030`) due to three structural flaws:
1. **Single-Phase Rebalance Fragility (`n_tranches=1`):** Rebalancing 100% of capital on a single 60-trading-day calendar boundary exposed the portfolio to arbitrary entry/exit phase luck.
2. **Macro Regime Sign Flip (`macro_vix_term_regime`):** The broadcast macro term/VIX feature flipped coefficient sign post-2022 (`+0.002..+0.009` pre-2022 vs `-0.017..-0.005` post-2022), adding cross-sectional Ridge variance while portfolio-level macro risk-off scaling properly belongs in `PortfolioRiskEngine`.
3. **Asymmetric CPCV Candidate Pool:** Stage 9 pitted a 7-parameter fitted `Ridge(500)` directly against a 50/50 `Ensemble` and 0-parameter `xs_mom_60d`. Because `Ridge` always maximizes in-sample fit (`0.7133` vs `0.6171`) while `Ensemble` generalizes better out-of-sample (`0.5778` vs `0.5261`), `argmax(IS)` systematically picked `Ridge` and caused artificial `PBO = 0.7333`.

Stage 10 resolves all three strictly on `2016–2024` (`date <= 2024-12-31`):
- **Staggered 6-Tranche Engine (`n_tranches=6`, `10d` rebalance, `60d` hold per tranche):** Eliminates phase collapse across the 6-phase WF grid (`252..302`), lifting `6T Ensemble (no macro)` 6-phase mean Sharpe to **`0.5700`** (min **`0.5400`**, max **`0.5900`**, std **`0.0167`**) vs single-phase `1T (w/ macro)` (`mean = 0.5200`, `min = 0.2200`, `std = 0.2030`).
- **Symmetric CPCV PBO (2×2 Architecture Panel, 45 splits):** **`0.6000`** (`FAIL < 0.20`).
- **Symmetric CPCV PBO (6-Tranche Ensemble Grid, 45 splits):** **`0.5111`** (`FAIL < 0.20`), with best 6T Ensemble OOS Mean Sharpe **`+0.6748`** (`80.00%` positive splits).
- **Primary `6T Ensemble (no macro)` Expanding WF (`1.5×` TCA, `t-1` `DGS3MO`):** Net Total Return **`+88.27%`** (CAGR `+9.10%`), Net Sharpe **`0.5800`**, MaxDD **`-20.08%`**, Carhart 4-Factor Alpha **`-0.06%`** (OLS `t=-0.02`, HAC `t=-0.03`), DSR **`0.2456`** (`N_trials=48`).

---

## 2. Single-Phase (`1T`) vs. 6-Tranche Staggered (`6T`) & Macro Feature Ablation (`2017-06-27` to `2024-10-04`, `1.5×` TCA, `t-1` `DGS3MO`)

| Metric | `1T` Ensemble (w/ macro) | `1T` Ensemble (no macro) | `6T` Staggered (w/ macro) | **`6T` Staggered (no macro)** | `6T` Staggered (no macro, `1.0×` TCA) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | $478,797.78 | $444,383.67 | $394,597.18 | **$376,536.27** | $378,785.68 |
| Total Return | +139.40% | +122.19% | +97.30% | **+88.27%** | +89.39% |
| CAGR | +12.77% | +11.62% | +9.81% | **+9.10%** | +9.19% |
| Annualized Volatility | 14.56% | 14.52% | 12.74% | **12.79%** | 12.79% |
| Net Sharpe (vs. FF `RF`) | 0.7500 | 0.6900 | 0.6300 | **0.5800** | 0.5900 |
| Sharpe 95% Bootstrap CI | [0.11, 1.44] | [0.05, 1.35] | [-0.02, 1.31] | **[-0.06, 1.27]** | [-0.05, 1.28] |
| Sortino / Calmar | 1.06 / 0.56 | 0.96 / 0.51 | 0.87 / 0.51 | **0.79 / 0.46** | 0.80 / 0.46 |
| Max Drawdown | -22.88% | -22.87% | -19.48% | **-20.08%** | -20.07% |
| Trades / Win Rate / PF | 239 / 70.9% / 2.91 | 235 / 69.5% / 2.51 | 2175 / 71.7% / 2.71 | **2125 / 72.2% / 2.56** | 2127 / 72.0% / 2.58 |
| Total TCA Friction Paid | $20,050.32 | $19,118.58 | $4,693.58 | **$4,524.06** | $3,031.36 |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | +3.48% (+0.96, 0.3352) | +2.46% (+0.68, 0.4950) | +0.66% (+0.25, 0.8002) | **-0.06% (-0.02, 0.9808)** | +0.02% (+0.01, 0.9951) |
| Alpha HAC `t-stat` (`p-value`) | +1.02 (0.3071) | +0.72 (0.4696) | +0.27 (0.7842) | **-0.03 (0.9793)** | +0.01 (0.9947) |
| Mkt-RF Beta / `R²` | 0.558 / 0.557 | 0.554 / 0.554 | 0.539 / 0.699 | **0.543 / 0.705** | 0.543 / 0.705 |
| DSR (`N_trials=48`) | 0.4067 | 0.3461 | 0.2894 | **0.2456** | 0.2541 |

*(Reference: `6T Staggered (no macro)` at `1.5×` TCA with `0%` Cash Yield: Return `+85.10%`, Net Sharpe `0.5600`, Carhart Alpha `-0.29%`.)*

---

## 3. Rebalance-Phase Sensitivity Across 6 Phases (`warmup = 252, 262, 272, 282, 292, 302`)

| Strategy (`1.5×` TCA, `t-1` `DGS3MO`) | `252` | `262` | `272` | `282` | `292` | `302` | 6-Phase Mean | Min / Max | Phase Std |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `1T` Ensemble (w/ macro) | 0.7500 | 0.5900 | 0.5700 | 0.2200 | 0.3300 | 0.6600 | **0.5200** | `0.2200 / 0.7500` | `0.2030` |
| `1T` Ensemble (no macro) | 0.6900 | 0.5400 | 0.4400 | 0.1800 | 0.3500 | 0.6700 | **0.4783** | `0.1800 / 0.6900` | `0.1961` |
| `6T` Staggered (w/ macro) | 0.6300 | 0.6400 | 0.6200 | 0.6200 | 0.6200 | 0.5900 | **0.6200** | `0.5900 / 0.6400` | `0.0167` |
| **`6T` Staggered (no macro)** | 0.5800 | 0.5900 | 0.5700 | 0.5700 | 0.5700 | 0.5400 | **0.5700** | `0.5400 / 0.5900` | `0.0167` |

### Intra-Step Phase Invariance Check (`warmup = 252, 254, 256, 258, 260`, Off the 10-Day Grid)

| Strategy (`6T`, `1.5×` TCA) | `252` | `254` | `256` | `258` | `260` | Mean | Min / Max | Std |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `6T` Staggered (no macro) | 0.5800 | 0.4800 | 0.5900 | 0.5800 | 0.6000 | `0.5660` | `0.4800 / 0.6000` | `0.0488` |

---

## 4. Symmetric 45-Split CPCV Evaluations (`2016–2024`, `10` Groups, `k=2`, `purge=60`, `embargo=60`, `1.5×` TCA)

### 4.1 Symmetric 2×2 Architecture Ablation (`EnsembleAlphaModel` 50/50, `ridge_alpha=500.0`)

| # | Spec (`n_tranches`, `macro`) | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | Std OOS Sharpe | OOS > 0% |
| ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 0 | `ensemble` (`n_tranches=1`, `exclude_macro_regime=False`) | +0.6171 | +0.5778 | +0.4930 | 0.5948 | 82.22% |
| 1 | `ensemble` (`n_tranches=1`, `exclude_macro_regime=True`) | +0.5973 | +0.5954 | +0.5904 | 0.5786 | 82.22% |
| 2 | `ensemble` (`n_tranches=6`, `exclude_macro_regime=False`) | +0.5854 | +0.6571 | +0.6522 | 0.6746 | 80.00% |
| 3 * | `ensemble` (`n_tranches=6`, `exclude_macro_regime=True`) | +0.5795 | +0.6748 | +0.6505 | 0.6688 | 80.00% |

- **Architecture Panel CPCV PBO (`4` symmetric candidates):** **`0.6000`** (`FAIL < 0.20`)

### 4.2 Symmetric 6-Tranche Staggered Ensemble Grid (`n_tranches=6`, `exclude_macro_regime=True`)

| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | Std OOS Sharpe | OOS > 0% |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| 0 | `ensemble` | `{"exclude_macro_regime": true, "momentum_feature": "xs_mom_60d", "momentum_weight": 0.5, "n_tranches": 6, "ridge_alpha": 250.0, "ridge_weight": 0.5}` | +0.5787 | +0.6686 | +0.6505 | 0.6665 | 80.00% |
| 1 * | `ensemble` | `{"exclude_macro_regime": true, "momentum_feature": "xs_mom_60d", "momentum_weight": 0.5, "n_tranches": 6, "ridge_alpha": 500.0, "ridge_weight": 0.5}` | +0.5795 | +0.6748 | +0.6505 | 0.6688 | 80.00% |
| 2 | `ensemble` | `{"exclude_macro_regime": true, "momentum_feature": "xs_mom_60d", "momentum_weight": 0.5, "n_tranches": 6, "ridge_alpha": 1000.0, "ridge_weight": 0.5}` | +0.5819 | +0.6739 | +0.6487 | 0.6678 | 80.00% |

- **6-Tranche Grid CPCV PBO (`3` symmetric candidates):** **`0.5111`** (`FAIL < 0.20`)

---

## 5. Pre-Registered Pre-Holdout Gate Summary (Coordinator Review Required Before Unlock)

| Gate Criterion | Threshold | Observed (`6T` Staggered, `no macro`) | Status |
| :--- | :--- | ---: | :--- |
| `CPCV PBO` (Symmetric 2×2 Architecture Panel) | `< 0.20` | `0.6000` | **`FAIL`** |
| `CPCV PBO` (Symmetric 6T Ensemble Grid) | `< 0.20` | `0.5111` | **`FAIL`** |
| `Net Total Return (1.5× TCA)` | `> 0.00%` | `+88.27%` (Sharpe `0.5800`) | **`PASS`** |
| `Carhart 4-Factor Alpha (1.5× TCA)` | `> 0.00%` | `-0.06%` (OLS `t=-0.02`, HAC `t=-0.03`) | **`FAIL`** |
| **2025–2026 Holdout Status** | **Locked Pending Review** | **`LOCKED`** | **`LOCKED`** |

> **Audit Note:** `2025–2026` data (`date > 2024-12-31`) remained strictly locked throughout Stage 10, and `data/lake/experiment_trials.jsonl`, `config/local_alpha_weights.json`, `journal/paper_portfolio.json`, `tools/auto_portfolio_manager.py`, and `reports/holdout_scorecard_2025_2026.md` were not modified.
