# Week 6 (Stage 6) Sign-Off Report — Meridian V2 Hardening

- **Date (UTC):** 2026-12-28T13:39:30Z
- **Branch:** `feat/meridian-v2-hardening`
- **Stage Gate Status:** `VERIFIED_PASSED`
- **2025–2026 Holdout Status:** `LOCKED` (pre-registered 2016–2024 gates did not all pass; rows `> 2024-12-31` were never loaded or evaluated)

## Pre-Flight Gate Check
Confirmed `reports/stage_gates.json` contained `"week_5": "VERIFIED_PASSED"` (`2026-12-28T13:28:00Z`) prior to editing any file.

## Files Added / Modified
- `scripts/build_research_lake.py` — Added FRED `T10Y2Y` (10Y-2Y Treasury yield spread) fetch to `fetch_macro_daily` and optional `T10Y2Y` integrity check to `verify_research_lake` (backward-compatible with existing fixtures).
- `data/lake/macro_daily.parquet` — Atomically merged real FRED `T10Y2Y` (`2016-01-04` to `2026-12-24`, `2798` rows, `t10y2y_non_null=2745`, `duplicate_dates=0`, `verify_research_lake` `ok=True`).
- `tools/calc/local_alpha_model.py` — Implemented Stage 6 zero-lookahead alpha pipeline:
  - `compute_lagged_features`: Computes all **8** features (`xs_mom_20d`, `xs_mom_60d`, `xs_mom_120d`, `vol_adj_ret_20d`, `atr_pct_14d`, `rvol_20d`, `dist_50dma`, `macro_vix_term_regime`) after shifting OHLCV and FRED macro series strictly by `+1` bar prior to rolling windows and cross-sectional z-scoring (backward-only `ffill()`, zero `bfill()`, clean neutral `T10Y2Y=0.0` fallback when absent).
  - Pure-NumPy deterministic, JSON-serializable regularized models (zero pickle, zero extra ML deps): `RidgeAlphaModel`, `ElasticNetAlphaModel`, and `ShallowTreeAlphaModel` (`max_depth<=3, min_child_samples>=100`).
  - `evaluate_candidates_cpcv`: Date-level purged & embargoed CPCV (`generate_cpcv_splits` over unique trading dates to eliminate both temporal and cross-sectional leakage) with automatic append-only logging to `data/lake/experiment_trials.jsonl`.
  - `export_model_artifact` / `load_model_artifact`: Immutable Cold Path JSON artifact serialization with canonical SHA-256 verification.
- `tools/calc/__init__.py` — Re-exported Stage 6 symbols in `__all__`.
- `scripts/run_local_alpha_stage6.py` — Stage 6 end-to-end runner executing the locked `2016-01-01`–`2024-12-31` CPCV grid (`12` configs, `45` splits, `purge=20, embargo=20`), expanding-window OOS daily MTM evaluation at `1.0x` and `1.5x` `TCAModelV2` friction, DSR using cumulative `N_trials` from `experiment_trials.jsonl`, Carhart 4-factor OLS/HAC alpha, stationary block bootstrap 95% CIs, frozen JSON export, and strict one-shot holdout unlock gate.
- `data/lake/experiment_trials.jsonl` — Immutable append-only trial ledger (`24` rows across Run 1 metric-caller bug discovery and Run 2 identical re-execution; zero feature/hyperparameter/rule changes).
- `config/local_alpha_weights.json` — Frozen Cold Path snapshot (`shallow_tree`, `max_depth=2, min_child_samples=100`, `holdout_locked=true`, `sha256=d34fcd30aa84ce90d56d97fa90e462aaa47f5511520650123c571691a04967aa`).
- `reports/holdout_scorecard_2025_2026.md` — Honest Stage 6 scorecard documenting CPCV grid, OOS walk-forward metrics, gate evaluation, and locked 2025–2026 holdout status.
- `tests/test_local_alpha_model.py` — Added 7 unit tests (strict bit-for-bit zero-lookahead mutation check on bar `t` + `t+1`, missing `T10Y2Y` fallback, `end_date` lock, `experiment_trials.jsonl` increment across runs, and deterministic load + SHA-256 tamper rejection across Ridge/ElasticNet/ShallowTree).
- `README.md` — Documented Stage 6 additions and holdout lock status.

## CPCV / DSR / PBO / Holdout Summary (`2016-01-01` to `2024-12-31` Locked)
Full report: `reports/holdout_scorecard_2025_2026.md`

