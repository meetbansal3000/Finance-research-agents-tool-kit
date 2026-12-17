# Meridian Architecture Hardening & Alpha Validation Plan (`v2` — Reviewed)

> **Target Branch / Isolated Worktree:** `feat/architecture-hardening-v2` at `C:\Users\HP\.gemini\antigravity\worktrees\finance agents for research\architecture-hardening-v2` (branched from verified baseline commit `ba9085d`; `D:\AI-Workspace\finance agents for research` on `main` and running live morning processes remain untouched).
> **Review Status:** Audited by independent `pro` EGM Goldfish reviewers (`egm-design` + `egm-implementation-readiness`); all blockers and test-compatibility hazards resolved below.

**Goal:** Resolve every architectural weakness identified in the post-hardening audit — decoupling `1s` risk exits from `5s+` slow scans, hardening `09:30 ET` open-market feeds and order execution, closing Alpaca paper-vs-local drift, unifying locking/rotation across state & SQLite storage, validating `AutoPortfolioManager` via multi-year TCA-adjusted walk-forward testing, and modularizing bloated files cleanly (YAGNI-scoped) without breaking any test or public facade.

**Tech Stack:** Python 3.12 (`.venv`), Pydantic, SQLite WAL / Supabase (`data/storage.py`), Alpaca Trading & Data APIs (`tools/broker_client.py`, `tools/alpaca_stream.py`), `yfinance`, Streamlit (`dashboard.py`, `views/*.py`), `pytest`, Windows Task Scheduler (`scripts/setup_scheduler.py`).

## Global Constraints & Safety Rules
- **Production Portfolio Protection:** NEVER modify, delete, or overwrite `D:\AI-Workspace\finance agents for research\journal\paper_portfolio.json` or live production alerts/logs.
- **Work exclusively inside isolated worktree:** `C:\Users\HP\.gemini\antigravity\worktrees\finance agents for research\architecture-hardening-v2`.
- **AST Literal Guardrail:** Any new/modified file under `agents/`, `tools/`, `scripts/`, or `dashboard.py` must pass `tests/test_no_hardcoded_financials.py` (`>= 1,000,000` `ast.Constant` scan against `tests/financial_literals_allowlist.json` — e.g. express 10 MB as `10 * 1024 * 1024`, never integer literal `10485760`).
- **Facade & Mock Compatibility:** Preserve exact public & test-patched interfaces: `dashboard.load_pipeline_ledger_dcf_metrics`, `dashboard.get_dcf_company_profile`, `tools.paper_trading.yf`, `tools.paper_trading._resolve_position_live_price(self, pos, provided_quotes=None)`, `tools.auto_portfolio_manager._mirror_open_to_alpaca` 2-tuple `(bool, str)`, `tools.auto_portfolio_manager._CACHE_LOCK`, `_LAST_SIGNAL_CACHE`, `evaluate_position_risk_and_chart`, `SIDECAR_LOG_PATH`, `os.replace`, `time.sleep`, `scripts/fast_risk_daemon.py::run_daemon_iteration(..., force_slow=True)` sync mode, and `views.desk_v2_tab.render_desk_v2_tab` dict return.
- **Zero Skipped Tests:** Full `.\.venv\Scripts\pytest.exe -q`, `AppTest.from_file("dashboard.py")`, and the external open-market harness (`C:\Users\HP\.gemini\antigravity\brain\4f51d022-24fe-4834-85f7-b37c25daff55\scratch\sandbox_open_market_audit.py` pointed at the worktree) must pass with zero regressions.

