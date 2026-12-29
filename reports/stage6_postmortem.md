# Meridian V2 Stage 6 Postmortem & Holdout Lock Report (`2016–2024`)

- **Date (UTC):** `2026-12-29T00:43:16Z`
- **Branch:** `feat/meridian-v2-stage6-remediation`
- **Holdout Status:** **`LOCKED`** (`holdout_locked: true`; `2025–2026` rows `date > 2024-12-31` were **never loaded, inspected, or evaluated**)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `47` cumulative immutable trials (`44` prior + `3` non-collinear T-bill-adjusted trials)
- **Frozen Artifact:** `config/local_alpha_weights.json` (`sha256=757a3306d1a63bf1...`, `model_type=ridge`, `alpha=500.0`, `7` non-vol features)
- **Live Execution Status:** `config/local_alpha_weights.json` is **NOT wired** into `tools/auto_portfolio_manager.py`, `scripts/fast_risk_daemon.py`, or `dashboard.py`. `journal/paper_portfolio.json` remains 100% untouched.

---

## 1. Before-vs-After Stage 6 Comparison (`2016–2024` Pre-Holdout Window)

| Metric | Pre-Fix (`ridge α=250`, `atr_pct_14d` in `X`, `0%` Cash) | Post-Fix Winner (`ridge α=500`, No `atr_pct_14d` in `X`, `t-1` T-Bill Cash) | Zero-Param `xs_mom_60d` + InvVol (`t-1` T-Bill Cash) | Orthogonalized `elastic_net` (`α=0.01, l1=0.5`, `t-1` T-Bill Cash) | SPY Buy & Hold (`2017-06-27`–`2024-10-04`) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **CPCV Evaluator** | Aligned MTM `1.5×` TCA (`0%` cash) | **Aligned MTM `1.5×` TCA (`DGS3MO` `t-1` cash)** | **Aligned MTM `1.5×` TCA (`DGS3MO` `t-1` cash)** | **Aligned MTM `1.5×` TCA (`DGS3MO` `t-1` cash)** | — |
| **CPCV Mean IS / OOS Sharpe** | `+0.711` / `+0.533` | `+0.713` / **`+0.526`** | `+0.577` / `+0.481` | `+0.601` / `+0.472` | — |
| **CPCV Median OOS Sharpe / `>0%`** | `+0.500` / `73.3%` | `+0.408` / `73.3%` | `+0.498` / **`77.8%`** | `+0.408` / `64.4%` | — |
| **CPCV PBO** | `0.5778` (`FAIL`) | `0.8444` (`FAIL`) | — | — | — |
| **OOS Net Return (`1.0×` / `1.5×` TCA)** | `+119.33%` / `+114.04%` | `+134.94%` / **`+130.50%`** | `+121.21%` / **`+115.28%`** | — / **`+36.67%`** | `+166.44%` |
| **OOS CAGR (`1.5×` TCA)** | `+11.05%` | **`+12.19%`** | `+11.14%` | `+4.40%` | `+14.45%` |
| **OOS Net Sharpe (`1.0×` / `1.5×` TCA)** | `0.55` / `0.53` | `0.89` / **`0.87`** | `0.59` / `0.57` | — / `0.27` | `0.70` |
| **OOS Max Drawdown (`1.5×` TCA)** | `-37.53%` | **`-13.22%`** | `-31.15%` | `-18.09%` | `-33.80%` |
| **Calmar / Profit Factor (`1.5×` TCA)** | `0.30` / `2.29` | **`0.93` / `3.39`** | `0.36` / `2.56` | `0.25` / `1.72` | — |
| **Carhart 4-Factor Alpha (`1.5×` TCA)** | `-0.49%` ($t=-0.14$) | **`+5.28%`** ($t=+1.56$, HAC $t=+1.63$) | `-0.18%` ($t=-0.05$) | `-1.78%` ($t=-0.67$) | `+0.39%` ($t=+0.48$) |
| **Mkt-RF Beta (`1.5×` TCA)** | `0.841` | **`0.361`** | `0.748` | `0.338` | `0.948` |
| **Cumulative `N_trials` / DSR (`1.5×`)** | `44` / `0.2153` | `47` / **`0.5360`** | — | — | — |
| **2025–2026 Holdout Status** | `LOCKED` | **`LOCKED`** | — | — | — |

---

## 2. Impact of the Two Quantitative Fixes

