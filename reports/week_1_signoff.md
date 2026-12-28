# Week 1 (Stage 1) Sign-Off Report — Meridian V2 Hardening

- **Date (UTC):** 2026-12-18T00:02:00Z
- **Branch:** `feat/meridian-v2-hardening` (branched from `main` at `38c6f51`)
- **Stage Gate Status:** `VERIFIED_PASSED`

## Files Added / Modified
- `docs/meridian_v2_antigravity_execution_playbook.md` — Saved 6-week Meridian V2 execution playbook.
- `supabase/schema.sql` — Added `UNIQUE` constraints on `portfolio_snapshots` (`tenant_id, mode, snapshot_at`), `chart_analyses` (`tenant_id, ticker, timeframe, created_at`), and `pending_trade_setups` (`tenant_id, symbol, timeframe, strategy_id, created_at`).
- `data/storage.py` — Updated `SupabaseStorage.record_portfolio_snapshot` and `fetch_portfolio_snapshots` to read/write `"positions"` instead of `"positions_json"`; switched `record_chart_analysis` and `record_pending_setup` from `.insert(...)` to `.upsert(..., on_conflict=...)`.
- `requirements.txt` — Aligned pins with `pyproject.toml`: `pandas>=2.0.0,<3.0` and `statsmodels>=0.14.0,<1.0`.
- `.gitattributes` — Added repository LF/CRLF and binary file attributes (`*.png`, `*.db`, `*.xlsx`, `*.sec`).
- `tools/ledger.py` — Enforced fail-closed `ValueError` in `get_hmac_key()` when `ENV=production` and `LEDGER_HMAC_KEY` is unset.
- `tools/auto_portfolio_manager.py` — Replaced hardcoded `SIDECAR_LOG_PATH` with `os.getenv("MERIDIAN_SIDECAR_LOG_PATH", "")` and skipped sidecar logging/reading when empty while keeping `SIDECAR_LOG_PATH` exported.
- `tests/test_storage_supabase.py` — Added `test_supabase_storage_positions_and_upsert_conflicts`.
- `tests/test_storage_and_locking.py` — Added `test_ledger_production_env_requires_hmac_key`.

## Verification Outputs
### Primary Stage 1 Verification
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" tests/test_storage_supabase.py tests/test_storage_and_locking.py tests/test_no_hardcoded_financials.py -q
```
Output:
```text
................                                                         [100%]
16 passed in 12.20s
```

### Regression & Lint Checks
Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\pytest.exe" tests/test_auto_portfolio_manager.py tests/test_chart_strategy_and_guards.py -q
```
Output:
```text
.................................                                        [100%]
33 passed, 2 warnings in 12.41s
```

Command:
```powershell
& "D:\AI-Workspace\finance agents for research\.venv\Scripts\ruff.exe" check data/storage.py tools/ledger.py tools/auto_portfolio_manager.py tests/test_storage_supabase.py tests/test_storage_and_locking.py
```
Output:
```text
All checks passed!
```
