# Meridian V2 Post-Audit Remediation & Quantitative Findings Report

- **Generated (UTC):** `2026-12-29T00:28:00Z`
- **Target Repository:** `D:\AI-Workspace\finance agents for research`
- **Active Branch:** `feat/meridian-v2-stage6-remediation` (from clean `main` at `207bca8`)
- **2025–2026 Holdout Status:** **`LOCKED`** (`holdout_locked: true`; rows `> 2024-12-31` never loaded, inspected, or evaluated)
- **Live Execution Status:** `config/local_alpha_weights.json` (`sha256=51f8ab158995ba630fdd5595e4c0df5dcba0442c89717d5b9273c4508e95975a`) is **NOT wired** into `tools/auto_portfolio_manager.py`, `scripts/fast_risk_daemon.py`, or `dashboard.py`. `journal/paper_portfolio.json` was never read or modified by our code.

---

## 1. Executive Summary

All engineering and diagnostic remediation phases are complete and verified (`ruff check .`: clean; `pytest -m "not live" -q`: `509 passed, 2 skipped, 5 deselected`; research lake integrity: `ok: true`; Cold Path artifact SHA-256: verified).

Quantitatively, aligning the CPCV evaluator with the realized daily-MTM `1.5x TCAModelV2` OOS simulator eliminated the previous **2.89x Sharpe discrepancy** (`+1.387` CPCV vs. `0.48` OOS), bringing `Ridge (alpha=250.0)` CPCV mean OOS Sharpe (`0.533`) into direct agreement with expanding walk-forward OOS Sharpe (`0.53`). However, two of the three pre-registered `2016–2024` gates still failed (`PBO = 0.5778 >= 0.20` and `Carhart 4-Factor Alpha = -0.49% <= 0.00%`), so the `2025–2026` holdout remains **strictly locked**. Furthermore, a zero-free-parameter Cross-Sectional Momentum + 50-DMA Trend Gate + Inverse-Volatility benchmark outperformed the fitted ML grid (`Net Sharpe 0.55` vs. `0.53`, `Max DD -31.15%` vs. `-37.53%`), supporting reframing the strategy as a drawdown-controlled tactical beta overlay rather than a Carhart-alpha sleeve.

---

## 2. Git Hygiene, Live Servers & Operational Audit

### Branch State (Unpushed)
| Branch | Commit | Purpose / Status |
| :--- | :--- | :--- |
| `main` | `207bca8` | Clean baseline (`trader/state/` remains untracked runtime state) |
| `feat/meridian-v2-hardening` | `207bca8` | Clean hardening baseline |
| `wip/research-watchlist-edits` | `8a8a644` | Safely isolates 12 prior unstaged NVIDIA / DeepResearcher / `trader/watchlist.json` edits |
| `feat/meridian-v2-stage6-remediation` | Head commit | Contains all engineering fixes, aligned CPCV, Stage 6 run, tests, and reports |

**Push Commands (Run Upon Approval):**
```bash
git push origin main feat/meridian-v2-hardening feat/meridian-v2-stage6-remediation
```

### Live Meridian App Servers Observed
| Service | Process / Script | PID | Local Endpoint |
| :--- | :--- | ---: | :--- |
| Streamlit Dashboard | `streamlit run dashboard.py` | `21080` | `127.0.0.1:8501` |
| Fast Risk Daemon | `scripts/fast_risk_daemon.py` | `26572` | Background daemon |
| Meridian MCP Server | `python -m connectors.mcp_server` | `7484` | MCP stdio/local |
| NVIDIA Deep Researcher | `nat serve --config_file configs/config_web_default_llamaindex.yml` | `28976` | `127.0.0.1:8000` |

> **Operational Caveat:** `journal/paper_portfolio.json` is gitignored and was untouched by remediation code, though its local SHA-256 changed externally while the live `fast_risk_daemon.py` / `dashboard.py` processes were running.

---

## 3. Engineering Remediation Summary

### A. `JournalGate` Explicit Clock Injection
- Added optional `as_of: Optional[Union[datetime.datetime, datetime.date]] = None` (defaulting to live `datetime.now(timezone.utc)`) to `JournalGate.validate_trade` and `JournalGate.append_journal_record` in `tools/journal_gate.py`.
- Updated `tools/paper_trading.py` to forward `current_time` as `as_of` into `JournalGate` (including queued working-order fills).
- Removed the `datetime.now()` monkeypatch (`_SimulatedDateTime` / `clock_box`) from `scripts/run_baseline_scorecard.py`.
- Added unit tests in `tests/test_journal_gate.py` covering historical `as_of` dates, timezone-to-UTC conversion, `as_of=None` live UTC default, and `PaperTradingEngine` forwarding.

