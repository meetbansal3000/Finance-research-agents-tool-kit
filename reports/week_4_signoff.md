# Week 4 (Stage 4) Sign-Off Report — Meridian V2 Hardening

- **Date (UTC):** 2026-12-28T12:51:00Z
- **Branch:** `feat/meridian-v2-hardening`
- **Stage Gate Status:** `VERIFIED_PASSED`

## Files Added / Modified
- `tools/calc/walk_forward_backtest.py` — Added `MIN_VALID_IS_SHARPE_FOR_WFE = 0.25` and shared `_compute_walk_forward_efficiency()` across all 4 walk-forward methods (`run_equity_momentum_cf_filter`, `run_options_credit_spread_carry`, `run_walk_forward_qp_portfolio`, `run_autopilot_walk_forward`) enforcing `wfe_ratio = round(max(-2.0, min(2.0, avg_oos / avg_is)), 4)` / `wfe_status = "VALID"` when `avg_is >= 0.25` and `None` / `"INSUFFICIENT_IS_EDGE"` otherwise, plus `sharpe_decay` and `oos_positive_folds_pct`. Added optional `rf_series: Optional[pd.Series] = None` in `calculate_institutional_metrics()` (fallback `0.0425` only when omitted) and `run_autopilot_walk_forward()`. Fixed `run_autopilot_walk_forward()` to eliminate same-bar lookahead (slicing `frames[t].iloc[:d_idx]` for signals, executing entries/exits at bar `d_idx` `Open` at `09:35 ET`, marking to market at bar `d_idx` `Close` at `16:00 ET`), pass `long_candidates=valid_tickers, short_candidates=[]` into `mgr.run_cycle(...)` / `scan_opportunities(...)`, and explicitly label `benchmark_is_sharpe` (`is_sharpe_basis = "benchmark_equal_weight_universe"`) vs `is_sharpe = None`.
- `tools/auto_portfolio_manager.py` — Fixed falsy `[]` fallback in `scan_opportunities()` using explicit `is None` checks for `long_candidates` / `short_candidates`; added optional `long_candidates` / `short_candidates` pass-through parameters to `run_cycle()`; synced `op["spot_price"]` from `quotes_override` during `allow_exec` cycles so executions occur at the caller-supplied execution bar price (`d_idx` `Open`).
- `tools/backtest.py`, `tools/meridian_desk_ui.py`, `tools/promotion_scorecard.py` — Handled `wfe_ratio = None` cleanly (no `TypeError` on `:.2f` formatting; preserved `None` and added `wfe_status` in `promotion_scorecard.py`; displayed `sharpe_decay` and `oos_positive_folds_pct` in backtest markdown report).
- `scripts/build_research_lake.py` — Added single-source $0 Parquet research lake builder and `--verify` integrity checker pulling Alpaca Basic Free REST historical SIP daily bars (`adjustment=all`, `feed=sip`) for 25 ETFs into `data/lake/etf_daily.parquet`, FRED daily `DGS3MO` and `VIXCLS` into `data/lake/macro_daily.parquet`, and Kenneth French daily 4-factor CSVs (`Mkt-RF`, `SMB`, `HML`, `RF`, `Mom`, decimals) into `data/lake/ff_factors_daily.parquet`.
- `data/lake/etf_daily.parquet`, `data/lake/macro_daily.parquet`, `data/lake/ff_factors_daily.parquet` — Built and verified single-source research lake datasets.
- `tests/test_walk_forward_backtest.py` — Added 5 unit tests covering `avg_is=0.01, avg_oos=-4.73 -> wfe_ratio=None`, WFE bounds/threshold across all 3 classic strategies, `rf_series` support in `calculate_institutional_metrics`, custom tickers + zero same-bar lookahead (`[:d_idx]`) + `benchmark_is_sharpe` vs `is_sharpe` labeling in `run_autopilot_walk_forward`, and `verify_research_lake()` invariants.
- `README.md` — Documented Stage 4 walk-forward hardening and single-source Parquet research lake.

## Research Lake Verification (`scripts/build_research_lake.py --verify`)
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\python.exe" scripts/build_research_lake.py --verify
```
Output:
```json
{
  "lake_dir": "C:\\Users\\HP\\.gemini\\antigravity\\worktrees\\finance agents for research\\lunar_beacon_turns_23h56\\data\\lake",
  "ok": true,
  "etf_daily": {
    "rows": 68406,
    "symbols": 25,
    "date_min": "2016-01-04",
    "date_max": "2026-12-24",
    "duplicate_keys": 0,
    "non_positive_prices": 0,
    "sources": [
      "alpaca_sip"
    ],
    "file_bytes": 2221675
  },
  "macro_daily": {
    "rows": 2797,
    "date_min": "2016-01-04",
    "date_max": "2026-12-23",
    "duplicate_dates": 0,
    "dgs3mo_non_null": 2743,
    "vixcls_non_null": 2794,
    "vixcls_non_positive": 0,
    "file_bytes": 42103
  },
  "ff_factors_daily": {
    "rows": 2723,
    "date_min": "2016-01-04",
    "date_max": "2026-10-30",
    "duplicate_dates": 0,
    "mom_non_null": 2723,
    "rf_median_daily": 0.0001,
    "file_bytes": 50106
  },
  "errors": []
}
```
Coverage note: 24 of 25 ETFs contain `2,761` trading days (`2016-01-04` to `2026-12-24`); `XLC` contains `2,142` trading days starting at inception (`2018-06-19` to `2026-12-24`). `macro_daily.parquet` has expected holiday nulls (`DGS3MO`: 54, `VIXCLS`: 3). `ff_factors_daily.parquet` has 0 nulls across all 5 factor columns (decimal daily units, `rf_median_daily: 0.0001`).

## Verification Outputs
### Targeted Stage 4 Suite
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" tests/test_walk_forward_backtest.py tests/test_walk_forward_strategy_validation.py tests/test_no_hardcoded_financials.py -q
```
Output:
```text
................                                                         [100%]
16 passed in 55.41s
```

### Targeted Auto-Pilot Regression Check
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" tests/test_walk_forward_backtest.py tests/test_walk_forward_strategy_validation.py tests/test_no_hardcoded_financials.py tests/test_auto_portfolio_manager.py -q
```
Output:
```text
.........................................                                [100%]
41 passed in 51.17s
```

### Full Offline Suite
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" -m "not live" -q
```
Output:
```text
489 passed, 2 skipped, 5 deselected, 5 warnings in 238.34s (0:03:58)
```
Note: The 2 skipped tests are pre-existing offline fixture skips unrelated to Stage 4 (`tests/test_pipeline.py:55` and `tests/test_tcs_extractor.py:13`: TCS filing document unavailable offline).

### Lint Check
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\ruff.exe" check .
```
Output:
```text
All checks passed!
```
