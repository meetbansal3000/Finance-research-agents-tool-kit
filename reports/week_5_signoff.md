# Week 5 (Stage 5) Sign-Off Report — Meridian V2 Hardening

- **Date (UTC):** 2026-12-28T13:28:00Z
- **Branch:** `feat/meridian-v2-hardening`
- **Stage Gate Status:** `VERIFIED_PASSED`

## Pre-Flight Gate Check
Confirmed `reports/stage_gates.json` contained `"week_4": "VERIFIED_PASSED"` (`2026-12-28T12:51:00Z`) prior to editing any file.

## Files Added / Modified
- `tools/calc/cpcv.py` — Implemented Stage 5 Hybrid Validation Engine:
  - `generate_cpcv_splits(n_obs=..., n_groups=10, k_test_groups=2, purge_bars=5, embargo_bars=5)`: Purged & embargoed boolean `(train_mask, test_mask)` splits across all `C(n_groups, k_test_groups)` combinations with contiguous test-block merging and strict input validation.
  - `compute_deflated_sharpe_ratio(observed_sharpe, n_trials, n_obs, skewness, excess_kurtosis, *, periods_per_year=252, trial_sharpe_std=None)`: Bailey & López de Prado (2014) DSR converting annualized Sharpe to per-observation units before applying Mertens/Lo skewness & excess kurtosis adjustment and Euler-Mascheroni expected maximum Sharpe hurdle.
  - `compute_pbo(is_scores, oos_scores)`: CSCV/CPCV Probability of Backtest Overfitting via relative OOS rank `omega = rank / (M + 1)` and `logit(omega) <= 0` fraction (supports 2D `(n_splits, n_configs)` and 1D `(n_configs,)`).
  - `compute_factor_alpha(strategy_daily_returns, ff_factors_df, *, periods_per_year=252, hac_maxlags=5)`: Carhart 4-factor OLS regression (`r_strat - RF` on `Mkt-RF, SMB, HML, Mom`) returning annualized `alpha_pct`, OLS `alpha_tstat` / `alpha_pvalue`, Newey-West HAC `alpha_tstat_hac` / `alpha_pvalue_hac`, factor betas, `r_squared`, `adj_r_squared`, and `n_obs`.
  - `stationary_block_bootstrap(daily_returns, block_size=15, n_boot=2000, seed=42, *, risk_free_rate_annual=0.0, periods_per_year=252)`: Chunk-vectorized Politis & Romano (1994) stationary block bootstrap returning deterministic 95% CIs on Max Drawdown (%) and annualized Sharpe ratio.
- `tools/calc/__init__.py` — Re-exported all 5 Stage 5 validation functions in `__all__`.
- `scripts/run_baseline_scorecard.py` — Honest 2016–2024 pre-holdout baseline benchmark runner (strictly locking out 2025–2026) executing existing `AutoPortfolioManager` rules on `data/lake/etf_daily.parquet` + `data/lake/ff_factors_daily.parquet` at `1.0x` and `1.5x` `TCAModelV2` friction in parallel workers (`ProcessPoolExecutor`), with regime breakdown, bootstrap CIs, Carhart 4-factor OLS attribution, and DSR baseline.
- `reports/baseline_scorecard_2016_2024.md` — Generated Stage 5 baseline scorecard report.
- `tests/test_cpcv.py` — Added 7 unit tests verifying CPCV purge/embargo zero-overlap and validation errors, DSR deflation with `n_trials` and non-normal tails, PBO detecting synthetic overfit (`> 0.50`) vs persistent edge (`< 0.10`), Carhart 4-factor alpha/beta recovery, and deterministic stationary block bootstrap CIs.
- `README.md` — Documented Stage 5 hybrid validation engine and baseline scorecard.

## Baseline Scorecard Summary (`2016-03-31` to `2024-12-31`, 2,204 Trading Days, 2025–2026 Locked Out)
Full report: `reports/baseline_scorecard_2016_2024.md`

