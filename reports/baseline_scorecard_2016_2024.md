# Meridian V2 Baseline Scorecard (2016–2024, Pre-Holdout)

- **Generated (UTC):** 2026-12-28T13:27:47Z
- **Sample Window (Locked):** `2016-03-31` to `2024-12-31` (`2204` trading days; `60`-bar warmup from `2016-01-04`; **2025–2026 strictly excluded**)
- **Universe:** `25` Alpaca SIP daily ETFs (`data/lake/etf_daily.parquet`; `XLC` enters post-inception `2018-06-19` after 20 bars)
- **Factor Dataset:** Kenneth French daily 4-factor (`data/lake/ff_factors_daily.parquet`, `Mkt-RF, SMB, HML, Mom, RF`)
- **Initial Capital:** `$200,000.00` | **Execution:** Strictly lagged `date < t` signals -> `t` Open (`09:35 ET`) -> `t` Close (`16:00 ET`) MTM
- **Friction Scenarios:** `1.0x` and `1.5x` `TCAModelV2` (runtime: `1161.5s` / `1159.4s`)

## Headline Performance Comparison (2016–2024)

| Metric | AutoPilot (1.0x TCA) | AutoPilot (1.5x TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: |
| Ending Equity | $216,798.47 | $211,169.74 | $658,760.00 |
| Total Return | +8.35% | +5.52% | +229.38% |
| Annualized Return (CAGR) | +0.92% | +0.62% | +14.61% |
| Annualized Volatility | 3.77% | 3.71% | 17.52% |
| Net Sharpe (vs. FF RF) | -0.25 | -0.34 | 0.76 |
| Sharpe 95% Bootstrap CI | [-0.91, 0.42] | [-0.99, 0.34] | — |
| Sortino Ratio | -0.33 | -0.44 | 1.05 |
| Max Drawdown | -9.14% | -11.78% | -33.80% |
| Max DD 95% Bootstrap CI | [-20.43%, -5.06%] | [-21.49%, -5.20%] | — |
| Calmar Ratio | 0.10 | 0.05 | 0.43 |
| Closed Trades (Open at End) | 78 (7) | 79 (7) | — |
| Win Rate | 44.87% | 45.57% | — |
| Profit Factor | 1.27 | 1.22 | — |
| Total TCA Friction Paid | $1,561.63 | $2,309.09 | $0.00 |
| Return Skew / Excess Kurtosis | -0.67 / 4.52 | -0.84 / 5.74 | — |
| DSR (N_trials=1 baseline) | 0.2288 | 0.1553 | — |

## Carhart 4-Factor OLS Attribution (`r_strat - RF ~ Mkt-RF + SMB + HML + Mom`)

| Factor Metric | AutoPilot (1.0x TCA) | AutoPilot (1.5x TCA) | SPY Buy & Hold |
| :--- | ---: | ---: | ---: |
| Annualized Alpha | -1.85% | -2.10% | +0.25% |
| Alpha OLS t-stat (p-value) | -1.56 (0.1198) | -1.77 (0.0775) | +0.36 (0.7155) |
| Alpha HAC t-stat (p-value) | -1.50 (0.1349) | -1.69 (0.0914) | +0.53 (0.5992) |
| Mkt-RF Beta | 0.061 | 0.056 | 0.949 |
| SMB Beta | 0.027 | 0.021 | -0.090 |
| HML Beta | -0.024 | -0.018 | 0.014 |
| Mom Beta | 0.029 | 0.033 | -0.005 |
| R-Squared (Adj. R²) | 0.130 (0.129) | 0.113 (0.112) | 0.986 (0.986) |
| Overlapping Factor Days | 2203 | 2203 | 2203 |

## Regime Breakdown

### 1.0x TCAModelV2 Friction

| Regime | Window | Days | Strategy Ret | SPY Ret | Net Sharpe | Max DD | Factor Alpha (t-stat) | Mkt Beta |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2020 Crash (Peak-to-Trough) | `2020-02-19`–`2020-03-23` | 24 | -4.29% | -33.80% | -5.49 | -6.09% | -26.32% (-0.84) | 0.028 |
| 2020 Full Year | `2020-01-02`–`2020-12-31` | 253 | +1.27% | +17.35% | 0.17 | -6.09% | -0.82% (-0.20) | 0.027 |
| 2022 Bear (Peak-to-Trough) | `2022-01-03`–`2022-10-12` | 196 | -5.18% | -24.50% | -1.27 | -6.56% | -5.14% (-0.94) | 0.163 |
| 2022 Full Year | `2022-01-03`–`2022-12-30` | 251 | -3.38% | -18.64% | -0.84 | -6.56% | -4.10% (-0.93) | 0.165 |
| 2023-2024 Bull | `2023-01-03`–`2024-12-31` | 502 | +2.75% | +58.24% | -1.05 | -5.18% | -6.61% (-3.66) | 0.170 |

### 1.5x TCAModelV2 Friction

| Regime | Window | Days | Strategy Ret | SPY Ret | Net Sharpe | Max DD | Factor Alpha (t-stat) | Mkt Beta |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2020 Crash (Peak-to-Trough) | `2020-02-19`–`2020-03-23` | 24 | -4.78% | -33.80% | -5.34 | -6.89% | -21.58% (-0.61) | 0.037 |
| 2020 Full Year | `2020-01-02`–`2020-12-31` | 253 | +0.34% | +17.35% | -0.03 | -6.89% | -1.80% (-0.40) | 0.033 |
| 2022 Bear (Peak-to-Trough) | `2022-01-03`–`2022-10-12` | 196 | -4.69% | -24.50% | -1.20 | -6.15% | -4.93% (-0.92) | 0.152 |
| 2022 Full Year | `2022-01-03`–`2022-12-30` | 251 | -2.61% | -18.64% | -0.72 | -6.15% | -3.53% (-0.82) | 0.156 |
| 2023-2024 Bull | `2023-01-03`–`2024-12-31` | 502 | -0.18% | +58.24% | -1.69 | -5.33% | -7.22% (-3.97) | 0.121 |

## Methodological & Audit Notes

- **Holdout Lock:** `etf_daily.parquet` and `ff_factors_daily.parquet` were filtered to `<= 2024-12-31` immediately upon load and asserted via runtime check; **2025–2026 rows were never touched.**
- **Simulated `JournalGate` Clock:** `AutoPortfolioManager` enforces `enforce_journal_gate=True` on every order and sets `review_date = eff_now_et + offset`, whereas `tools/journal_gate.py` compares `review_date` against live UTC `datetime.now()`. Inside this script only, `JournalGate` sees the simulated bar date so all 4 fiduciary rules run identically to live trading without rejecting historical dates as "in the past". (Flagged as a latent backtester/production note; `tools/journal_gate.py` was not modified in Stage 5.)
- **Runtime Parity Acceleration:** `summarize_chart_signal(compute_technical_indicators(df), sym)` used an exact scalar NumPy rewrite asserted bit-for-bit equal to production `tools/autopilot_technicals.py`, `GsQuantBridge.analyze_return_series` used NumPy fallback parity (`annualized_vol_pct`, `max_drawdown_pct`, `var_95_daily_pct`, `beta_vs_benchmark`, `correlation_vs_benchmark` exact; `gs_sharpe` is unused when `enable_mc_decision_engine=True`), and single-threaded worker temp dirs skipped `FileLock`/`fsync`/`log.jsonl` overhead (no strategy rules altered).
- **Configuration Parity:** Matches `WalkForwardBacktester.run_autopilot_walk_forward` defaults (`enable_tca_v2=True`, `enable_macro_regime_gate=False`, `enable_ai_committee_gate=False`, `enable_news_due_diligence=False`, `enforce_day_trader_skill=False`, `cash_reserve_usd=20,000`, `equity_stop_loss_pct=8.0`, `equity_take_profit_pct=18.0`).
- **Bootstrap Spec:** Politis & Romano (1994) stationary block bootstrap (`block_size=15`, `n_boot=2000`, `seed=42`, average FF annualized `RF` over the evaluation window).
- **DSR Note:** Baseline reports `N_trials=1` (single un-tuned rule set, reducing DSR to PSR(0)); Stage 6 must pass the cumulative `experiment_trials.jsonl` trial count.