## Review Focus (Must-Have Tests)
1. Simulated `2.0s` `run_slow_scan` (including `_batch_fetch_live_quotes` delay) does NOT block concurrent `run_fast_tick` stop-loss / trailing-lock exits (`fast_tick < 250ms`), nor clobber `high_water_marks` / `symbol_exit_timestamps` / `daily_circuit_breakers` or re-enter a just-stopped symbol on stale slow-scan prices.
2. At `09:30:05 ET` (including Mondays and post-holiday opens), `check_bar_freshness` validates prior-session `15m`/`1h`/`1d` bars until the first session bar closes + grace while still failing true stale intraday data (`test_chart_engine.py:234-250`); stale Alpaca IEX triggers `yfinance` fallback; `>2.5%` gap snapshots preserve tight `latestQuote` bid/ask mid and absent `"t"` mocks still pass (`test_tca_v2_and_drift.py`).
3. Saving `AutoPilotConfig` via `save_auto_pilot_config()` preserves all 9 extra keys in `journal/auto_pilot_config.json` without creating silent unit mismatches against `DeskV2Config`.
4. Fast-tick auto-deploy entries with `mirror_to_alpaca=True` mirror exact risk-budget `qty` with unique per-leg `client_order_id`, persist `alpaca_order_id` atomically via `PaperTradingEngine.update_position_broker_meta`, and `tools/eod_report.py::generate_eod_report(..., persist=True)` reconciles Meridian vs. Alpaca positions cleanly.
5. `PENDING_OPEN` working orders that transiently fail execution are retained/restored cleanly without `_has_duplicate_active_symbol` or `reserved_cash` self-blocking, and are capped cleanly on permanent rejection.

---

## Phase 1: Live Runtime & `09:30 ET` Open-Market Reliability

### Task 1.1: Decouple Daemon Slow Scan from `1s` Fast Loop, Release Lock During Network I/O, & Atomic State Merging
**Files:**
- Modify: `tools/paper_trading.py:1960-2055` (`mark_to_market`)
- Modify: `tools/auto_portfolio_manager.py:90-96, 1981-2277, 2381-2788, 3266-3496, 3641-3868`
- Modify: `scripts/fast_risk_daemon.py:45-160, 217-370`
- Test: `tests/test_auto_portfolio_manager.py`, `tests/test_tca_v2_and_drift.py`

**Interfaces & Exact Contracts:**
- **`PaperTradingEngine.mark_to_market` (`tools/paper_trading.py`):** Snapshot open `positions` + `open_orders` under `_portfolio_lock()`, run `_batch_fetch_live_quotes` and read-only dividend/split network queries **outside** `_portfolio_lock()`, then re-acquire `_portfolio_lock()` strictly for sanity filtering, bracket/lifecycle reconciliation, P&L calculation, and atomic save. Keep `self._batch_fetch_live_quotes` name and `_resolve_position_live_price(self, pos, provided_quotes=None)` 2-arg signature intact.
- **Lock Split & Atomic State Merge (`tools/auto_portfolio_manager.py`):**
  - Replace single monolithic `_CYCLE_LOCK` behavior with `_SLOW_SCAN_LOCK` (held across heavy slow scanning) + short `_STATE_LOCK` (re-export `_CYCLE_LOCK = _SLOW_SCAN_LOCK` alias if referenced externally) + cross-process `FileLock` inside `_mutate_state_atomic(mutator, pf_positions=None)` that reloads `auto_pilot_state.json`, applies field-level merges (`high_water_marks`, `symbol_exit_timestamps`, `symbol_daily_entries`, `daily_circuit_breakers`, `mc_stats_cache`), and prunes `high_water_marks` strictly against fresh `self.engine.load_portfolio()["positions"]`.
  - Add `_DEPLOY_LOCK` around final entry commitment: inside `run_cycle`, right before `_execute_mc_auto_deploy_batch` and `_deploy_derivatives_setups`, reload fresh `pf_state` + `ap_state`, re-check circuit breakers / exit cooldowns, refresh candidate `spot_price` via `fetch_fast_spots` (when `quotes_override is None`), and serialize deployment under `_DEPLOY_LOCK` so `run_fast_tick` and `run_cycle` cannot race past portfolio caps or re-enter a just-stopped symbol.
  - Update `_LAST_SIGNAL_CACHE[sym]` in `analyze_invested_charts` **only when `sig.get("available")` is True** (never overwrite valid cached RSI/EMA signals with empty transient failures), and also populate `_LAST_SIGNAL_CACHE` for scanned candidates in `scan_opportunities`.
