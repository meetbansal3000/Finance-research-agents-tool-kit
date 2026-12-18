# Meridian V2: Antigravity 6-Week Automated Loop Playbook

> **Purpose:** A 6-week, week-by-week automated execution playbook for Antigravity. Each week runs **one isolated Stage** in a self-healing loop: Antigravity implements, runs all verification commands, fixes any failures automatically, and repeats until **0 failures, 0 skipped tests, and all acceptance checks pass**. It then writes a weekly sign-off report, marks the stage gate `VERIFIED_PASSED`, and **halts**—preventing it from ever jumping ahead to the next week's stage prematurely.

---

## 0. Automated Loop & Stage-Gate Protocol (How the Weekly Automation Works)

To make weekly automation completely deterministic and safe, every weekly prompt enforces a **4-step state machine** tracked in `reports/stage_gates.json`:

1. **PRE-FLIGHT LOCK CHECK:** Before editing any file in Week $N$ ($N \ge 2$), Antigravity must read `reports/stage_gates.json` and confirm `"week_{N-1}": "VERIFIED_PASSED"`. If not, it must **abort immediately** and report why.
2. **IMPLEMENT:** Execute only the exact tasks listed for Week $N$ on branch `feat/meridian-v2-hardening` (never touch live `journal/paper_portfolio.json` or live production alerts).
3. **SELF-HEALING VERIFICATION LOOP:** Run the exact verification commands (`pytest`, `test_no_hardcoded_financials.py`, and stage-specific checks). If **any** test fails or errors:
   - Diagnose the failure, patch the code/test, and re-run the full verification command.
   - Repeat until **100% pass (0 failed, 0 skipped)** or 5 consecutive failed attempts (at which point halt and write `reports/week_N_blocked.md` with full tracebacks).
4. **SIGN-OFF & HARD STOP:** Once 100% green:
   - Write `reports/week_N_signoff.md` (files modified, exact `pytest` output, metrics/benchmarks).
   - Update `reports/stage_gates.json` with `"week_N": "VERIFIED_PASSED"` and timestamp.
   - Commit the week's work cleanly to `feat/meridian-v2-hardening`.
   - **HARD STOP.** Do not start Week $N+1$.

### Global Guardrails (Active Every Week)
- **AST Literal Guardrail:** Every modified file in `tools/`, `scripts/`, `agents/`, or `dashboard.py` must pass `pytest tests/test_no_hardcoded_financials.py` (never write raw integer literals $\ge 1,000,000$ unless allowlisted; use expressions like `10 * 1024 * 1024` or `100_000.0`).
- **Preserve Public & Test-Mocked Seams:** Do not break `tools.paper_trading.yf`, `tools.auto_portfolio_manager._mirror_open_to_alpaca` (2-tuple return), `run_daemon_iteration(..., force_slow=True)` sync mode, `os.replace`, or `time.sleep`.
- **No Unrequested Rewrites:** Do **not** introduce a binary WAL, `gc.disable()`, Rust/Cython, or an analytical Cornish-Fisher replacement for `autopilot_mc.py`.

---

## 6-Week Master Schedule

| Week | Stage | Focus | Exit Gate |
| :---: | :---: | :--- | :--- |
| **Week 1** | Stage 1 | Storage Schema, Dependency Hygiene & Repo Guardrails | `week_1 == VERIFIED_PASSED` |
| **Week 2** | Stage 2 | Execution Safety, Order Idempotency & Accounting Parity | `week_2 == VERIFIED_PASSED` |
| **Week 3** | Stage 3 | Low-Risk Hot-Path Speedups (Zero WAL / Zero `gc.disable()`) | `week_3 == VERIFIED_PASSED` |
| **Week 4** | Stage 4 | Fix Walk-Forward Backtester & Build Single-Source Parquet Lake | `week_4 == VERIFIED_PASSED` |
| **Week 5** | Stage 5 | Hybrid Validation Engine (CPCV + Factor Alpha) & Baseline Scorecard | `week_5 == VERIFIED_PASSED` |
| **Week 6** | Stage 6 | Local Regularized Model, Holdout Gate & Paper Soak Readiness | `week_6 == VERIFIED_PASSED` |

---

## Week 1 (Stage 1): Storage Schema, Dependency Hygiene & Repo Guardrails