### B. CPCV vs. Realized OOS Simulator Alignment
- Extracted `compute_lagged_exec_inputs` and `simulate_portfolio_from_panels` into `tools/calc/local_alpha_model.py` as the single canonical execution engine shared by both `evaluate_candidates_cpcv` and `scripts/run_local_alpha_stage6.py`.
- Updated `evaluate_candidates_cpcv` to score realized daily-MTM `1.5x TCAModelV2` portfolio returns with identical `t-1` lagging, `dist_50dma > 0` trend gating, `60d` rebalance cadence, `1/top_k` slot cash-drag budget, `1/atr_pct_14d` inverse-volatility sizing, and contiguous test-block segmentation.
- Added unit tests in `tests/test_local_alpha_model.py` verifying zero-lookahead on `compute_lagged_exec_inputs`, `1.5x` TCA drag, trend-gate cash drag, inverse-volatility weighting, and bounded linear candidate grid (`<= 12`).

---

## 4. Quantitative Audit Findings & Red Flags (`2016–2024`)

### A. Decomposition of the `+1.387` CPCV vs. `0.48` OOS Sharpe Gap (`shallow_tree`, `max_depth=3, min_child_samples=250`)
| Ablation Step | CPCV Mean OOS Sharpe | CPCV Median OOS Sharpe | Delta |
| :--- | ---: | ---: | ---: |
| 1. Legacy 60d block CPCV (no gate, `1/k`, 12 bps flat, concatenated test groups) | `+1.3873` | `+1.2605` | — |
| 2. + `dist_50dma > 0` trend gate | `+1.2224` | `+1.0388` | `-0.1649` |
| 3. + Fixed `1/5` slot cash-drag budget | `+1.2388` | `+1.0461` | `+0.0164` |
| 4. + Split non-contiguous CPCV test blocks (stop stepping across multi-year seams) | `+0.5681` | `+0.3930` | **`-0.6707`** |
| 5. + Daily MTM (`252/yr`) + `1.0x TCAModelV2` + `0%` cash yield | `+0.4477` | `+0.3688` | `-0.1204` |
| 6. + `1.5x TCAModelV2` friction (Aligned CPCV) | **`+0.4344`** | **`+0.3574`** | `-0.0133` |
| **Reference: Expanding WF Daily OOS (`1.5x` TCA)** | **`+0.4800`** | — | `+0.0456` |

### B. Before-vs-After Stage 6 Performance (`2017-06-27` to `2024-10-04`, `1831` OOS Days)
| Metric | Stage 6 `20d` Initial (`shallow_tree`) | Stage 6 `60d` Pre-Remediation (`207bca8`) | Stage 6 `60d` Remediated (`ridge α=250`, InvVol) | Zero-Param XS Mom + InvVol Benchmark | SPY Buy & Hold |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **CPCV Evaluator** | Legacy 20d block | Legacy 60d block | **Aligned Daily `1.5x` TCA** | — | — |
| **CPCV Mean IS / OOS Sharpe** | `+0.822` / `+1.044` | `+0.845` / `+1.387` | `+0.711` / **`+0.533`** | — | — |
| **CPCV PBO (`< 0.20` gate)** | `0.3111` (`FAIL`) | `0.5333` (`FAIL`) | **`0.5778` (`FAIL`)** | — | — |
| **OOS Total Return (`1.0x` / `1.5x` TCA)** | — | `+83.68%` / `+79.69%` | `+119.33%` / **`+114.04%`** | `+116.81%` / **`+110.99%`** | `+166.44%` |
| **OOS CAGR (`1.5x` TCA)** | — | `+8.40%` | `+11.05%` | `+10.83%` | `+14.45%` |
| **OOS Net Sharpe (`1.0x` / `1.5x` TCA)** | — | `0.50` / `0.48` | `0.55` / **`0.53`** | `0.57` / **`0.55`** | `0.70` |
| **OOS Max Drawdown (`1.5x` TCA)** | — | `-19.65%` | `-37.53%` | `-31.15%` | `-33.80%` |
| **Carhart 4-Factor Alpha (`1.5x` TCA)** | — | `+0.24%` (`t=+0.06`) | **`-0.49%` (`t=-0.14`, `FAIL`)** | `-0.46%` (`t=-0.12`) | `+0.39%` (`t=+0.48`) |
| **Mkt-RF Beta (`1.5x` TCA)** | — | `0.551` | `0.841` | `0.748` | `0.948` |
| **Cumulative `N_trials` / DSR (`1.5x`)** | `24` / — | `36` / `0.1987` | `44` / `0.2153` | `1` (un-tuned) | — |
| **2025–2026 Holdout Status** | `LOCKED` | `LOCKED` | **`LOCKED`** | — | — |