- **Non-Blocking Slow Scan in Daemon (`scripts/fast_risk_daemon.py`):**
  - Keep `run_daemon_iteration(..., force_slow=True)` **synchronous** when `async_slow=False` (default) so `tests/test_auto_portfolio_manager.py:278-284` (`SLOW_SCAN`) and `tests/test_tca_v2_and_drift.py:285-300` (`SKIPPED_OVERLAP`) remain 100% intact.
  - In `main()`, offload slow scan + `run_chart_strategy_cycle` to a single-worker `ThreadPoolExecutor(max_workers=1)` via `async_slow=True` / future polling so `1s` `FAST_TICK` iterations continue uninterrupted; reap future exceptions into `dispatch_system_issue_alert`.
  - Initialize `PaperTradingEngine(..., initial_capital=1_000_000.0, real_brokerage_mode=True, enforce_journal_gate=True)` matching UI parity, and exit with `sys.exit(1)` on unrecoverable crash (`MAX_CONSECUTIVE_ERRORS` exceeded) so Windows Task Scheduler `RestartCount` restarts the daemon cleanly (still exit `0` on intentional `fast_daemon.stop` / `TRADING_KILL_SWITCH`).

- [ ] **Step 1:** Write failing regression tests for (a) non-blocking `run_fast_tick` (<250ms) during a 2.0s mocked `mark_to_market`/`run_slow_scan`, (b) HWM & cooldown preservation when fast-tick closes a position mid-slow-scan (preventing stale re-entry), (c) candidate `_LAST_SIGNAL_CACHE` updates without poisoning good entries on `available=False`, and (d) `fast_risk_daemon` `real_brokerage_mode=True` + non-zero crash exit vs clean stop exit.
- [ ] **Step 2:** Refactor `mark_to_market` network isolation, `_mutate_state_atomic`, `_DEPLOY_LOCK` pre-entry refresh, and non-blocking `main()` slow-scan worker.
- [ ] **Step 3:** Run targeted tests (`test_auto_portfolio_manager.py`, `test_tca_v2_and_drift.py`, `test_real_brokerage_engine.py`, `test_portfolio_no_auto_reset_and_issue_alerts.py`).

### Task 1.2: Harden Windows Task Scheduler Supervision
**Files:**
- Modify: `scripts/setup_scheduler.py:1-129`
- Modify: `scripts/schedule_tasks.ps1:1-28`
- Test: `tests/test_scheduler_scripts.py` (create)

**Interfaces & Exact Contracts:**
- Add pure builder `build_scheduled_task_specs(repo_dir: str, et_offset_safe: bool = True) -> List[Dict[str, Any]]` and `render_schedule_ps1(specs: List[Dict[str, Any]]) -> str`, plus `--dry-run` (prints generated commands without writing `scripts/schedule_tasks.ps1`) and `--output <path>` CLI flags on `scripts/setup_scheduler.py` (`--install` writes + executes only when requested).
- Register 4 hardened tasks using valid PowerShell `New-ScheduledTaskSettingsSet -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable`:
  1. `FastRiskDaemon`: `AtLogOn` + periodic `15`-min watchdog repetition (safe via `fast_daemon.pid.lock` singleton!).
  2. `Automated_EOD_Audit`: `16:15` (converted to local OS timezone from `America/New_York` dynamically in builder) Mon–Fri invoking `.\.venv\Scripts\python.exe -m tools.eod_report --persist` (canonical module).
  3. `Automated_DailyAlerts` & `Automated_WeeklyBriefing`.