### Automated Loop Prompt for Antigravity (Week 1)

> **MODE: AUTOMATED STAGE LOOP — WEEK 1 (STAGE 1) ONLY.**
> Work on branch `feat/meridian-v2-hardening` (create from `main` if it does not exist). Never touch live `journal/paper_portfolio.json`. Do NOT start Week 2.
>
> **Task 1.1 — Fix `supabase/schema.sql` & `data/storage.py`:**
> 1. In `supabase/schema.sql`, add the 3 missing `UNIQUE` constraints matching `SQLiteStorage`:
>    - `portfolio_snapshots`: `UNIQUE (tenant_id, mode, snapshot_at)`
>    - `chart_analyses`: `UNIQUE (tenant_id, ticker, timeframe, created_at)`
>    - `pending_trade_setups`: `UNIQUE (tenant_id, symbol, timeframe, strategy_id, created_at)`
> 2. In `data/storage.py` (`SupabaseStorage`):
>    - Fix the column mismatch in `record_portfolio_snapshot` and `fetch_portfolio_snapshots`: the Postgres column in `supabase/schema.sql` is `positions` (JSONB), NOT `positions_json`. Update both methods to read/write `"positions"`.
>    - Switch `record_chart_analysis` from `.insert(payload)` to `.upsert(payload, on_conflict="tenant_id,ticker,timeframe,created_at")`.
>    - Switch `record_pending_setup` from `.insert(payload)` to `.upsert(payload, on_conflict="tenant_id,symbol,timeframe,strategy_id,created_at")`.
>
> **Task 1.2 — Align Dependencies & Repo Hygiene:**
> 1. Reconcile `requirements.txt` with `pyproject.toml`: pin `pandas>=2.0.0,<3.0` and `statsmodels>=0.14.0,<1.0` in `requirements.txt`. Do not add `orjson` unless explicitly imported.
> 2. Create `.gitattributes` at repo root with `* text=auto eol=lf`, `*.ps1 text eol=crlf`, `*.bat text eol=crlf`, and binary rules for `*.png`, `*.db`, `*.xlsx`, `*.sec`.
> 3. In `tools/ledger.py`, if `os.getenv("ENV", "").strip().lower() == "production"` and `LEDGER_HMAC_KEY` is unset, raise `ValueError` immediately (fail closed) instead of generating `.provenance_key.sec` on disk.
> 4. In `tools/auto_portfolio_manager.py`, replace hardcoded `SIDECAR_LOG_PATH = r"C:\Users\HP\..."` with `os.getenv("MERIDIAN_SIDECAR_LOG_PATH", "")` and skip sidecar writing when empty (keep `SIDECAR_LOG_PATH` exported).
>
> **Task 1.3 — Required Unit Tests:**
> - Add tests in `tests/test_storage_supabase.py` verifying `record_portfolio_snapshot` writes `"positions"` (not `"positions_json"`) and `record_chart_analysis` / `record_pending_setup` call `.upsert(..., on_conflict=...)`.
> - Add a test verifying `ENV=production` without `LEDGER_HMAC_KEY` raises `ValueError`.
>
> **SELF-HEALING VERIFICATION LOOP:**
> Run: `pytest tests/test_storage_supabase.py tests/test_storage_and_locking.py tests/test_no_hardcoded_financials.py -q`
> If any test fails, diagnose, fix, and re-run until **0 failures and 0 skipped** (max 5 retries; if still failing, write `reports/week_1_blocked.md` and stop).
>
> **SIGN-OFF & HARD STOP:**
> When 100% green:
> 1. Write `reports/week_1_signoff.md` with changed files and exact `pytest` output.
> 2. Create/update `reports/stage_gates.json` setting `"week_1": "VERIFIED_PASSED"`.
> 3. Commit with message `feat(stage-1): fix supabase schema parity, ledger prod guard, and repo hygiene`.
> 4. **STOP.** Do not proceed to Week 2.

---

## Week 2 (Stage 2): Execution Safety, Order Idempotency & Accounting Parity

### Automated Loop Prompt for Antigravity (Week 2)

