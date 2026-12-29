# Meridian V2 Stage 6 Postmortem & Holdout Lock Report (`2016–2024`)

- **Date (UTC):** `2026-12-29T00:18:00Z`
- **Branch:** `feat/meridian-v2-stage6-remediation`
- **Holdout Status:** **`LOCKED`** (`holdout_locked: true`; `2025–2026` rows `date > 2024-12-31` were **never loaded, inspected, or evaluated**)
- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `44` cumulative immutable trials (`36` prior + `8` remediated aligned-CPCV trials)
- **Live Execution Status:** `config/local_alpha_weights.json` (`sha256=51f8ab158995ba63...`) is **NOT wired** into `tools/auto_portfolio_manager.py`, `scripts/fast_risk_daemon.py`, or `dashboard.py`. `journal/paper_portfolio.json` remains 100% untouched.

---

## 1. Before-vs-After Stage 6 Comparison (`2016–2024` Pre-Holdout Window)

| Metric | Stage 6 `20d` Initial (`shallow_tree`) | Stage 6 `60d` Pre-Remediation (`207bca8`, `shallow_tree`) | Stage 6 `60d` Remediated (`ridge α=250`, InvVol) | Zero-Param XS Mom + InvVol Benchmark | SPY Buy & Hold (`2017-06-27`–`2024-10-04`) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **CPCV Evaluator** | Legacy 60d/20d block | Legacy 60d block (no gate) | **Aligned Daily MTM `1.5×` TCA** | — | — |
| **CPCV Mean IS / OOS Sharpe** | `+0.822` / `+1.044` | `+0.845` / `+1.387` | `+0.711` / **`+0.533`** | — | — |
| **CPCV PBO** | `0.3111` (`FAIL`) | `0.5333` (`FAIL`) | `0.5778` (`FAIL`) | — | — |
| **OOS Net Return (`1.0×` / `1.5×` TCA)** | — | `+83.68%` / `+79.69%` | `+119.33%` / **`+114.04%`** | `+116.81%` / **`+110.99%`** | `+166.44%` |
| **OOS CAGR (`1.5×` TCA)** | — | `+8.40%` | `+11.05%` | `+10.83%` | `+14.45%` |
| **OOS Net Sharpe (`1.0×` / `1.5×` TCA)** | — | `0.50` / `0.48` | `0.55` / **`0.53`** | `0.57` / **`0.55`** | `0.70` |
| **OOS Max Drawdown (`1.5×` TCA)** | — | `-19.65%` | `-37.53%` | `-31.15%` | `-33.80%` |
| **Carhart 4-Factor Alpha (`1.5×` TCA)** | — | `+0.24%` ($t=+0.06$) | **`-0.49%`** ($t=-0.14$) | `-0.46%` ($t=-0.12$) | `+0.39%` ($t=+0.48$) |
| **Mkt-RF Beta (`1.5×` TCA)** | — | `0.551` | `0.841` | `0.748` | `0.948` |
| **Cumulative `N_trials` / DSR (`1.5×`)** | `24` / — | `36` / `0.1987` | `44` / `0.2153` | `1` (no tuning) | — |
| **2025–2026 Holdout Status** | `LOCKED` | `LOCKED` | **`LOCKED`** | — | — |

---

## 2. Why the Holdout Gate Remained Locked

Two of the three pre-registered `2016–2024` gates failed under honest, aligned evaluation:

1. **`CPCV PBO < 0.20` — `FAIL` (`0.5778` observed):**
   - Even after removing `shallow_tree` and restricting the grid to 8 strongly regularized linear models (`Ridge α ∈ {250, 1000, 2500, 5000}` and `ElasticNet α ∈ {0.001..0.01}`), the 4 `Ridge` configurations cluster within `0.711–0.714` IS Sharpe and `0.518–0.533` OOS Sharpe.
   - Because cross-sectional 60-day ETF excess returns have a low signal-to-noise ratio across 25 ETFs, minor split-level noise flips rankings among nearly collinear `Ridge` penalties, causing the IS-optimal penalty to finish at or below the OOS median in `57.8%` of splits.
2. **`Carhart 4-Factor Alpha (1.5× TCA) > 0.00%` — `FAIL` (`-0.49%`, $t = -0.14$, $p = 0.8911$):**
   - `Ridge (α = 250)` learned its largest standardized coefficient on `atr_pct_14d` (`+0.02284`, over `3×` larger than `xs_mom_120d` at `+0.00665`), tilting selection toward higher-volatility equity beta (`Mkt-RF` beta `0.841`, Max DD `-37.53%`) rather than market-neutral factor alpha.
   - Furthermore, unallocated cash during trend-off periods (`dist_50dma <= 0`) earns `0.0%` in this conservative simulator while `compute_factor_alpha` subtracts Kenneth French `RF` (which averaged `~4–5%` in 2022–2024), creating a structural negative intercept drag whenever the strategy sits in cash.
3. **`Net Total Return (1.5× TCA) > 0.00%` — `PASS` (`+114.04%`, CAGR `+11.05%`, Net Sharpe `0.53`).**

---

## 3. Key Quantitative Findings & Strategic Recommendation

1. **CPCV-vs-OOS Discrepancy Fully Resolved:**
   - Aligning CPCV with the exact daily-MTM `1.5× TCAModelV2` simulator, `dist_50dma > 0` trend gate, `1/top_k` cash-drag budget, inverse-volatility sizing, and contiguous test-block boundaries reduced `shallow_tree` CPCV Sharpe from `+1.3873` to `+0.4344` (vs `0.48` OOS) and aligned `Ridge (α = 250)` CPCV OOS Sharpe (`0.5332`) directly with expanding walk-forward OOS Sharpe (`0.53`).
2. **Zero-Parameter Momentum + Inverse-Vol Outperforms Fitted ML:**
   - The zero-free-parameter `xs_mom_60d` + `dist_50dma > 0` + `1/atr_pct_14d` benchmark delivered higher Net Sharpe (`0.55` vs `0.53` at `1.5×` TCA), higher Profit Factor (`2.56` vs `2.29`), lower `Mkt-RF` beta (`0.748` vs `0.841`), and `6.38%` shallower Max Drawdown (`-31.15%` vs `-37.53%`) with **zero fitted parameters**.
3. **Recommended Reframing — Drawdown-Controlled Beta Overlay (Not a Carhart-Alpha Sleeve):**
   - A long-only, 25-ETF, 60-day tactical rotation strategy is structurally a **tactical beta & drawdown-control overlay**, not a Carhart-4-factor alpha generator (`DSR = 0.2153` against `N_trials = 44`).
   - **Next-step research options (before any future holdout test):**
     1. **Adopt the zero-parameter `XS Momentum + 50-DMA Gate + Inverse-Vol` rule** (or `1-model` Ridge without grid search) as a risk-managed beta overlay evaluated on **risk-adjusted drawdown reduction (`Calmar`, `MaxDD`, `Ulcer Index`, T-bill `RF` yield on cash)** rather than Carhart alpha.
     2. **Restrict feature selection / orthogonalize volatility (`atr_pct_14d`)** so linear regression cannot load on unconditional risk premia (`+0.02284` on `atr_pct_14d`) that inflate beta and crisis drawdowns.
     3. Keep `2025–2026` strictly **LOCKED** until a pre-registered hypothesis passes all gates cleanly with `PBO < 0.20` and honest cumulative `N_trials`.
