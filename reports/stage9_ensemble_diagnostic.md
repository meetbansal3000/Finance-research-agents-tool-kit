# Meridian V2 Phase 9B — CPCV-vs-WF Diagnostic & 50/50 Fixed-Weight Ensemble Evaluation (`2016–2024`, Pre-Holdout)

- **Generated (UTC):** `2026-12-29T01:46:37Z`
- **Branch:** `feat/meridian-v3-risk-shadow-ci-mcp`
- **Runner:** `scripts/run_stage9_ensemble.py`
- **Model Spec:** Zero-grid-search 50/50 Fixed-Weight `EnsembleAlphaModel` (`0.50 * xs_z(xs_mom_60d)` + `0.50 * xs_z(orthogonalized Ridge(alpha=500.0))` with `atr_pct_14d` excluded from `X`, `dist_50dma > 0` trend gate, `1 / atr_pct_14d` sizing, strictly `t-1` `DGS3MO` cash yield)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `48` cumulative immutable trials (`47` prior + `1` Phase 9B ensemble trial `trial-0048-996dd5b1`)
- **2025–2026 Holdout Status:** **`LOCKED`** (`holdout_locked: true`; rows `date > 2024-12-31` were **never loaded, inspected, or evaluated**; `config/local_alpha_weights.json` and `reports/holdout_scorecard_2025_2026.md` remain untouched)

---

## 1. Executive Summary

Following Stage 6 remediation (`4860895`), orthogonalized `Ridge (alpha=500.0)` exhibited a sharp divergence between its **45-split CPCV Mean OOS Sharpe (`+0.5261`)** and its **Expanding Walk-Forward OOS Sharpe (`+0.8700` at `1.5×` TCA with `t-1` `DGS3MO` cash yield; `+0.53` pre-remediation with `atr_pct_14d` in `X` and `0%` cash)**.

Empirical ablation strictly on the locked `2016–2024` research lake (`2,083` usable dates `2016-06-27` to `2024-10-04`) isolates the exact three drivers of this divergence:
1. **Rebalance-Phase Luck & Fold-Length Annualization (`+0.50` Sharpe swing):** `Ridge (alpha=500.0)` at `WF_WARMUP_USABLE_DATES = 252` (`2017-06-27`) lands on a uniquely favorable `60d` rebalance phase (`SR = 0.8700`). Shifting the warmup start by `+10` to `+50` trading days (`262..302`) drops `Ridge` WF Sharpe to **`0.0200`–`0.4600`** with a 6-phase mean of **`0.3617`** (`std = 0.2874`) — matching the pooled 45-split CPCV OOS Sharpe (**`0.3700`**) within `0.008` Sharpe! Meanwhile, averaging 45 short (`~208–417d`) fold Sharpe ratios introduces finite-sample ratio dispersion (`std = 0.7171`) that lifts `mean(SR_split) = +0.5261` above `pooled_sr = +0.3700`.
2. **Causal Expanding Training vs. Future-Regime Leakage in Early CPCV Folds (`~1,474d` vs `252..1,831d`):** `macro_vix_term_regime` flips sign across the 2022 inflation/rate-shock regime (`+0.0022` to `+0.0095` in `2017–2020` vs `-0.0167` to `-0.0048` in `2022–2024`). Causal expanding WF earned **`+1.0087`** Sharpe during `2017–2021` using pre-2022 weights, whereas CPCV splits testing `2017–2021` trained on future `2022–2024` rows (`~1,426–1,607` days/fold).
3. **`2022–2024` `DGS3MO` T-Bill Cash Yield (`+0.026` WF / `+0.022` CPCV):** Crediting strictly `t-1` `DGS3MO / 100 / 252` on idle cash (`5.3%` target cash in `2017–2021` rising to `13.3%` in `2022–2024` for `Ridge`, and `0% -> 20.0%` for `Ensemble`) lifts `Ridge` WF Sharpe from `0.8441` (`0%` cash) to `0.8700` (`+0.0367` in `2022–2024` subperiod) and CPCV mean OOS Sharpe from `0.5037` to `0.5261`.