- [ ] **Step 1:** Write failing unit tests checking `build_scheduled_task_specs` & `render_schedule_ps1` syntax, valid `TimeSpan` flags, `tools.eod_report`, and `--dry-run` leaving tracked files clean.
- [ ] **Step 2:** Implement pure builders, ET-to-local trigger time conversion, `--dry-run`, and update `scripts/schedule_tasks.ps1`.
- [ ] **Step 3:** Verify `pytest tests/test_scheduler_scripts.py` passes and validate `.ps1` syntax with PowerShell `[System.Management.Automation.Language.Parser]::ParseInput`.

### Task 1.3: Fix `09:30 ET` Open-Market Feeds, Gap Quotes, Algorithmic NYSE Calendar & `PENDING_OPEN` Orders
**Files:**
- Create: `tools/market_calendar.py` (algorithmic NYSE holidays + 13:00 ET early closes for any year)
- Modify: `tools/market_data_feed.py:90-110, 335-423, 501-548, 620-692`
- Modify: `tools/broker_client.py:721-779`
- Modify: `tools/alpaca_stream.py:125-175`
- Modify: `tools/fill_model.py:48-136`
- Modify: `tools/risk_budget.py:718-735`
- Modify: `tools/auto_portfolio_manager.py:883-889, 1269-1320, 2086-2185`
- Modify: `tools/paper_trading.py:257-262, 441-458, 704-715, 764-779, 1517-1605`
- Modify: `tools/chart_engine.py:1241-1283` & `views/chart_desk_tab.py:665-690`
- Test: `tests/test_market_open_resilience.py` (create), `tests/test_chart_engine.py`, `tests/test_tca_v2_and_drift.py`, `tests/test_real_brokerage_engine.py`

**Interfaces & Exact Contracts:**
- **Algorithmic NYSE Calendar (`tools/market_calendar.py`):** Computes observed NYSE holidays (New Year's, MLK, Presidents, Good Friday, Memorial, Juneteenth, Independence, Labor, Thanksgiving, Christmas) + 13:00 ET early closes (July 3 / day before Jul 4, day after Thanksgiving, Christmas Eve) for any year. Wired into `RealisticFillModel.check_market_hours`, `RealisticFillModel.compute_us_market_session_info`, `auto_portfolio_manager.is_us_market_open`, `market_data_feed.is_us_regular_market_hours`, and `risk_budget.is_eod_entry_cutoff_active` (shifting cutoff 35m before 13:00 close on early-close days).
- **NYSE-Session-Aware `check_bar_freshness` (`tools/market_data_feed.py`):** During the opening bar window `[session_open_et, session_open_et + interval_td + max_age_seconds]` (or when checking `1d` bars before close), accept the latest regular bar from the immediately preceding NYSE trading session (handles 18h overnight and 66h Monday/holiday gaps), while STILL rejecting mid-day stale bars like Mon `00:00 ET` checked at Mon `11:00 ET` (`test_chart_engine.py:234-250`). In `fetch_us_equity_bars(..., now_utc=now_utc)`: forward `now_utc` into `fetch_alpaca_iex_bars`, and fall back to `fetch_yfinance_bars` when Alpaca IEX bars are **empty OR fail freshness** (`ok=False` / `status="STALE_DATA"`).
- **Absent-Tolerant Snapshot & Gap Rules (`tools/broker_client.py:721-779`, `tools/alpaca_stream.py:125-175`):**
  - Validate timestamp `"t"` age/session in `get_latest_snapshots` **only when `"t"` is present** (preserving existing unit tests that omit `"t"`).
  - If `dailyBar` is absent (pre-first-print at `09:30 ET`), check tight spread (`<= max_quote_spread_pct`) WITHOUT failing `dev_ok` against yesterday's `prevDailyBar.c` (so `>2.5%` gap quotes aren't masked), and NEVER silently return yesterday's `prevDailyBar.c` during RTH when quote/trade failed/stale (omit symbol so caller falls back to `yfinance`).
  - In `AlpacaMarketStream`, expire stale `_last_trades[sym]` entries when `(now - last_ts) > 1800s` (or ET session date rolls over via optional `"t"`).