> **MODE: AUTOMATED STAGE LOOP — WEEK 2 (STAGE 2) ONLY.**
> **PRE-FLIGHT GATE CHECK:** Read `reports/stage_gates.json`. If `"week_1"` is NOT `"VERIFIED_PASSED"`, **ABORT IMMEDIATELY** and report that Week 1 is incomplete.
>
> **Task 2.1 — Exception-Safe Working Orders (`tools/paper_trading.py`):**
> 1. Add optional `exclude_order_id: Optional[str] = None` to `PaperTradingEngine.execute_trade(...)` and pass it into `_has_duplicate_active_symbol(...)` and `reserved_cash` calculation so a triggering working order never self-blocks.
> 2. In `_process_working_orders_and_brackets(...)`, wrap the `triggered_orders` loop in `try ... finally:` and each `self.execute_trade(...)` call in `try ... except Exception as exc:`.
>    - On exception: increment `fill_attempts`, record `last_error`, append to `deferred_orders` if `attempts < 3`, else emit `WORKING_ORDER_REJECTED`.
>    - In `finally:`: if any `deferred_orders` or unprocessed `triggered_orders` remain, re-acquire `self._portfolio_lock()`, reload portfolio, restore un-executed orders deduplicated by `order_id`, sync totals, and save.
>
> **Task 2.2 — Fix Unmirrored Bracket Closes (`tools/paper_trading.py` & `tools/auto_portfolio_manager.py`):**
> 1. Attach `"last_lifecycle_events": new_events` to the dict returned by `mark_to_market()`.
> 2. In `AutoPortfolioManager.run_fast_tick(...)` and `run_cycle(...)`, inspect `pf_state.get("last_lifecycle_events", [])` for `event == "BRACKET_EXIT"`. When `quotes_override is None and cfg.mirror_to_alpaca and self._is_live_portfolio_engine()`, call `self._mirror_close_to_alpaca(ev["symbol"])` and record it in `actions`.
>
> **Task 2.3 — Fix Short-Sale Cash vs. Realized PnL Conservation (`tools/paper_trading.py`):**
> 1. Audit `execute_trade` and `close_position` for `side == "SELL"` (Equities/Options) so that `initial_cash + total_realized_pnl == final_cash` holds within `<= $0.02` rounding tolerance for both LONG and SHORT round-trips with `apply_tca=True`.
>
> **Task 2.4 — Fix `client_order_id` Collisions & Capital Default (`tools/broker_client.py`, `scripts/fast_risk_daemon.py`):**
> 1. In `tools/broker_client.py::generate_client_order_id`: if `run_id` is `None` or empty, default to `f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"` so distinct orders on different days never collide.
> 2. In `scripts/fast_risk_daemon.py::main`: initialize `PaperTradingEngine` with `initial_capital=None` (inheriting `DEFAULT_STARTING_CAPITAL`) instead of hardcoding `1_000_000.0`.
> 3. In `scripts/fast_risk_daemon.py::_execute_slow_scan_and_chart`: set `strict_cloud = os.getenv("STRICT_CLOUD", "false").strip().lower() in ("1", "true", "yes")` instead of hardcoding `strict_cloud=True`.
>
> **Task 2.5 — Required Unit Tests:**
> - Test `execute_trade` raising `RuntimeError` inside `_process_working_orders_and_brackets` preserves the order and rejects after 3 attempts.
> - Test `BRACKET_EXIT` triggers `_mirror_close_to_alpaca`.
> - Test LONG and SHORT round-trip cash conservation (`abs((cash_after - cash_before) - net_realized_pnl) <= 0.02`).
> - Test two `submit_order` calls with `run_id=None` produce distinct `client_order_id`s.
>
> **SELF-HEALING VERIFICATION LOOP:**
> Run: `pytest tests/test_paper_trading.py tests/test_real_brokerage_engine.py tests/test_broker_client.py tests/test_broker_reconciliation.py tests/test_auto_portfolio_manager.py tests/test_no_hardcoded_financials.py -q`
> Loop until **0 failures and 0 skipped** (max 5 retries; else write `reports/week_2_blocked.md` and stop).
>
> **SIGN-OFF & HARD STOP:**
> Write `reports/week_2_signoff.md`, set `"week_2": "VERIFIED_PASSED"` in `reports/stage_gates.json`, commit `feat(stage-2): harden working orders, bracket mirroring, short accounting, and order idempotency`, and **STOP**.