To eliminate single-model rebalance-phase fragility without any hyperparameter grid search, Phase 9B implements `EnsembleAlphaModel` (50% cross-sectionally standardized `xs_mom_60d` + 50% cross-sectionally standardized orthogonalized `Ridge(alpha=500.0)`). On `2016–2024` at `1.5×` TCA with `t-1` `DGS3MO` cash yield:
- **CPCV (45 splits):** Mean OOS Sharpe **`+0.5778`** (beats both `Ridge` `+0.5261` and `xs_mom_60d` `+0.4807`), `82.22%` positive splits (`37/45`), `std = 0.5948`.
- **Expanding WF (`2017-06-27`–`2024-10-04`):** Net Total Return **`+139.40%`** (CAGR `+12.77%`), Net Sharpe **`0.75`**, MaxDD **`-22.88%`**, Carhart 4-Factor Alpha **`+3.48%`** (`t = +0.96`, HAC `t = +1.02`), and **6-phase WF mean Sharpe `0.5200`** (vs `0.3617` for `Ridge` and `0.4167` for `xs_mom_60d`, with an `11×` higher phase floor of `0.22` vs `0.02`).
- **Holdout Gate Verdict:** `CPCV PBO = 0.7333` (`FAIL < 0.20`), so **`2025–2026` remains strictly LOCKED**.

---

## 2. Empirical Diagnosis: Why Orthogonalized `Ridge (alpha=500.0)` Diverges Between CPCV (`+0.526`) and Expanding WF (`+0.87` / `+0.53`)

### 2.1 Fold-Length Annualization & Rebalance-Phase Sensitivity

In 10-group, `k=2` CPCV (`2,083` usable dates, `purge=60`, `embargo=60`):
- **9 splits** have 1 contiguous test block (`~417` days).
- **36 splits** have 2 non-contiguous test blocks (`~208` days each), evaluated as separate `$200,000` simulations resetting `step_i = 0` at each block boundary before concatenating `daily_returns` (`~415` return observations/split).
- Computing a separate Sharpe ratio per `~415`-day split and averaging across 45 splits yields **`mean(SR_split) = +0.5261`** (`median = +0.4079`, `std = 0.7171`), whereas pooling all 45 OOS daily return vectors into a single variance denominator yields **`pooled_sr = +0.3700`**. Contiguous 417-day splits average **`+0.6283`** vs **`+0.5005`** on 2-block splits.

Crucially, shifting the Expanding WF `60d` rebalance start date by `+10` to `+50` bars from `WF_WARMUP_USABLE_DATES = 252` exposes extreme phase sensitivity in standalone `Ridge (alpha=500.0)`:

| Strategy (`1.5×` TCA, `t-1` `DGS3MO` Cash) | `warmup=252` (`2017-06-27`) | `262` (`07-12`) | `272` (`07-26`) | `282` (`08-09`) | `292` (`08-23`) | `302` (`09-07`) | 6-Phase Mean | Min / Max | Phase Std |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `Ridge (alpha=500.0)` | **`0.8700`** | `0.2400` | `0.4600` | `0.0200` | `0.2500` | `0.3300` | `0.3617` | `0.0200 / 0.8700` | `0.2874` |
| `xs_momentum_rule` (`xs_mom_60d`) | `0.5700` | `0.5700` | `0.4000` | `0.0300` | `0.3700` | `0.5600` | `0.4167` | `0.0300 / 0.5700` | `0.2095` |
| **`EnsembleAlphaModel` (`50/50`)** | **`0.7500`** | **`0.5900`** | **`0.5700`** | **`0.2200`** | `0.3300` | **`0.6600`** | **`0.5200`** | **`0.2200 / 0.7500`** | **`0.2030`** |