| Metric | AutoPilot (1.0x TCA) | AutoPilot (1.5x TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | `$216,798.47` | `$211,169.74` | `$658,760.00` |
| Total Return | `+8.35%` | `+5.52%` | `+229.38%` |
| Annualized Return (CAGR) | `+0.92%` | `+0.62%` | `+14.61%` |
| Net Sharpe (vs. FF RF) | `-0.25` | `-0.34` | `0.76` |
| Sharpe 95% Bootstrap CI | `[-0.91, 0.42]` | `[-0.99, 0.34]` | — |
| Max Drawdown | `-9.14%` | `-11.78%` | `-33.80%` |
| Max DD 95% Bootstrap CI | `[-20.43%, -5.06%]` | `[-21.49%, -5.20%]` | — |
| Closed Trades (Open at End) | `78 (7)` | `79 (7)` | — |
| Win Rate / Profit Factor | `44.87% / 1.27` | `45.57% / 1.22` | — |
| Total TCA Friction Paid | `$1,561.63` | `$2,309.09` | `$0.00` |
| Carhart 4-Factor Alpha (OLS `t-stat`) | `-1.85% (-1.56)` | `-2.10% (-1.77)` | `+0.25% (+0.36)` |
| Alpha HAC `t-stat` (`p-value`) | `-1.50 (0.1349)` | `-1.69 (0.0914)` | `+0.53 (0.5992)` |
| Mkt-RF Beta / `R²` | `0.061 / 0.130` | `0.056 / 0.113` | `0.949 / 0.986` |
| DSR (`N_trials=1` baseline) | `0.2288` | `0.1553` | — |

### Key Regime Breakdown
- **2020 Crash (`2020-02-19`–`2020-03-23`):** `1.0x`: `-4.29%` (Sharpe `-5.49`, Max DD `-6.09%`) | `1.5x`: `-4.78%` (Sharpe `-5.34`, Max DD `-6.89%`) | SPY: `-33.80%`.
- **2022 Bear (`2022-01-03`–`2022-10-12`):** `1.0x`: `-5.18%` (Sharpe `-1.27`, Max DD `-6.56%`) | `1.5x`: `-4.69%` (Sharpe `-1.20`, Max DD `-6.15%`) | SPY: `-24.50%`.
- **2023–2024 Bull (`2023-01-03`–`2024-12-31`):** `1.0x`: `+2.75%` (Sharpe `-1.05`, Alpha `-6.61%`, `t=-3.66`) | `1.5x`: `-0.18%` (Sharpe `-1.69`, Alpha `-7.22%`, `t=-3.97`) | SPY: `+58.24%`.

### Latent Harness Finding Logged (No Production Files Modified)
`AutoPortfolioManager` enforces `enforce_journal_gate=True` on orders with `review_date = eff_now_et + offset`, while `tools/journal_gate.py` validates `review_date` against live UTC `datetime.now()`. Without advancing `JournalGate`'s clock to the simulated bar date, all historical backtest orders are refused as `PAST_REVIEW_DATE`. `scripts/run_baseline_scorecard.py` patches `JournalGate`'s clock strictly within a temporary context manager so all 4 fiduciary rules run truthfully against the simulated bar date. `tools/journal_gate.py` and `tools/auto_portfolio_manager.py` were intentionally left untouched in Stage 5.

## Verification Outputs
### Targeted Stage 5 Suite & AST Guardrail
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" tests/test_cpcv.py tests/test_no_hardcoded_financials.py -q
```
Output:
```text
.........                                                                [100%]
9 passed in 9.34s
```

### Full Offline Suite
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" -m "not live" -q
```
Output:
```text
496 passed, 2 skipped, 5 deselected, 3 warnings in 379.07s (0:06:19)
```
Note: The 2 skipped tests are pre-existing offline fixture skips unrelated to Stage 5 (`tests/test_pipeline.py:55` and `tests/test_tcs_extractor.py:13`: TCS filing document unavailable offline).

### Baseline Scorecard Generation
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\python.exe" scripts/run_baseline_scorecard.py
```
Output:
```text
Wrote C:\Users\HP\.gemini\antigravity\worktrees\finance agents for research\lunar_beacon_turns_23h56\reports\baseline_scorecard_2016_2024.md in 1187.0s
TCA 1.0x | End=$216,798.47 | Ret=+8.35% | Sharpe=-0.25 | MaxDD=-9.14% | Alpha=-1.85% (t=-1.56) | Trades=78 | TCA=$1,561.63
TCA 1.5x | End=$211,169.74 | Ret=+5.52% | Sharpe=-0.34 | MaxDD=-11.78% | Alpha=-2.10% (t=-1.77) | Trades=79 | TCA=$2,309.09
```

### Lint Check
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\ruff.exe" check .
```
Output:
```text
All checks passed!
```

### Production File Safety
- `D:\AI-Workspace\finance agents for research\journal\paper_portfolio.json` and live production alerts were never accessed or modified.
- `2025–2026` holdout rows in `data/lake/etf_daily.parquet` and `data/lake/ff_factors_daily.parquet` were strictly excluded.