- **Per-Symbol Cache & Deduped Chart Fetch:** `batch_fetch_ohlcv` caches valid non-empty per-symbol frames `(sym, period, interval)` instead of caching `{}` batch failures; `scan_opportunities` accepts `now_et: Optional[datetime.datetime] = None` and passes it to `dts_bridge.evaluate_intraday_entry_from_df`; `analyze_ticker_chart` accepts optional `bars_df: Optional[pd.DataFrame] = None, freshness: Optional[Dict[str, Any]] = None` used by `views/chart_desk_tab.py`.
- **`PENDING_OPEN` Retry Lifecycle (`tools/paper_trading.py`):** Pop triggered orders inside `_portfolio_lock()`, pass `exclude_order_id` cleanly in `execute_trade` (ignoring self for both `_has_duplicate_active_symbol` and `reserved_cash`), increment `fill_attempts` and restore back into `open_orders` on transient failure (marking `REJECTED` + event after `max_attempts=3` or permanent rejections like `REJECTED_DUPLICATE_SYMBOL` / `Insufficient Cash`).

- [ ] **Step 1:** Write failing unit tests covering algorithmic holidays/early closes (`2024`–`2030`), Monday `09:31 ET` `15m`/`1h`/`1d` freshness vs Mon `11:00 ET` `00:00` bar failure, stale IEX triggering yfinance fallback, `>4%` gap-open `get_latest_snapshots` (both with `"t"` and mock without `"t"`), `_last_trades` expiry, per-symbol `batch_fetch_ohlcv` failure isolation, and `PENDING_OPEN` restore vs max-attempt `REJECTED`.
- [ ] **Step 2:** Implement `tools/market_calendar.py` and apply surgical updates across the listed files.
- [ ] **Step 3:** Run targeted `pytest` (`test_market_open_resilience.py`, `test_chart_engine.py`, `test_tca_v2_and_drift.py`, `test_real_brokerage_engine.py`).

---

## Phase 2: Broker Reconciliation, Config Parity & Storage Integrity

### Task 2.1: Alpaca Mirroring Parity, Order IDs & Canonical EOD Reconciliation
**Files:**
- Modify: `tools/auto_portfolio_manager.py:2770-2785, 3121-3265, 3785-3805`
- Modify: `tools/paper_trading.py` (add locked `update_position_broker_meta` helper + broker metadata fields on positions/closed_trades)
- Modify: `tools/broker_client.py:120-143, 520-645`
- Modify: `tools/eod_report.py:240-480` (canonical EOD report & persistence + `reconcile_meridian_vs_alpaca_positions`)
- Modify: `scripts/fast_risk_daemon.py`
- Test: `tests/test_broker_reconciliation.py` (create), `tests/test_sleeve_and_ui_smoke.py`, `tests/test_chaos_recovery.py`

**Interfaces & Exact Contracts:**
- Keep `_mirror_open_to_alpaca(...) -> Tuple[bool, str]` **strictly 2-tuple** (`test_chaos_recovery.py`, `test_sleeve_and_ui_smoke.py`); add `_mirror_open_to_alpaca_with_meta(...) -> Tuple[bool, str, Dict[str, Any]]` (passing Meridian `qty` + `run_id=f"{trade_uuid[:34]}-{leg}"` for `-brk` / `-mkt` / `-stp` <= 48 chars). Add `allow_alpaca_mirror: Optional[bool] = None` to `_execute_mc_auto_deploy` / `_execute_mc_auto_deploy_batch` so `run_fast_tick` live deploys mirror identically without overloading `quotes_override is None`.
- Persist `alpaca_order_id`, `alpaca_client_order_id`, `broker_sync_status` (`SYNCED` / `MIRROR_FAILED`) via locked `PaperTradingEngine.update_position_broker_meta(position_id, meta)` (handling positions already moved to `closed_trades`). Guard UI auto-deploy buttons (`views/auto_portfolio_tab.py`) cleanly via cross-process `FileLock` or daemon lock awareness.
- Use **`tools/eod_report.py::generate_eod_report(..., persist=True)`** as canonical EOD writer (generating `reports/eod_audit_{date}.json` read by `tools/promotion_scorecard.py`), adding `reconcile_meridian_vs_alpaca_positions` (normalizing `unrealized_pnl_usd` / `unrealized_pl`) and invoking `DriftMonitor().analyze_session_drift(meridian_fills, alpaca_fills, session_date=..., persist=True)` using mapped `closed_trades` + `positions` vs `ap.get_orders(status="all")` once per trading day (`>= 16:05 ET`, idempotent per date, skipped on NYSE holidays).