### C. Why Issues Persisted Even After Regularization & Model Simplification
1. **Mirage Removed, Not Masked:** Removing non-contiguous seam skipping, block smoothing, and tree variance pulled `shallow_tree` down from `+1.387` to `+0.434` and aligned `Ridge (alpha=250)` CPCV (`0.533`) with realized OOS (`0.53`).
2. **Near-Collinear Regularized Grid (`PBO = 0.5778`):** With 25 ETFs at a 60-day horizon, all four `Ridge` penalties (`250, 1000, 2500, 5000`) cluster inside `0.711–0.714` IS Sharpe and `0.518–0.533` OOS Sharpe. Minor fold noise swaps their ranks, leaving the IS winner at or below the OOS median in `57.8%` of splits.
3. **Volatility-Chasing Regression Weight (`atr_pct_14d = +0.02284`):** Regressing unconditional 60-day returns caused `Ridge` to put its largest standardized weight on `atr_pct_14d` (`+0.02284`, over `3x` larger than `xs_mom_120d` at `+0.00665`), tilting into high-beta equity ETFs (`Mkt-RF` beta `0.841`, Max DD `-37.53%`).
4. **Cash Drag vs. Risk-Free Rate (`Alpha = -0.49%`):** Unallocated cash during trend-off regimes (`dist_50dma <= 0`) earns `0.0%` while Carhart factor regression subtracts Kenneth French `RF` (creating negative alpha drift when cash-heavy in 2022–2024).
5. **Zero-Parameter Benchmark Beats ML:** Un-tuned `xs_mom_60d` + `dist_50dma > 0` + `1/atr_pct_14d` beat `Ridge` on Net Sharpe (`0.55` vs. `0.53`), Profit Factor (`2.56` vs. `2.29`), equity beta (`0.748` vs. `0.841`), and Max Drawdown (`-31.15%` vs. `-37.53%`) with zero fitted parameters.

---

## 5. Verification Suite Results

| Check | Result |
| :--- | :--- |
| `ruff check .` | `All checks passed!` |
| `pytest -m "not live" -q` | `509 passed, 2 skipped, 5 deselected in 310.82s` |
| `python scripts/build_research_lake.py --verify` | `ok: true` (`etf_daily`: 68,406 rows; `macro_daily`: 2,798 rows; `ff_factors_daily`: 2,723 rows) |
| `load_model_artifact('config/local_alpha_weights.json', verify_hash=True)` | `RidgeAlphaModel`, `sha256=51f8ab158995ba630fdd5595e4c0df5dcba0442c89717d5b9273c4508e95975a`, `holdout_locked=True`, `n_trials=44` |
| `data/lake/experiment_trials.jsonl` | `44` immutable lines (`36` prior + `8` new) |

---

## 6. Recommended Next Steps

1. **Reframe the Strategy Mandate:** Treat this 25-ETF sleeve as a **drawdown-controlled tactical beta / trend-following overlay** rather than a Carhart-4-factor alpha sleeve.
2. **Eliminate Grid Search Fatigue (`N_trials`):** Either adopt the zero-parameter `xs_mom_60d + dist_50dma > 0 + 1/atr_pct_14d` rule (`N_trials = 1`) or evaluate a single pre-specified hypothesis (e.g., orthogonalizing/excluding `atr_pct_14d` from return prediction and crediting `DGS3MO`/`RF` yield on idle cash) before touching `2025–2026`.
3. **Keep `2025–2026` Locked & Live Code Unwired:** Do not unlock `2025–2026` or wire `config/local_alpha_weights.json` into live trading until all three gates pass cleanly.