---

## Week 3 (Stage 3): Low-Risk Hot-Path Speedups (Zero WAL / Zero `gc.disable()`)

### Automated Loop Prompt for Antigravity (Week 3)

> **MODE: AUTOMATED STAGE LOOP — WEEK 3 (STAGE 3) ONLY.**
> **PRE-FLIGHT GATE CHECK:** Read `reports/stage_gates.json`. If `"week_2"` is NOT `"VERIFIED_PASSED"`, **ABORT IMMEDIATELY**.
> **STRICT CONSTRAINT:** Do NOT implement a binary WAL, `gc.disable()`, or an analytical Cornish-Fisher kernel. Keep atomic JSON persistence and `FileLock` intact.
>
> **Task 3.1 — Eliminate Redundant Disk I/O:**
> 1. In `tools/paper_trading.py::mark_to_market`: inside `with self._portfolio_lock():`, pass the already-loaded `data` dict into `_process_working_orders_and_brackets` and `_reconcile_real_world_lifecycle` (optional `data: Optional[Dict[str, Any]] = None` parameter) so `mark_to_market()` reads from disk once instead of 5–6 times.
> 2. In `tools/auto_portfolio_manager.py::run_fast_tick`: remove the redundant second `self.engine.mark_to_market(quotes=fast_quotes, current_time=now_et)` call inside `with _DEPLOY_LOCK:` when no position was closed during the tick.
> 3. In `tools/desk_config.py::load_desk_v2_config`: add a lightweight `(path, mtime_ns)` in-memory cache so `TCAModelV2` and `PaperTradingEngine` do not re-parse JSON + Pydantic on every tick.
>
> **Task 3.2 — Persistent HTTP/2 Client (`tools/broker_client.py`):**
> 1. Replace `urllib.request.urlopen` in `AlpacaBrokerClient` with a persistent `httpx.Client(http2=True, timeout=12.0)` per client instance (with a clean `close()` method), preserving all existing return formats and error handling.
>
> **Task 3.3 — Benchmark Script (`scripts/bench_hot_path.py`):**
> 1. Create `scripts/bench_hot_path.py` measuring `run_fast_tick` (5 open positions, 15 cached candidates, `quotes_override`) over 50 iterations and printing p50, p95, p99 latency in ms.
>
> **SELF-HEALING VERIFICATION LOOP:**
> Run: `pytest -m "not live" -q` AND `python scripts/bench_hot_path.py`
> Loop until **0 failures** across the entire offline suite (max 5 retries; else write `reports/week_3_blocked.md` and stop).
>
> **SIGN-OFF & HARD STOP:**
> Write `reports/week_3_signoff.md` (include full pytest summary + p50/p95/p99 latency), set `"week_3": "VERIFIED_PASSED"` in `reports/stage_gates.json`, commit `perf(stage-3): eliminate redundant portfolio reloads, cache desk config, and pool Alpaca HTTP/2`, and **STOP**.

---

## Week 4 (Stage 4): Fix Walk-Forward Backtester & Build Single-Source Parquet Lake

### Automated Loop Prompt for Antigravity (Week 4)