- [ ] **Step 1:** Write failing tests verifying fast-tick MC mirror parity, exact Meridian `qty` forwarding, collision-free `client_order_id` suffixes, `update_position_broker_meta`, canonical `eod_report.generate_eod_report` Alpaca position diffing, and daemon idempotent post-close EOD + `DriftMonitor.analyze_session_drift`.
- [ ] **Step 2:** Implement `_mirror_open_to_alpaca_with_meta`, `allow_alpaca_mirror`, `update_position_broker_meta`, canonical EOD reconciliation, and daemon EOD trigger.
- [ ] **Step 3:** Run targeted `pytest` (`test_broker_reconciliation.py`, `test_sleeve_and_ui_smoke.py`, `test_chaos_recovery.py`, `test_tca_v2_and_drift.py`).

### Task 2.2: Unified `FileLock` Helper, Config Preservation, Log Rotation & Complete SQLite->Supabase Sync
**Files:**
- Create: `tools/file_io.py` (`FileLock`, `atomic_write_json`, `locked_rotate_and_append_jsonl` using `max_bytes: int = 10 * 1024 * 1024`, `backup_count: int = 3`)
- Modify: `tools/auto_portfolio_manager.py:551-625, 907-990, 1199-1215`
- Modify: `tools/paper_trading.py:207-232, 1498-1515, 2075-2350`
- Modify: `tools/risk_budget.py:881-906`, `tools/sleeve_tracker.py:371-397`, `tools/google_news_scraper.py:571-615`, `tools/agent_reach_client.py:50-57`
- Modify: `tools/desk_data_loader.py` & `journal/schemas/desk_v2_runtime.schema.json`
- Modify: `data/storage.py:100-365, 800-938, 1280-1497` & `scripts/migrate_sqlite_to_supabase.py:1-203`
- Test: `tests/test_storage_and_locking.py` (create), `tests/test_desk_v2_config_and_loader.py`

**Interfaces & Exact Contracts:**
- **Preserving `AutoPilotConfig` Extra Keys without Unit Split-Brain:** Keep `_extra_fields: Dict[str, Any]` on `AutoPilotConfig` (populated in `from_dict` for unknown keys and re-emitted in `to_dict`), avoiding shadow dataclass fields that contradict `DeskV2Config`'s units (`daily_realized_drawdown_limit_pct: 2.0` vs `DeskV2Config.intraday_drawdown_halt_pct: 0.02`), and sync/log explicit mapping if legacy keys differ from `DeskV2Config`. Keep `os.replace`/`time.sleep` patches in `tools.auto_portfolio_manager` functional when delegating to `tools/file_io.py`.
- **Locking & Rotation:** Wrap `PaperTradingEngine` (`cancel_order`, `apply_dividend`, `apply_stock_split`, `apply_short_borrow_cost`, `set_starting_capital`, `_ensure_portfolio_file`) in `_portfolio_lock()` + atomic write; replace raw unlocked JSONL appends in `_append_log_record` (`auto_pilot_log.jsonl`), `record_blocked_trade`, and `append_shadow_trade` with `FileLock`-guarded size-based rotation (`10 * 1024 * 1024`, `.1`..`.3` backups).
- **Schema & Database Completeness:** Update `journal/schemas/desk_v2_runtime.schema.json` with additive optional properties (`open_orders`, `alpaca_order_id`, `broker_sync_status`, `entry_tca_friction_usd`, etc.) and add advisory validation in `tools/desk_data_loader.py` (`strict: bool = False` preserving soft fallback defaults for `test_desk_v2_config_and_loader.py`). In `data/storage.py`: execute `PRAGMA busy_timeout=15000` *before* `PRAGMA journal_mode=WAL` (`timeout=15.0`); add `record_portfolio_snapshot(snapshot)` + `fetch_portfolio_snapshots(limit=50)` on `StorageBackend`; add deterministic dedup keys / unique indexes (`(tenant_id, snapshot_at, mode)` on `portfolio_snapshots`, `(tenant_id, ticker, timeframe, created_at)` on `chart_analyses`, `(tenant_id, created_at, symbol, timeframe, strategy_id)` on `pending_trade_setups`) so `scripts/migrate_sqlite_to_supabase.py` cleanly upserts all 7 schema tables idempotently.