- **Winning Candidate:** `shallow_tree` (`max_depth=2, min_child_samples=100`, `horizon=20d`, `top_k=5`) — CPCV mean IS Sharpe `+0.822`, mean OOS Sharpe `+1.044`, median OOS Sharpe `+0.905`, `91.1%` positive OOS splits.
- **Note on Learned Structure:** The depth-2 tree split solely on `atr_pct_14d` (`feature_idx=4`, thresholds `0.0307`, `0.0163`, `0.0623`), effectively harvesting high-volatility / crash-rebound beta rather than true cross-factor alpha.
- **Trial Accounting:** `data/lake/experiment_trials.jsonl` holds `24` immutable rows (`N_trials=24` passed to `compute_deflated_sharpe_ratio`, hurdle `SR*=0.73`).

| Metric | Local Alpha (`1.0x` TCA) | Local Alpha (`1.5x` TCA) | SPY Buy & Hold (`2017-06-27`–`2024-12-02`) |
| :--- | ---: | ---: | ---: |
| Ending Equity (`$200,000` start) | `$314,464.54` | `$302,430.89` | `$561,376.55` |
| Total Return | `+57.23%` | `+51.22%` | `+180.69%` |
| CAGR | `+6.29%` | `+5.73%` | `+14.92%` |
| Annualized Volatility | `18.75%` | `18.77%` | — |
| Net Sharpe (vs. FF RF) | `0.30` | `0.27` | `0.72` |
| Sharpe 95% Bootstrap CI | `[-0.32, 0.97]` | `[-0.34, 0.94]` | — |
| Max Drawdown | `-34.65%` | `-34.77%` | `-33.80%` |
| Max DD 95% Bootstrap CI | `[-61.87%, -16.03%]` | `[-62.78%, -16.24%]` | — |
| Trades / Win Rate / Profit Factor | `628 / 62.9% / 1.43` | `626 / 62.0% / 1.38` | — |
| Total TCA Friction Paid | `$20,209.85` | `$29,052.28` | `$0.00` |
| Carhart 4-Factor Alpha (OLS `t`, `p`) | `-4.16% (-1.07, 0.2852)` | `-4.69% (-1.20, 0.2300)` | `+0.31% (+0.38, 0.7043)` |
| Mkt-RF Beta / `R²` | `0.763 / 0.681` | `0.763 / 0.681` | `0.949 / 0.986` |
| DSR (`N_trials=24`, `SR*=0.73`) | `0.1243` | `0.1083` | — |

### Holdout Unlock Gate Decision
| Gate | Threshold | Observed | Result |
| :--- | :--- | ---: | :--- |
| PBO | `< 0.20` | `0.3111` | `FAIL` |
| Net Total Return (`1.5x` TCA) | `> 0.00%` | `+51.22%` | `PASS` |
| Carhart 4-Factor Alpha (`1.5x` TCA) | `> 0.00%` | `-4.69%` (`t=-1.20`) | `FAIL` |
| **Overall 2025–2026 Holdout** | **All 3 Pass** | **Kept strictly LOCKED** | **`LOCKED`** |

## Verification Outputs
### Targeted Stage 6 Suite & AST Guardrail
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" tests/test_local_alpha_model.py tests/test_cpcv.py tests/test_no_hardcoded_financials.py -q
```
Output:
```text
................                                                         [100%]
16 passed in 6.81s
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

### Full Offline Suite
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" -m "not live" -q
```
Output:
```text
503 passed, 2 skipped, 5 deselected, 5 warnings in 227.08s (0:03:47)
```
Note: The 2 skipped tests are the same pre-existing offline fixture skips unrelated to Stage 6 (`tests/test_pipeline.py:55` and `tests/test_tcs_extractor.py:13`).

### Artifact & Trial Integrity Check
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\python.exe" -c "from tools.calc.local_alpha_model import load_model_artifact, count_experiment_trials; m, meta = load_model_artifact('config/local_alpha_weights.json', verify_hash=True); print('Loaded:', m.model_type, m.get_hyperparams(), 'sha256 ok:', meta['artifact_sha256'][:16], 'holdout_locked:', meta['holdout_locked'], 'n_trials_file:', count_experiment_trials('data/lake/experiment_trials.jsonl'))"
```
Output:
```text
Loaded: shallow_tree {'max_depth': 2, 'min_child_samples': 100, 'n_thresholds': 24} sha256 ok: d34fcd30aa84ce90 holdout_locked: True n_trials_file: 24
```

### Production File Safety
- `D:\AI-Workspace\finance agents for research\journal\paper_portfolio.json` and live production alerts were never accessed or modified.
- `2025–2026` holdout rows were never loaded, inspected, or tuned against.