**Key takeaway:** Standalone `Ridge` at `warmup=252` (`SR = 0.8700`) is the extreme upper tail of a `0.02–0.87` phase distribution whose 6-phase mean (`0.3617`) aligns directly with pooled CPCV (`0.3700`). By contrast, the 50/50 `EnsembleAlphaModel` boosts the 6-phase mean WF Sharpe to **`0.5200`** (aligned closely with its CPCV Mean OOS Sharpe of **`+0.5778`**) and cuts downside phase collapse (`min = 0.22` vs `0.02`).

### 2.2 Training-Window Size & Macro Regime Non-Stationarity (`~1,474d` CPCV vs `252..1,831d` Expanding WF)

CPCV training folds contain `1,426` to `1,607` usable dates (mean `1,474.4` days) sampled from *both* before and after each test block. Expanding WF trains strictly causally on `193` to `2,023` usable dates (`pos - 60`). Because the `2022–2024` rate-hike and yield-curve-inversion shock altered cross-asset macro relationships, `Ridge (alpha=500.0)` standardized coefficients drift materially over time:

| Causal Train End | Usable Train Dates | `xs_mom_20d` | `xs_mom_60d` | `xs_mom_120d` | `vol_adj_ret_20d` | `rvol_20d` | `dist_50dma` | `macro_vix_term_regime` |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `2017-03-31` (`pos=252`) | `193` | `+0.00538` | `+0.00406` | `+0.00207` | `+0.00870` | `-0.00011` | `-0.02043` | **`+0.00220`** |
| `2018-03-27` (`pos=500`) | `441` | `+0.00405` | `+0.00855` | `+0.00754` | `+0.00291` | `-0.00010` | `-0.02079` | **`+0.00949`** |
| `2020-03-23` (`pos=1000`) | `941` | `+0.01222` | `+0.00360` | `+0.00484` | `+0.00185` | `-0.00429` | `-0.03260` | **`+0.00467`** |
| `2022-03-16` (`pos=1500`) | `1,441` | `+0.00337` | `+0.00145` | `+0.00716` | `+0.00166` | `-0.00505` | `-0.01289` | **`-0.01671`** |
| `2024-07-11` (`pos=2082`) | `2,023` | `+0.00365` | `-0.00042` | `+0.00837` | `+0.00085` | `-0.00184` | `-0.01581` | **`-0.00475`** |

Group-by-group comparison (`G0..G9`, `~208` days each) confirms how causal pre-2022 training in Expanding WF (`2017–2021` subperiod Sharpe **`+1.0087`**) outperforms post-2022-contaminated CPCV folds (`G5` `+3.0309` WF vs `+0.9770` CPCV; `G3` `+1.5624` WF vs `+0.7753` CPCV; `G4` `+0.8426` WF vs `+0.2090` CPCV), while CPCV achieves higher scores in `G7` (`-0.2066` vs `-0.6056` WF) and `G8` (`+0.2588` vs `-0.2703` WF):

| CPCV Group | Date Range | CPCV Mean OOS Sharpe (`Ridge 500`) | Expanding WF Slice Sharpe (`Ridge 500`) | Expanding WF Slice Return |
| :--- | :--- | ---: | ---: | ---: |
| `G0` | `2016-06-27` .. `2017-04-25` | `+0.8904` | — (Warmup) | — |
| `G1` | `2017-04-26` .. `2018-02-22` | `+0.9533` | `+1.4685` (`165d`) | `+10.61%` |
| `G2` | `2018-02-23` .. `2018-12-20` | `-0.0357` | `-0.8281` (`209d`) | `-7.49%` |
| `G3` | `2018-12-21` .. `2019-10-18` | `+0.7753` | `+1.5624` (`208d`) | `+6.75%` |
| `G4` | `2019-10-21` .. `2020-08-17` | `+0.2090` | `+0.8426` (`208d`) | `+6.34%` |
| `G5` | `2020-08-18` .. `2021-06-15` | `+0.9770` | `+3.0309` (`208d`) | `+39.71%` |
| `G6` | `2021-06-16` .. `2022-04-11` | `+0.6050` | `+0.5473` (`208d`) | `+6.90%` |
| `G7` | `2022-04-12` .. `2023-02-08` | `-0.2066` | `-0.6056` (`208d`) | `-4.32%` |
| `G8` | `2023-02-09` .. `2023-12-06` | `+0.2588` | `-0.2703` (`208d`) | `+2.64%` |
| `G9` | `2023-12-07` .. `2024-10-04` | `+0.8343` | `+2.4382` (`208d`) | `+35.84%` |