> **MODE: AUTOMATED STAGE LOOP — WEEK 4 (STAGE 4) ONLY.**
> **PRE-FLIGHT GATE CHECK:** Read `reports/stage_gates.json`. If `"week_3"` is NOT `"VERIFIED_PASSED"`, **ABORT IMMEDIATELY**.
>
> **Task 4.1 — Fix `tools/calc/walk_forward_backtest.py`:**
> 1. Fix `wfe_ratio` across all 4 walk-forward methods (`run_equity_momentum_cf_filter`, `run_options_credit_spread_carry`, `run_walk_forward_qp_portfolio`, `run_autopilot_walk_forward`):
>    - Require `avg_is >= 0.25` to compute `wfe_ratio = round(max(-2.0, min(2.0, avg_oos / avg_is)), 4)` and `wfe_status = "VALID"`.
>    - Otherwise set `wfe_ratio = None` and `wfe_status = "INSUFFICIENT_IS_EDGE"`.
>    - Add `sharpe_decay = round(avg_oos - avg_is, 4)` and `oos_positive_folds_pct`.
> 2. Fix `run_autopilot_walk_forward`:
>    - Pass `valid_tickers` directly into `AutoPortfolioManager.scan_opportunities(long_candidates=valid_tickers, short_candidates=[])` so custom tickers are actually scanned.
>    - **Zero same-bar lookahead:** On day `d_idx`, slice history strictly up to `d_idx - 1` (`frames[t].iloc[:d_idx]`) for signal generation, execute entries/exits at bar `d_idx`'s `Open` price, and mark-to-market at bar `d_idx`'s `Close`.
>    - Support optional `rf_series: Optional[pd.Series] = None` in `calculate_institutional_metrics` (fallback `0.0425` only when `rf_series is None`).
>    - Clearly label `benchmark_is_sharpe` vs. strategy `is_sharpe`.
>
> **Task 4.2 — Build Single-Source $0 Parquet Research Lake (`scripts/build_research_lake.py`):**
> 1. Pull **Alpaca Basic Free REST historical SIP daily bars (2016-01-01 to present)** for 25 liquid US ETFs (`SPY, QQQ, IWM, DIA, XLK, XLF, XLE, XLV, XLI, XLY, XLP, XLU, XLB, XLRE, XLC, SMH, TLT, IEF, SHY, GLD, SLV, USO, HYG, LQD, EFA`) into `data/lake/etf_daily.parquet` (single source—do NOT mix `yfinance`).
> 2. Pull FRED daily `DGS3MO` and `VIXCLS` into `data/lake/macro_daily.parquet`, and Kenneth French daily 4-factor CSV (`Mkt-RF, SMB, HML, RF, Mom`) into `data/lake/ff_factors_daily.parquet`.
> 3. Add `--verify` flag checking monotonic dates, zero duplicate `(date, symbol)` keys, and zero `<= 0` prices.
>
> **Task 4.3 — Required Unit Tests:**
> - In `tests/test_walk_forward_backtest.py`: verify `avg_is=0.01, avg_oos=-4.73` yields `wfe_ratio is None`; verify `run_autopilot_walk_forward` scans custom tickers not in `DEFAULT_LONG_CANDIDATES`; verify signal slice on day `d_idx` never sees `d_idx` Close.
>
> **SELF-HEALING VERIFICATION LOOP:**
> Run: `pytest tests/test_walk_forward_backtest.py tests/test_walk_forward_strategy_validation.py tests/test_no_hardcoded_financials.py -q`
> Loop until **0 failures and 0 skipped** (max 5 retries; else write `reports/week_4_blocked.md` and stop).
>
> **SIGN-OFF & HARD STOP:**
> Write `reports/week_4_signoff.md`, set `"week_4": "VERIFIED_PASSED"` in `reports/stage_gates.json`, commit `feat(stage-4): fix walk-forward lookahead/wfe and build single-source parquet lake`, and **STOP**.

---

## Week 5 (Stage 5): Hybrid Validation Engine (CPCV + Factor Alpha) & Baseline Scorecard

### Automated Loop Prompt for Antigravity (Week 5)