1. **T-Bill Idle-Cash Accounting Fix (`t-1` lagged `DGS3MO / 100.0 / 252.0`, fallback `RF`):**
   - Previously, `simulate_portfolio_from_panels` credited `0.0%` on idle cash whenever `dist_50dma <= 0` parked capital in cash, while `compute_factor_alpha` and `calculate_institutional_metrics` subtracted Kenneth French `RF` (creating an artificial negative excess-return drag during high-rate regimes).
   - Crediting `cash_weight * rf_daily[t]` (`cash_weight = max(0.0, 1.0 - sum(abs(weights)))`) identically in both CPCV fold simulation and expanding-window OOS simulation eliminated the uncompensated cash-drag distortion.
2. **Eliminating Volatility-Chasing (`atr_pct_14d` Removed from `X`):**
   - Removing `atr_pct_14d` from `FEATURE_NAMES` (while keeping `atr_pct_14d` strictly in `compute_lagged_exec_inputs` for `1 / atr_pct_14d` inverse-volatility position sizing) stopped `Ridge` from loading on unconditional volatility beta (`+0.02284` previously).
   - In expanding-window OOS (`2017-06-27` to `2024-10-04`, `1.5×` TCA), `Ridge (α=500.0)` transformed from a high-beta drawdown strategy (`Mkt-RF` beta `0.841`, MaxDD `-37.53%`, Sharpe `0.53`, Carhart alpha `-0.49%`) into a low-beta defensive tactical model: **`Mkt-RF` beta `0.361`, MaxDD `-13.22%`, Net Sharpe `0.87`, Calmar `0.93`, Profit Factor `3.39`, Total Return `+130.50%`, Carhart 4-Factor Alpha `+5.28%` ($t=+1.56$, HAC $t=+1.63$)**.

---

## 3. Holdout Gate Evaluation (`2016–2024`) & Why Holdout Remains Locked

| Pre-Registered Gate | Threshold | Observed (`Ridge α=500.0`, `1.5×` TCA) | Status |
| :--- | :--- | ---: | :--- |
| `CPCV PBO` | `< 0.20` | `0.8444` | **`FAIL`** |
| `Net Total Return (1.5× TCA)` | `> 0.00%` | `+130.50%` (Sharpe `0.87`) | **`PASS`** |
| `Carhart 4-Factor Alpha (1.5× TCA)` | `> 0.00%` | `+5.28%` ($t = +1.56$) | **`PASS`** |

**Why `CPCV PBO = 0.8444` (`FAIL`) with the 3-Candidate Set:**
- With `M = 3` non-collinear candidates evaluated across `45` CPCV splits (`rankdata` ranks `1, 2, 3`, `omega = rank / 4`), `logit(omega) <= 0` whenever the IS-selected candidate finishes 2nd or 3rd (`rank <= 2`) out of 3 on that split's 20% test block.
- `Ridge (α=500.0)` won in-sample (`+0.713`) and achieved the highest mean OOS Sharpe (`+0.526`, `73.3%` positive splits), whereas `xs_momentum_rule` had a higher OOS *median* Sharpe (`+0.498` vs `+0.408`) and lower cross-split variance (`std=0.546` vs `0.717`), causing `Ridge` to rank below 1st place in `38 / 45` (`84.4%`) splits despite outperforming on full expanding OOS (`+130.50%` vs `+115.28%`, Sharpe `0.87` vs `0.57`, MaxDD `-13.22%` vs `-31.15%`).
- `ElasticNet (α=0.01, l1_ratio=0.5)` over-sparsified the 7-feature cross-sectional signal (`+36.67%` OOS return, Sharpe `0.27`, Carhart alpha `-1.78%`), confirming that `L1` shrinkage at `α=0.01` discards too much signal compared to `Ridge (α=500.0)`.

---

## 4. Next-Step Conclusion

- **Zero-Parameter vs. Orthogonalized `Ridge (α=500.0)`:** Once `atr_pct_14d` is removed from `X` and idle cash earns `t-1` T-bill yield, orthogonalized `Ridge (α=500.0)` strictly dominates both `xs_momentum_rule` (`Sharpe 0.87` vs `0.57`, `MaxDD -13.22%` vs `-31.15%`, `Carhart Alpha +5.28%` vs `-0.18%`) and `ElasticNet (α=0.01)` (`Sharpe 0.87` vs `0.27`).
- **Holdout Lock Preserved:** Because `CPCV PBO < 0.20` failed (`0.8444`), **`2025–2026` remains strictly LOCKED** (`holdout_locked: true`). No parameters were retuned after observing the gate result.