- [ ] **Step 1:** Write failing unit tests for `_extra_fields` preservation in `save_auto_pilot_config`, locked `PaperTradingEngine` lifecycle methods, rotating JSONL append under `10 * 1024 * 1024` rule, advisory `desk_v2_runtime` validation, `record_portfolio_snapshot`/`fetch_portfolio_snapshots`, and 7-table `migrate_sqlite_to_supabase.py` dry-run/upsert.
- [ ] **Step 2:** Create `tools/file_io.py`, wire locks/rotation/config preservation, extend `data/storage.py` & `scripts/migrate_sqlite_to_supabase.py`.
- [ ] **Step 3:** Run targeted `pytest` (`test_storage_and_locking.py`, `test_desk_v2_config_and_loader.py`, `test_auto_portfolio_manager.py`, `test_chaos_recovery.py`, `test_no_hardcoded_financials.py`).

---

## Phase 3: Walk-Forward Strategy Validation & YAGNI-Scoped Modularization

### Task 3.1: Multi-Year TCA-Adjusted Walk-Forward Validation (`AutoPortfolioManager` + `replay_harness`)
**Files:**
- Modify: `tools/calc/walk_forward_backtest.py`
- Modify: `tools/backtest.py:421-491`
- Modify: `scripts/replay_harness.py:154-205`
- Modify: `tools/promotion_scorecard.py:123-341`
- Test: `tests/test_walk_forward_strategy_validation.py` (create)

**Interfaces & Exact Contracts:**
- Lazy-import `AutoPortfolioManager` inside `run_autopilot_walk_forward(...)` in `tools/calc/walk_forward_backtest.py` (avoiding circular import with `auto_portfolio_manager.py:38`). Explicit signature:
  `run_autopilot_walk_forward(tickers: List[str], *, period: str = "5y", benchmark: str = "SPY", train_days: int = 126, test_days: int = 42, initial_capital: float = 200_000.0, ohlcv_map: Optional[Dict[str, pd.DataFrame]] = None, allow_synthetic_fallback: bool = False) -> Dict[str, Any]`.
  - Runs strictly inside a `TemporaryDirectory` (`enable_ai_committee_gate=False`, `enable_news_due_diligence=False`, `enable_dynamic_watchlist=False`), does NOT drop whole universe via `dropna()`, evaluates net-of-`TCAModelV2` annualized return, Sharpe, Sortino, Max Drawdown, `net_alpha_vs_spy_pct`, and `wfe_ratio` (`avg_oos_sharpe / avg_is_sharpe` with `<=0` guard matching `WalkForwardBacktester`). Wire via `BacktestSandbox.run_autopilot_walk_forward`.