> **MODE: AUTOMATED STAGE LOOP — WEEK 5 (STAGE 5) ONLY.**
> **PRE-FLIGHT GATE CHECK:** Read `reports/stage_gates.json`. If `"week_4"` is NOT `"VERIFIED_PASSED"`, **ABORT IMMEDIATELY**.
>
> **Task 5.1 — Implement `tools/calc/cpcv.py`:**
> 1. `generate_cpcv_splits(n_obs: int, n_groups: int = 10, k_test_groups: int = 2, purge_bars: int = 5, embargo_bars: int = 5)` returning purged & embargoed train/test index masks for stateless signal validation.
> 2. `compute_deflated_sharpe_ratio(observed_sharpe: float, n_trials: int, n_obs: int, skewness: float, excess_kurtosis: float) -> Dict[str, float]` (Bailey & López de Prado 2014).
> 3. `compute_pbo(is_scores: np.ndarray, oos_scores: np.ndarray) -> float`.
> 4. `compute_factor_alpha(strategy_daily_returns: pd.Series, ff_factors_df: pd.DataFrame) -> Dict[str, float]` running OLS of `r_strat - RF` on `Mkt-RF, SMB, HML, Mom` and returning annualized `alpha_pct`, `alpha_tstat`, `alpha_pvalue`, `mkt_beta`, `r_squared`.
> 5. `stationary_block_bootstrap(daily_returns: np.ndarray, block_size: int = 15, n_boot: int = 2000, seed: int = 42)` returning 95% CI on Max Drawdown and Sharpe.
>
> **Task 5.2 — Honest Baseline Benchmark (`scripts/run_baseline_scorecard.py`):**
> 1. Load `data/lake/etf_daily.parquet` + `ff_factors_daily.parquet` for **2016-01-01 to 2024-12-31** (strictly locking out 2025–2026!) and benchmark existing `AutoPortfolioManager` rules at `1.0x` and `1.5x` `TCAModelV2` friction.
> 2. Write `reports/baseline_scorecard_2016_2024.md` with net Sharpe, Max DD, Factor Alpha (`t-stat`), and regime breakdown (2020 crash, 2022 bear, 2023–2024 bull).
>
> **Task 5.3 — Required Unit Tests (`tests/test_cpcv.py`):**
> - Verify purge/embargo zero-overlap, DSR deflation as `n_trials` grows, PBO detecting synthetic overfit (`PBO > 0.50`), and factor alpha recovering known synthetic alpha + beta.
>
> **SELF-HEALING VERIFICATION LOOP:**
> Run: `pytest tests/test_cpcv.py tests/test_no_hardcoded_financials.py -q`
> Loop until **0 failures and 0 skipped** (max 5 retries; else write `reports/week_5_blocked.md` and stop).
>
> **SIGN-OFF & HARD STOP:**
> Write `reports/week_5_signoff.md`, set `"week_5": "VERIFIED_PASSED"` in `reports/stage_gates.json`, commit `feat(stage-5): add cpcv/dsr/pbo/factor-alpha engine and 2016-2024 baseline scorecard`, and **STOP**.

---

## Week 6 (Stage 6): Local Regularized Model, Holdout Gate & Paper Soak Readiness

### Automated Loop Prompt for Antigravity (Week 6)

> **MODE: AUTOMATED STAGE LOOP — WEEK 6 (STAGE 6) ONLY.**
> **PRE-FLIGHT GATE CHECK:** Read `reports/stage_gates.json`. If `"week_5"` is NOT `"VERIFIED_PASSED"`, **ABORT IMMEDIATELY**.
>
> **Task 6.1 — Strictly Lagged Feature Pipeline (`tools/calc/local_alpha_model.py`):**
> 1. Compute 8 economically grounded features strictly from `t-1` data (zero lookahead): cross-sectional 20d/60d/120d momentum, 20d vol-adjusted return, 14d ATR/Close realized vol, 20d RVOL, distance from 50-DMA, and FRED VIX + 10Y-2Y regime.
> 2. Train a regularized linear model (`Ridge` / `ElasticNet`) and/or shallow tree (`max_depth=3, min_child_samples=100`) inside `cpcv.py`, automatically logging every trial to `data/lake/experiment_trials.jsonl` so `N_trials` is never undercounted.
> 3. Export the winning frozen model artifact to `config/local_alpha_weights.json` (immutable Cold Path snapshot).
> 4. Unlock the 2025–2026 holdout **once** only if 2016–2024 gates pass (`PBO < 0.20`, net-positive at `1.5x` TCA, positive Kenneth French factor alpha). Write final results to `reports/holdout_scorecard_2025_2026.md`.
>
> **Task 6.2 — Required Unit Tests (`tests/test_local_alpha_model.py`):**
> - Strict zero-lookahead test: mutate bar `t` prices and assert feature vector for bar `t` is bit-for-bit identical.
> - Verify `experiment_trials.jsonl` increments `N_trials` on every run and `config/local_alpha_weights.json` loads deterministically.
>
> **SELF-HEALING VERIFICATION LOOP:**
> Run: `pytest -m "not live" -q`
> Loop until **0 failures** across the entire offline suite (max 5 retries; else write `reports/week_6_blocked.md` and stop).
>
> **SIGN-OFF & HARD STOP:**
> Write `reports/week_6_signoff.md`, set `"week_6": "VERIFIED_PASSED"` in `reports/stage_gates.json`, commit `feat(stage-6): add zero-lookahead local alpha model and holdout validation`, and **STOP**.