### 2.3 `2022–2024` `DGS3MO` T-Bill Regime Weighting vs. `0%` Cash Yield

Because `dist_50dma > 0` pushes target cash allocations higher during `2022–2024` (`13.3%` avg target cash for `Ridge`, `18.3%` for `xs_mom_60d`, `20.0%` for `Ensemble`, vs `5.3%` / `0.0%` / `0.0%` in `2017–2021`), crediting strictly `t-1` `DGS3MO / 100 / 252` on idle cash removes uncompensated `RF` drag (`avg_RF_ann = 3.68%` in `2022–2024` vs `1.25%` in `2017–2021`):

| Strategy (`1.5×` TCA) | Cash Convention | CPCV Mean OOS Sharpe | CPCV `G7` (`2022–23`) | WF Sharpe (`2017–24`) | WF `2022–24` Subperiod Sharpe | WF Total Return | WF Carhart Alpha |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Ridge (alpha=500.0)` | `0%` Cash | `+0.5037` | `-0.2792` | `0.8441` | `+0.6215` | `+126.33%` | `+5.03%` (`t=+1.48`) |
| `Ridge (alpha=500.0)` | `t-1` `DGS3MO` | `+0.5261` | `-0.2066` | `0.8700` | `+0.6582` | `+130.50%` | `+5.28%` (`t=+1.56`) |
| `EnsembleAlphaModel` (`50/50`) | `0%` Cash | — | — | `0.7300` | — | `+134.10%` | `+3.17%` (`t=+0.88`) |
| `EnsembleAlphaModel` (`50/50`) | `t-1` `DGS3MO` | **`+0.5778`** | — | **`0.7500`** | — | **`+139.40%`** | **`+3.48%` (`t=+0.96`)** |

---

## 3. Phase 9B 50/50 Fixed-Weight `EnsembleAlphaModel` Results (`2016–2024`)

### 3.1 Aligned 45-Split CPCV (`1.5×` TCA, `dist_50dma > 0`, `1 / atr_pct_14d`, `t-1` `DGS3MO` Cash)

| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | Std OOS Sharpe | OOS > 0% |
| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| 0 | `xs_momentum_rule` | `{"feature_name": "xs_mom_60d"}` | `+0.5771` | `+0.4807` | **`+0.4982`** | **`0.5457`** | `77.78%` |
| 1 | `ridge` | `{"alpha": 500.0}` | `+0.7133` | `+0.5261` | `+0.4079` | `0.7171` | `73.33%` |
| 2 | **`ensemble` (`50/50`)** | `{"momentum_weight": 0.5, "ridge_weight": 0.5, "ridge_alpha": 500.0}` | `+0.6171` | **`+0.5778`** | `+0.4930` | `0.5948` | **`82.22%`** |

- **CPCV PBO (`3` candidates):** `0.7333` (`FAIL < 0.20`). Because `Ridge(500)` wins in-sample (`+0.7133` vs `+0.6171`) on most splits while `Ensemble` wins out-of-sample (`+0.5778` vs `+0.5261`), the IS-optimal selection underperforms OOS median across splits.

### 3.2 Expanding-Window OOS Performance (`2017-06-27` to `2024-10-04`, `1,831` Days)

| Metric | `Ensemble (50/50)` `1.0×` TCA (`DGS3MO`) | `Ensemble (50/50)` `1.5×` TCA (`DGS3MO`) | `Ensemble (50/50)` `1.5×` TCA (`0%` Cash) | `Ridge (500)` `1.5×` TCA (`DGS3MO`) | `xs_mom_60d` `1.5×` TCA (`DGS3MO`) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | `$489,428.03` | **`$478,797.78`** | `$468,191.48` | `$460,998.78` | `$430,560.11` |
| Total Return | `+144.71%` | **`+139.40%`** | `+134.10%` | `+130.50%` | `+115.28%` |
| CAGR | `+13.12%` | **`+12.77%`** | `+12.43%` | `+12.19%` | `+11.14%` |
| Annualized Volatility | `14.55%` | `14.56%` | `14.56%` | `11.62%` | `17.69%` |
| Net Sharpe (vs. FF `RF`) | `0.77` | `0.75` | `0.73` | `0.87` (`0.36` 6-ph mean) | `0.57` (`0.42` 6-ph mean) |
| Sharpe 95% Bootstrap CI | `[0.12, 1.46]` | `[0.11, 1.44]` | `[0.08, 1.41]` | `[0.19, 1.56]` | `[-0.06, 1.25]` |
| Sortino / Calmar | `1.09` / `0.58` | `1.06` / `0.56` | `1.03` / `0.55` | `1.24` / `0.93` | `0.80` / `0.36` |
| Max Drawdown | `-22.87%` | `-22.88%` | `-22.88%` | `-13.22%` | `-31.15%` |
| Trades / Win Rate / Profit Factor | `239` / `72.65%` / `3.01` | `239` / `70.94%` / `2.91` | `239` / `70.94%` / `2.90` | `245` / `73.0%` / `3.39` | `245` / `71.8%` / `2.56` |
| Total TCA Friction Paid | `$13,695.95` | `$20,050.32` | `$19,846.99` | `$16,643.52` | `$25,237.68` |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | `+3.78%` (`+1.05`, `0.2948`) | **`+3.48%`** (`+0.96`, `0.3352`) | `+3.17%` (`+0.88`, `0.3800`) | `+5.28%` (`+1.56`, `0.1200`) | `-0.18%` (`-0.05`, `0.9610`) |
| Alpha HAC `t-stat` (`p-value`) | `+1.11` (`0.2668`) | `+1.02` (`0.3071`) | `+0.93` (`0.3526`) | `+1.63` (`0.1027`) | `-0.05` (`0.9573`) |
| Mkt-RF Beta / `R²` | `0.557` / `0.557` | `0.558` / `0.557` | `0.558` / `0.557` | `0.361` / `0.382` | `0.748` / `0.673` |
| DSR (`N_trials = 48`) | `0.4274` (`SR*=0.84`) | `0.4067` (`SR*=0.84`) | — | `0.5360` (`N=47`) | — |

---

## 4. Pre-Registered Holdout Gate Enforcement

| Gate Criterion | Threshold | Observed (`Ensemble 50/50`, `1.5×` TCA) | Status |
| :--- | :--- | ---: | :--- |
| `CPCV PBO` | `< 0.20` | `0.7333` | **`FAIL`** |
| `Net Total Return (1.5× TCA)` | `> 0.00%` | `+139.40%` (Sharpe `0.75`) | **`PASS`** |
| `Carhart 4-Factor Alpha (1.5× TCA)` | `> 0.00%` | `+3.48%` (`t = +0.96`) | **`PASS`** |
| **Overall Holdout Unlock Gate** | **All 3 Pass** | **`KEEP LOCKED`** | **`LOCKED`** |

**Conclusion:** Because `CPCV PBO < 0.20` failed (`0.7333`), `holdout_locked` remains **`true`**. `2025–2026` data (`date > 2024-12-31`) was **never loaded or inspected**, and `config/local_alpha_weights.json` & `reports/holdout_scorecard_2025_2026.md` remain untouched.