- Fix `scripts/replay_harness.py::_load_csv_bar_steps`: build prior completed daily bars (`bar_date < current_date` via `resample("1D")` completed OHLCV) for `daily_ohlcv` with explicit warmup check (`>= 20` daily bars when available; clean fallback notice for single-day fixtures).
- Extend `evaluate_promotion_scorecard(..., walk_forward_summary: Optional[Dict[str, Any]] = None)` in `tools/promotion_scorecard.py`: validate OOS gates (`wfe_ratio >= 0.4`, `net_alpha_vs_spy_pct > -5.0`, positive net Sharpe) ONLY when `walk_forward_summary` is provided (non-blocking when `None` so `tests/test_chaos_recovery.py:345-357` keeps returning `"READY"`).

- [ ] **Step 1:** Write failing tests with injected deterministic 2y OHLCV verifying `run_autopilot_walk_forward` net-of-TCA metrics & `wfe_ratio`, explicit failure when missing data & `allow_synthetic_fallback=False`, completed-day resampling in `replay_harness`, and non-breaking `promotion_scorecard` `walk_forward_summary` gate.
- [ ] **Step 2:** Implement `run_autopilot_walk_forward`, `BacktestSandbox` wrapper, `replay_harness` daily resampling, and `promotion_scorecard` WFE check.
- [ ] **Step 3:** Run `pytest` (`test_walk_forward_strategy_validation.py`, `test_tca_v2_and_drift.py`, `test_chaos_recovery.py`).

### Task 3.2: Safe YAGNI-Scoped Modularization of `dashboard.py` & Stateless `auto_portfolio_manager` Kernels
**Files:**
- Modify: `dashboard.py` (extract inline CSS to `views/styles.py`, hoist module-level `@st.cache_*` functions out of `elif` blocks at `L4286, 4863, 4937, 6448, 6452` and top-level `_quant_lab_ui_mod` import at `L5551`, extract heavy inline routes into domain `views/` modules; keep `<150`-line small routes grouped cleanly and retain `load_pipeline_ledger_dcf_metrics` + `get_dcf_company_profile` re-exports)
- Create: `views/styles.py`, `views/executive_summary_tab.py`, `views/portfolio_blotter_tab.py`, `views/valuation_tab.py`, `views/research_studio_tab.py`, `views/copilot_tab.py`, `views/portfolio_lab_tab.py`, `views/conviction_tab.py`, `views/governance_tabs.py` (complete 1:1 coverage across all 19 `NAV_CHOICES` routes alongside existing `views/auto_portfolio_tab.py`, `views/chart_desk_tab.py`, `views/desk_v2_tab.py`, `views/watchlist_tab.py`, `views/backtest_tab.py`, `tools/meridian_desk_ui.py`, `tools/quant_lab_ui.py`)
- Create: `tools/autopilot_mc.py` (pure NumPy Monte Carlo kernels `L99-547`) & `tools/autopilot_technicals.py` (pure indicator + signal math `L1324-1471`), re-exported faithfully by `tools/auto_portfolio_manager.py`. Keep `tools/paper_trading.py` as one coherent engine module (already reduced via `tools/file_io.py`, preserving all `yf` & lock patches with zero churn).
- Test: `tests/test_sleeve_and_ui_smoke.py`, `tests/test_no_hardcoded_financials.py`, full `pytest`, full `sandbox_open_market_audit.py`

- [ ] **Step 1:** Extract pure stateless kernels (`tools/autopilot_mc.py`, `tools/autopilot_technicals.py`) from `tools/auto_portfolio_manager.py` and re-export all public/test symbols. Verify targeted tests + `test_no_hardcoded_financials.py`.
- [ ] **Step 2:** Extract `views/styles.py`, hoist `@st.cache_*` helpers cleanly to module scope, extract the 8 grouped domain `views/*.py` modules from `dashboard.py` with clean dependency passing, preserving `load_pipeline_ledger_dcf_metrics` & `get_dcf_company_profile`.
- [ ] **Step 3:** Run `tests/test_sleeve_and_ui_smoke.py` (`AppTest`), full `.\.venv\Scripts\pytest.exe -q`, 8-stage `sandbox_open_market_audit.py` against the worktree, and `CodeRabbit` / diff review before declaring completion on `feat/architecture-hardening-v2`.
