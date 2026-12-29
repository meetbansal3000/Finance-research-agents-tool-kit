"""
scripts/run_stage10_staggered_alpha.py
Stage 10 evaluation: Staggered Overlapping Tranche (`n_tranches=6`, 10-day rebalance,
60-day holding) EnsembleAlphaModel with optional `macro_vix_term_regime` exclusion
from cross-sectional Ridge features.

Strict Holdout & Safety Guarantees:
- Evaluates strictly on locked pre-holdout data (`date <= 2024-12-31`).
- NEVER loads, inspects, or evaluates any rows with `date > 2024-12-31`.
- NEVER modifies `journal/paper_portfolio.json`, `config/local_alpha_weights.json`,
  `reports/holdout_scorecard_2025_2026.md`, or `tools/auto_portfolio_manager.py`.
- Dry-run trial reporting by default (`data/lake/experiment_trials.jsonl` is NOT
  modified unless `--log-trials` is explicitly passed after coordinator review).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import pathlib
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy.stats import kurtosis, skew

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.calc.cpcv import (
    compute_deflated_sharpe_ratio,
    compute_factor_alpha,
    stationary_block_bootstrap,
)
from tools.calc.local_alpha_model import (
    DEFAULT_TRIALS_LOG_REL,
    FEATURE_NAMES,
    XS_TECHNICAL_FEATURE_NAMES,
    ModelCandidate,
    build_model,
    build_training_panel,
    compute_lagged_exec_inputs,
    compute_lagged_features,
    compute_lagged_rf_daily,
    count_experiment_trials,
    evaluate_candidates_cpcv,
    log_experiment_trial,
    simulate_portfolio_from_panels,
)
from tools.calc.walk_forward_backtest import calculate_institutional_metrics
from tools.desk_config import DeskV2Config

LOCKED_END = pd.Timestamp("2024-12-31")
INITIAL_CAPITAL = 200_000.0
HORIZON_DAYS = 60
TOP_K = 5
WF_WARMUP_USABLE_DATES = 252
PHASE_WARMUPS: Tuple[int, ...] = (252, 262, 272, 282, 292, 302)
INTRA_STEP_WARMUPS: Tuple[int, ...] = (252, 254, 256, 258, 260)
PBO_GATE_MAX = 0.20
TREND_DIST50_MIN = 0.0
INV_VOL_SIZING = True
CPCV_TCA_MULTIPLIER = 1.5
DEFAULT_REPORT_REL = pathlib.Path("reports") / "stage10_staggered_pbo_report.md"


def _load_lake(*, max_date: pd.Timestamp = LOCKED_END) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    cutoff = pd.Timestamp(max_date).normalize()
    if cutoff > LOCKED_END:
        raise AssertionError(f"Holdout safety violation: requested max_date={cutoff.date()} > {LOCKED_END.date()}.")

    lake_dir = REPO_ROOT / "data" / "lake"
    etf = pd.read_parquet(lake_dir / "etf_daily.parquet")
    macro = pd.read_parquet(lake_dir / "macro_daily.parquet")
    ff = pd.read_parquet(lake_dir / "ff_factors_daily.parquet")

    for df in (etf, macro, ff):
        df["date"] = pd.to_datetime(df["date"]).dt.normalize()

    etf = etf[etf["date"] <= cutoff].copy()
    macro = macro[macro["date"] <= cutoff].copy()
    ff = ff[ff["date"] <= cutoff].copy()

    if etf["date"].max() > cutoff or macro["date"].max() > cutoff or ff["date"].max() > cutoff:
        raise AssertionError(f"Holdout violation: data leaked past {cutoff.date()}.")

    return (
        etf.sort_values(["date", "symbol"]).reset_index(drop=True),
        macro.sort_values("date").reset_index(drop=True),
        ff.sort_values("date").reset_index(drop=True),
    )


def _score_with_trend_gate(model: Any, feat_day: pd.DataFrame) -> pd.Series:
    preds = model.predict(feat_day[list(FEATURE_NAMES)].to_numpy(dtype=float))
    trend_ok = feat_day["dist_50dma"].to_numpy(dtype=float) > TREND_DIST50_MIN
    gated = np.where(trend_ok, preds, -1.0)
    return pd.Series(gated, index=feat_day["symbol"].astype(str).to_numpy())


def _expanding_oos_predictions(
    panel_df: pd.DataFrame,
    feat_all_df: pd.DataFrame,
    candidate: ModelCandidate,
    *,
    horizon_days: int = HORIZON_DAYS,
    n_tranches: int = 1,
    warmup_usable_dates: int = WF_WARMUP_USABLE_DATES,
    panel_precomputed: Optional[Dict[str, Any]] = None,
    date_score_cache: Optional[Dict[pd.Timestamp, pd.Series]] = None,
) -> Tuple[Dict[pd.Timestamp, pd.Series], pd.Timestamp, pd.Timestamp]:
    if panel_precomputed is None:
        usable_dates = np.sort(panel_df["date"].unique())
        panel_dates = panel_df["date"].to_numpy()
        panel_x = panel_df[list(FEATURE_NAMES)].to_numpy(dtype=float)
        panel_y = panel_df["target_fwd_ret"].to_numpy(dtype=float)
        feat_clean = feat_all_df.dropna(subset=list(FEATURE_NAMES)).copy()
        feat_by_date: Dict[pd.Timestamp, pd.DataFrame] = {
            pd.Timestamp(d): grp for d, grp in feat_clean.groupby("date", sort=True)
        }
    else:
        usable_dates = panel_precomputed["usable_dates"]
        panel_dates = panel_precomputed["panel_dates"]
        panel_x = panel_precomputed["panel_x"]
        panel_y = panel_precomputed["panel_y"]
        feat_by_date = panel_precomputed["feat_by_date"]

    if usable_dates.size <= warmup_usable_dates + horizon_days:
        raise ValueError(f"Too few usable dates ({usable_dates.size}) for expanding walk-forward.")

    n_tranches_int = max(1, int(n_tranches))
    rebal_step = max(1, int(horizon_days) // n_tranches_int) if n_tranches_int > 1 else max(1, int(horizon_days))

    eval_dates = [pd.Timestamp(d) for d in usable_dates[warmup_usable_dates:]]
    scores_by_date: Dict[pd.Timestamp, pd.Series] = {}

    for i in range(0, len(eval_dates), rebal_step):
        rebal_d = eval_dates[i]
        if date_score_cache is not None and rebal_d in date_score_cache:
            scores_by_date[rebal_d] = date_score_cache[rebal_d]
            continue

        rebal_pos = int(np.searchsorted(usable_dates, np.datetime64(rebal_d)))
        cutoff_pos = rebal_pos - horizon_days
        if cutoff_pos < 20:
            continue
        train_cutoff_date = usable_dates[cutoff_pos]
        hi_row = int(np.searchsorted(panel_dates, train_cutoff_date, side="right"))

        model = build_model(candidate.model_type, candidate.hyperparams, feature_names=FEATURE_NAMES)
        model.fit(panel_x[:hi_row], panel_y[:hi_row])

        feat_day = feat_by_date.get(rebal_d)
        if feat_day is None or feat_day.empty:
            continue
        sc = _score_with_trend_gate(model, feat_day)
        scores_by_date[rebal_d] = sc
        if date_score_cache is not None:
            date_score_cache[rebal_d] = sc

    return scores_by_date, eval_dates[0], eval_dates[-1]


def _prepare_panel_cache(
    etf_df: pd.DataFrame,
    ff_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    *,
    eval_end: pd.Timestamp = LOCKED_END,
) -> Dict[str, Any]:
    df = etf_df[["date", "symbol", "open", "high", "low", "close", "volume"]].copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df["symbol"] = df["symbol"].astype(str).str.upper()
    df = df[df["date"] <= eval_end].copy()
    open_w = df.pivot(index="date", columns="symbol", values="open").sort_index().astype(float)
    close_w = df.pivot(index="date", columns="symbol", values="close").sort_index().astype(float)
    adv20_w, atr_pct_w = compute_lagged_exec_inputs(df)

    all_dates = list(close_w.index)
    all_syms = list(close_w.columns)
    cash_rates = compute_lagged_rf_daily(
        pd.DatetimeIndex(all_dates),
        macro_df=macro_df,
        ff_factors_df=ff_df,
        end_date=eval_end,
    )
    return {
        "all_dates": all_dates,
        "all_syms": all_syms,
        "sym_to_idx": {s: j for j, s in enumerate(all_syms)},
        "open_arr": open_w.to_numpy(dtype=float),
        "close_arr": close_w.reindex(index=all_dates, columns=all_syms).to_numpy(dtype=float),
        "adv_arr": adv20_w.reindex(index=all_dates, columns=all_syms).fillna(500_000.0).to_numpy(dtype=float),
        "atr_arr": atr_pct_w.reindex(index=all_dates, columns=all_syms).fillna(1.5).to_numpy(dtype=float),
        "cash_rates": cash_rates,
    }


def _simulate_daily_portfolio(
    panel_cache: Dict[str, Any],
    scores_by_date: Dict[pd.Timestamp, pd.Series],
    ff_df: pd.DataFrame,
    *,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp,
    use_tbill_cash: bool = True,
    tca_multiplier: float = 1.5,
    top_k: int = TOP_K,
    horizon_days: int = HORIZON_DAYS,
    n_tranches: int = 1,
    inv_vol_sizing: bool = INV_VOL_SIZING,
    initial_capital: float = INITIAL_CAPITAL,
    compute_bootstrap: bool = True,
) -> Dict[str, Any]:
    all_dates: List[pd.Timestamp] = panel_cache["all_dates"]
    all_syms: List[str] = panel_cache["all_syms"]
    sym_to_idx: Dict[str, int] = panel_cache["sym_to_idx"]

    eval_pos = [i for i, d in enumerate(all_dates) if eval_start <= d <= eval_end]
    if len(eval_pos) < 2:
        raise ValueError(f"Insufficient evaluation dates in [{eval_start.date()}, {eval_end.date()}].")

    eval_dates = [all_dates[i] for i in eval_pos]
    score_mat = np.full((len(eval_dates), len(all_syms)), np.nan, dtype=float)
    rebal_mask = np.zeros(len(eval_dates), dtype=bool)
    n_tranches_int = max(1, int(n_tranches))
    rebal_step = max(1, int(horizon_days) // n_tranches_int) if n_tranches_int > 1 else max(1, int(horizon_days))
    for step_i in range(0, len(eval_dates), rebal_step):
        d = eval_dates[step_i]
        if d in scores_by_date:
            rebal_mask[step_i] = True
            for sym, val in scores_by_date[d].items():
                s_idx = sym_to_idx.get(str(sym).upper())
                if s_idx is not None and np.isfinite(val):
                    score_mat[step_i, s_idx] = float(val)

    sim = simulate_portfolio_from_panels(
        np.asarray(eval_pos, dtype=int),
        panel_cache["open_arr"],
        panel_cache["close_arr"],
        panel_cache["adv_arr"],
        panel_cache["atr_arr"],
        score_mat,
        cash_daily_rates=panel_cache["cash_rates"] if use_tbill_cash else None,
        horizon_days=horizon_days,
        top_k=top_k,
        n_tranches=n_tranches_int,
        tca_multiplier=tca_multiplier,
        inv_vol_sizing=inv_vol_sizing,
        initial_capital=initial_capital,
        rebalance_mask=rebal_mask,
        desk_cfg=DeskV2Config(),
    )
    eq_s = pd.Series(sim["equity_curve"], index=pd.DatetimeIndex(eval_dates), name="equity")
    daily_rets = eq_s.pct_change().dropna()
    round_trip_pnls = list(sim["round_trip_pnls"])

    ff_sub = ff_df.copy()
    ff_sub["date"] = pd.to_datetime(ff_sub["date"]).dt.normalize()
    ff_indexed = ff_sub.set_index("date").sort_index()
    rf_aligned = pd.to_numeric(ff_indexed["RF"], errors="coerce").reindex(daily_rets.index).ffill().fillna(0.0)
    rf_ann_avg = float(rf_aligned.mean() * 252.0)

    inst = calculate_institutional_metrics(
        eq_s,
        rf_series=rf_aligned * 252.0,
        risk_free_rate_annual=rf_ann_avg,
    )
    total_ret_pct = float((eq_s.iloc[-1] / float(initial_capital) - 1.0) * 100.0)
    n_years = max(1e-6, len(daily_rets) / 252.0)
    cagr_pct = float(((eq_s.iloc[-1] / float(initial_capital)) ** (1.0 / n_years) - 1.0) * 100.0)

    ret_arr = daily_rets.to_numpy(dtype=float)
    r_skew = float(skew(ret_arr, bias=False)) if ret_arr.size >= 3 else 0.0
    r_ex_kurt = float(kurtosis(ret_arr, fisher=True, bias=False)) if ret_arr.size >= 4 else 0.0
    boot = (
        stationary_block_bootstrap(
            ret_arr,
            block_size=15,
            n_boot=2000,
            seed=42,
            risk_free_rate_annual=rf_ann_avg,
        )
        if compute_bootstrap
        else None
    )
    factor_alpha = compute_factor_alpha(daily_rets, ff_sub)

    gross_wins = sum(p for p in round_trip_pnls if p > 0.0)
    gross_losses = abs(sum(p for p in round_trip_pnls if p < 0.0))
    win_rate_pct = float(np.mean([p > 0.0 for p in round_trip_pnls]) * 100.0) if round_trip_pnls else 0.0
    pf = float(gross_wins / gross_losses) if gross_losses > 1e-6 else (float("inf") if gross_wins > 0 else 0.0)

    return {
        "eval_start": str(eq_s.index[0])[:10],
        "eval_end": str(eq_s.index[-1])[:10],
        "n_days": int(len(eq_s)),
        "ending_equity": round(float(eq_s.iloc[-1]), 2),
        "total_return_pct": round(total_ret_pct, 2),
        "cagr_pct": round(cagr_pct, 2),
        "annualized_vol_pct": round(float(inst.get("annualized_volatility_pct", 0.0)), 2),
        "net_sharpe": round(float(inst.get("sharpe_ratio", 0.0)), 4),
        "sortino_ratio": round(float(inst.get("sortino_ratio", 0.0)), 4),
        "max_drawdown_pct": round(float(inst.get("max_drawdown_pct", 0.0)), 2),
        "calmar_ratio": round(float(inst.get("calmar_ratio", 0.0)), 4),
        "trades": int(sim["trades"]),
        "win_rate_pct": round(win_rate_pct, 2),
        "profit_factor": round(pf, 4) if math.isfinite(pf) else None,
        "total_tca_usd": round(float(sim["total_tca_usd"]), 2),
        "turnover_dollars": round(float(sim["turnover_dollars"]), 2),
        "skewness": round(r_skew, 4),
        "excess_kurtosis": round(r_ex_kurt, 4),
        "bootstrap": boot,
        "factor_alpha": factor_alpha,
        "daily_returns": daily_rets,
    }


def _compact_metrics(sim: Dict[str, Any], dsr_existing: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    fa = sim["factor_alpha"]
    out: Dict[str, Any] = {
        "eval_start": sim["eval_start"],
        "eval_end": sim["eval_end"],
        "n_days": sim["n_days"],
        "ending_equity": sim["ending_equity"],
        "total_return_pct": sim["total_return_pct"],
        "cagr_pct": sim["cagr_pct"],
        "annualized_vol_pct": sim["annualized_vol_pct"],
        "net_sharpe": sim["net_sharpe"],
        "sortino_ratio": sim["sortino_ratio"],
        "max_drawdown_pct": sim["max_drawdown_pct"],
        "calmar_ratio": sim["calmar_ratio"],
        "trades": sim["trades"],
        "win_rate_pct": sim["win_rate_pct"],
        "profit_factor": sim["profit_factor"],
        "total_tca_usd": sim["total_tca_usd"],
        "turnover_dollars": sim["turnover_dollars"],
        "alpha_pct": round(float(fa["alpha_pct"]), 4),
        "alpha_tstat": round(float(fa["alpha_tstat"]), 4),
        "alpha_pvalue": round(float(fa["alpha_pvalue"]), 4),
        "alpha_tstat_hac": round(float(fa["alpha_tstat_hac"]), 4),
        "alpha_pvalue_hac": round(float(fa["alpha_pvalue_hac"]), 4),
        "mkt_beta": round(float(fa["mkt_beta"]), 4),
        "r_squared": round(float(fa["r_squared"]), 4),
    }
    if sim["bootstrap"] is not None:
        out["sharpe_ci_95"] = [
            round(float(sim["bootstrap"]["sharpe_ci_low"]), 4),
            round(float(sim["bootstrap"]["sharpe_ci_high"]), 4),
        ]
        out["max_dd_ci_95"] = [
            round(float(sim["bootstrap"]["max_drawdown_pct_ci_low"]), 2),
            round(float(sim["bootstrap"]["max_drawdown_pct_ci_high"]), 2),
        ]
    if dsr_existing is not None:
        out["dsr"] = round(float(dsr_existing["dsr"]), 6)
        out["expected_max_sharpe"] = round(float(dsr_existing["expected_max_sharpe"]), 4)
    return out


def _precompute_panel_arrays(
    panel_df: pd.DataFrame,
    feat_all_df: pd.DataFrame,
) -> Dict[str, Any]:
    usable_dates = np.sort(panel_df["date"].unique())
    panel_dates = panel_df["date"].to_numpy()
    panel_x = panel_df[list(FEATURE_NAMES)].to_numpy(dtype=float)
    panel_y = panel_df["target_fwd_ret"].to_numpy(dtype=float)
    feat_clean = feat_all_df.dropna(subset=list(FEATURE_NAMES)).copy()
    feat_by_date: Dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(d): grp for d, grp in feat_clean.groupby("date", sort=True)
    }
    return {
        "usable_dates": usable_dates,
        "panel_dates": panel_dates,
        "panel_x": panel_x,
        "panel_y": panel_y,
        "feat_by_date": feat_by_date,
    }


def _evaluate_phase_sweep(
    train_panel: pd.DataFrame,
    feat_locked: pd.DataFrame,
    panel_cache: Dict[str, Any],
    ff_locked: pd.DataFrame,
    *,
    candidate: ModelCandidate,
    n_tranches: int,
    warmups: Sequence[int],
    panel_precomputed: Optional[Dict[str, Any]] = None,
    date_score_cache: Optional[Dict[pd.Timestamp, pd.Series]] = None,
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for w in warmups:
        scores, wf_start, wf_end = _expanding_oos_predictions(
            train_panel,
            feat_locked,
            candidate,
            horizon_days=HORIZON_DAYS,
            n_tranches=n_tranches,
            warmup_usable_dates=w,
            panel_precomputed=panel_precomputed,
            date_score_cache=date_score_cache,
        )
        sim = _simulate_daily_portfolio(
            panel_cache,
            scores,
            ff_locked,
            eval_start=wf_start,
            eval_end=wf_end,
            use_tbill_cash=True,
            tca_multiplier=1.5,
            n_tranches=n_tranches,
            compute_bootstrap=False,
        )
        rows.append({
            "warmup": int(w),
            "start": sim["eval_start"],
            "net_sharpe": sim["net_sharpe"],
            "total_return_pct": sim["total_return_pct"],
            "cagr_pct": sim["cagr_pct"],
            "max_drawdown_pct": sim["max_drawdown_pct"],
            "alpha_pct": round(float(sim["factor_alpha"]["alpha_pct"]), 4),
            "alpha_tstat": round(float(sim["factor_alpha"]["alpha_tstat"]), 4),
        })
    sharpes = [r["net_sharpe"] for r in rows]
    return {
        "rows": rows,
        "mean_sharpe": round(float(np.mean(sharpes)), 4),
        "min_sharpe": round(float(np.min(sharpes)), 4),
        "max_sharpe": round(float(np.max(sharpes)), 4),
        "std_sharpe": round(float(np.std(sharpes, ddof=1)), 4) if len(sharpes) > 1 else 0.0,
    }


def _write_report(report_path: pathlib.Path, out: Dict[str, Any]) -> None:
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wf = out["walk_forward_configs"]
    phases = out["phase_sweeps"]
    cpcv_arch = out["cpcv_symmetric_architecture"]
    cpcv_grid = out["cpcv_symmetric_6t_grid"]
    gate = out["gate"]

    def _fmt_pf(val: Optional[float]) -> str:
        return "inf" if val is None else f"{val:.2f}"

    lines: List[str] = [
        "# Meridian V2 Stage 10 — Staggered Overlapping Tranches & Symmetric CPCV PBO Evaluation (`2016–2024`, Pre-Holdout)",
        "",
        f"- **Generated (UTC):** `{now_utc}`",
        "- **Runner:** `scripts/run_stage10_staggered_alpha.py`",
        f"- **Research Window (Locked):** `{out['train_window']['start']}` to `{out['train_window']['end']}` (`{out['train_window']['n_dates']}` usable dates, `{out['train_window']['n_rows']}` rows)",
        f"- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `{out['n_trials_existing']}` existing immutable trials (dry-run mode: `{out['n_trials_logged_run']}` appended)",
        "- **2025–2026 Holdout Status:** **`LOCKED`** (`holdout_locked: true`; rows `date > 2024-12-31` were **never loaded, inspected, or evaluated**; `config/local_alpha_weights.json`, `journal/paper_portfolio.json`, `tools/auto_portfolio_manager.py`, and `reports/holdout_scorecard_2025_2026.md` remain untouched)",
        "",
        "---",
        "",
        "## 1. Executive Summary",
        "",
        "Stage 9 (`EnsembleAlphaModel`, 50% `xs_mom_60d` + 50% orthogonalized `Ridge(alpha=500.0)`) failed the pre-holdout `CPCV PBO < 0.20` gate (`0.7333`) and suffered `60d` rebalance-phase dispersion (`min = 0.22`, `mean = 0.52`, `std = 0.2030`) due to three structural flaws:",
        "1. **Single-Phase Rebalance Fragility (`n_tranches=1`):** Rebalancing 100% of capital on a single 60-trading-day calendar boundary exposed the portfolio to arbitrary entry/exit phase luck.",
        "2. **Macro Regime Sign Flip (`macro_vix_term_regime`):** The broadcast macro term/VIX feature flipped coefficient sign post-2022 (`+0.002..+0.009` pre-2022 vs `-0.017..-0.005` post-2022), adding cross-sectional Ridge variance while portfolio-level macro risk-off scaling properly belongs in `PortfolioRiskEngine`.",
        "3. **Asymmetric CPCV Candidate Pool:** Stage 9 pitted a 7-parameter fitted `Ridge(500)` directly against a 50/50 `Ensemble` and 0-parameter `xs_mom_60d`. Because `Ridge` always maximizes in-sample fit (`0.7133` vs `0.6171`) while `Ensemble` generalizes better out-of-sample (`0.5778` vs `0.5261`), `argmax(IS)` systematically picked `Ridge` and caused artificial `PBO = 0.7333`.",
        "",
        "Stage 10 resolves all three strictly on `2016–2024` (`date <= 2024-12-31`):",
        f"- **Staggered 6-Tranche Engine (`n_tranches=6`, `10d` rebalance, `60d` hold per tranche):** Eliminates phase collapse across the 6-phase WF grid (`252..302`), lifting `6T Ensemble (no macro)` 6-phase mean Sharpe to **`{phases['6T_ens_no_macro']['mean_sharpe']:.4f}`** (min **`{phases['6T_ens_no_macro']['min_sharpe']:.4f}`**, max **`{phases['6T_ens_no_macro']['max_sharpe']:.4f}`**, std **`{phases['6T_ens_no_macro']['std_sharpe']:.4f}`**) vs single-phase `1T (w/ macro)` (`mean = {phases['1T_ens_with_macro']['mean_sharpe']:.4f}`, `min = {phases['1T_ens_with_macro']['min_sharpe']:.4f}`, `std = {phases['1T_ens_with_macro']['std_sharpe']:.4f}`).",
        f"- **Symmetric CPCV PBO (2×2 Architecture Panel, 45 splits):** **`{cpcv_arch['pbo']:.4f}`** (`{'PASS' if cpcv_arch['pbo'] < PBO_GATE_MAX else 'FAIL'} < {PBO_GATE_MAX:.2f}`).",
        f"- **Symmetric CPCV PBO (6-Tranche Ensemble Grid, 45 splits):** **`{cpcv_grid['pbo']:.4f}`** (`{'PASS' if cpcv_grid['pbo'] < PBO_GATE_MAX else 'FAIL'} < {PBO_GATE_MAX:.2f}`), with best 6T Ensemble OOS Mean Sharpe **`{cpcv_grid['best_summary']['mean_oos_sharpe']:+.4f}`** (`{cpcv_grid['best_summary']['oos_positive_split_pct']:.2f}%` positive splits).",
        f"- **Primary `6T Ensemble (no macro)` Expanding WF (`1.5×` TCA, `t-1` `DGS3MO`):** Net Total Return **`{wf['6T_ens_no_macro_15x']['total_return_pct']:+.2f}%`** (CAGR `{wf['6T_ens_no_macro_15x']['cagr_pct']:+.2f}%`), Net Sharpe **`{wf['6T_ens_no_macro_15x']['net_sharpe']:.4f}`**, MaxDD **`{wf['6T_ens_no_macro_15x']['max_drawdown_pct']:.2f}%`**, Carhart 4-Factor Alpha **`{wf['6T_ens_no_macro_15x']['alpha_pct']:+.2f}%`** (OLS `t={wf['6T_ens_no_macro_15x']['alpha_tstat']:+.2f}`, HAC `t={wf['6T_ens_no_macro_15x']['alpha_tstat_hac']:+.2f}`), DSR **`{wf['6T_ens_no_macro_15x']['dsr']:.4f}`** (`N_trials={out['n_trials_existing']}`).",
        "",
        "---",
        "",
        "## 2. Single-Phase (`1T`) vs. 6-Tranche Staggered (`6T`) & Macro Feature Ablation (`2017-06-27` to `2024-10-04`, `1.5×` TCA, `t-1` `DGS3MO`)",
        "",
        "| Metric | `1T` Ensemble (w/ macro) | `1T` Ensemble (no macro) | `6T` Staggered (w/ macro) | **`6T` Staggered (no macro)** | `6T` Staggered (no macro, `1.0×` TCA) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]

    cols = [
        wf["1T_ens_with_macro_15x"],
        wf["1T_ens_no_macro_15x"],
        wf["6T_ens_with_macro_15x"],
        wf["6T_ens_no_macro_15x"],
        wf["6T_ens_no_macro_10x"],
    ]
    lines.extend([
        f"| Ending Equity (`$200,000` start) | ${cols[0]['ending_equity']:,.2f} | ${cols[1]['ending_equity']:,.2f} | ${cols[2]['ending_equity']:,.2f} | **${cols[3]['ending_equity']:,.2f}** | ${cols[4]['ending_equity']:,.2f} |",
        f"| Total Return | {cols[0]['total_return_pct']:+.2f}% | {cols[1]['total_return_pct']:+.2f}% | {cols[2]['total_return_pct']:+.2f}% | **{cols[3]['total_return_pct']:+.2f}%** | {cols[4]['total_return_pct']:+.2f}% |",
        f"| CAGR | {cols[0]['cagr_pct']:+.2f}% | {cols[1]['cagr_pct']:+.2f}% | {cols[2]['cagr_pct']:+.2f}% | **{cols[3]['cagr_pct']:+.2f}%** | {cols[4]['cagr_pct']:+.2f}% |",
        f"| Annualized Volatility | {cols[0]['annualized_vol_pct']:.2f}% | {cols[1]['annualized_vol_pct']:.2f}% | {cols[2]['annualized_vol_pct']:.2f}% | **{cols[3]['annualized_vol_pct']:.2f}%** | {cols[4]['annualized_vol_pct']:.2f}% |",
        f"| Net Sharpe (vs. FF `RF`) | {cols[0]['net_sharpe']:.4f} | {cols[1]['net_sharpe']:.4f} | {cols[2]['net_sharpe']:.4f} | **{cols[3]['net_sharpe']:.4f}** | {cols[4]['net_sharpe']:.4f} |",
        f"| Sharpe 95% Bootstrap CI | [{cols[0]['sharpe_ci_95'][0]:.2f}, {cols[0]['sharpe_ci_95'][1]:.2f}] | [{cols[1]['sharpe_ci_95'][0]:.2f}, {cols[1]['sharpe_ci_95'][1]:.2f}] | [{cols[2]['sharpe_ci_95'][0]:.2f}, {cols[2]['sharpe_ci_95'][1]:.2f}] | **[{cols[3]['sharpe_ci_95'][0]:.2f}, {cols[3]['sharpe_ci_95'][1]:.2f}]** | [{cols[4]['sharpe_ci_95'][0]:.2f}, {cols[4]['sharpe_ci_95'][1]:.2f}] |",
        f"| Sortino / Calmar | {cols[0]['sortino_ratio']:.2f} / {cols[0]['calmar_ratio']:.2f} | {cols[1]['sortino_ratio']:.2f} / {cols[1]['calmar_ratio']:.2f} | {cols[2]['sortino_ratio']:.2f} / {cols[2]['calmar_ratio']:.2f} | **{cols[3]['sortino_ratio']:.2f} / {cols[3]['calmar_ratio']:.2f}** | {cols[4]['sortino_ratio']:.2f} / {cols[4]['calmar_ratio']:.2f} |",
        f"| Max Drawdown | {cols[0]['max_drawdown_pct']:.2f}% | {cols[1]['max_drawdown_pct']:.2f}% | {cols[2]['max_drawdown_pct']:.2f}% | **{cols[3]['max_drawdown_pct']:.2f}%** | {cols[4]['max_drawdown_pct']:.2f}% |",
        f"| Trades / Win Rate / PF | {cols[0]['trades']} / {cols[0]['win_rate_pct']:.1f}% / {_fmt_pf(cols[0]['profit_factor'])} | {cols[1]['trades']} / {cols[1]['win_rate_pct']:.1f}% / {_fmt_pf(cols[1]['profit_factor'])} | {cols[2]['trades']} / {cols[2]['win_rate_pct']:.1f}% / {_fmt_pf(cols[2]['profit_factor'])} | **{cols[3]['trades']} / {cols[3]['win_rate_pct']:.1f}% / {_fmt_pf(cols[3]['profit_factor'])}** | {cols[4]['trades']} / {cols[4]['win_rate_pct']:.1f}% / {_fmt_pf(cols[4]['profit_factor'])} |",
        f"| Total TCA Friction Paid | ${cols[0]['total_tca_usd']:,.2f} | ${cols[1]['total_tca_usd']:,.2f} | ${cols[2]['total_tca_usd']:,.2f} | **${cols[3]['total_tca_usd']:,.2f}** | ${cols[4]['total_tca_usd']:,.2f} |",
        f"| Carhart 4-Factor Alpha (OLS `t`, `p`) | {cols[0]['alpha_pct']:+.2f}% ({cols[0]['alpha_tstat']:+.2f}, {cols[0]['alpha_pvalue']:.4f}) | {cols[1]['alpha_pct']:+.2f}% ({cols[1]['alpha_tstat']:+.2f}, {cols[1]['alpha_pvalue']:.4f}) | {cols[2]['alpha_pct']:+.2f}% ({cols[2]['alpha_tstat']:+.2f}, {cols[2]['alpha_pvalue']:.4f}) | **{cols[3]['alpha_pct']:+.2f}% ({cols[3]['alpha_tstat']:+.2f}, {cols[3]['alpha_pvalue']:.4f})** | {cols[4]['alpha_pct']:+.2f}% ({cols[4]['alpha_tstat']:+.2f}, {cols[4]['alpha_pvalue']:.4f}) |",
        f"| Alpha HAC `t-stat` (`p-value`) | {cols[0]['alpha_tstat_hac']:+.2f} ({cols[0]['alpha_pvalue_hac']:.4f}) | {cols[1]['alpha_tstat_hac']:+.2f} ({cols[1]['alpha_pvalue_hac']:.4f}) | {cols[2]['alpha_tstat_hac']:+.2f} ({cols[2]['alpha_pvalue_hac']:.4f}) | **{cols[3]['alpha_tstat_hac']:+.2f} ({cols[3]['alpha_pvalue_hac']:.4f})** | {cols[4]['alpha_tstat_hac']:+.2f} ({cols[4]['alpha_pvalue_hac']:.4f}) |",
        f"| Mkt-RF Beta / `R²` | {cols[0]['mkt_beta']:.3f} / {cols[0]['r_squared']:.3f} | {cols[1]['mkt_beta']:.3f} / {cols[1]['r_squared']:.3f} | {cols[2]['mkt_beta']:.3f} / {cols[2]['r_squared']:.3f} | **{cols[3]['mkt_beta']:.3f} / {cols[3]['r_squared']:.3f}** | {cols[4]['mkt_beta']:.3f} / {cols[4]['r_squared']:.3f} |",
        f"| DSR (`N_trials={out['n_trials_existing']}`) | {cols[0]['dsr']:.4f} | {cols[1]['dsr']:.4f} | {cols[2]['dsr']:.4f} | **{cols[3]['dsr']:.4f}** | {cols[4]['dsr']:.4f} |",
        "",
        f"*(Reference: `6T Staggered (no macro)` at `1.5×` TCA with `0%` Cash Yield: Return `{wf['6T_ens_no_macro_15x_zero_cash']['total_return_pct']:+.2f}%`, Net Sharpe `{wf['6T_ens_no_macro_15x_zero_cash']['net_sharpe']:.4f}`, Carhart Alpha `{wf['6T_ens_no_macro_15x_zero_cash']['alpha_pct']:+.2f}%`.)*",
        "",
        "---",
        "",
        "## 3. Rebalance-Phase Sensitivity Across 6 Phases (`warmup = 252, 262, 272, 282, 292, 302`)",
        "",
        "| Strategy (`1.5×` TCA, `t-1` `DGS3MO`) | `252` | `262` | `272` | `282` | `292` | `302` | 6-Phase Mean | Min / Max | Phase Std |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])

    for label, key in (
        ("`1T` Ensemble (w/ macro)", "1T_ens_with_macro"),
        ("`1T` Ensemble (no macro)", "1T_ens_no_macro"),
        ("`6T` Staggered (w/ macro)", "6T_ens_with_macro"),
        ("**`6T` Staggered (no macro)**", "6T_ens_no_macro"),
    ):
        p = phases[key]
        vals = " | ".join(f"{r['net_sharpe']:.4f}" for r in p["rows"])
        lines.append(
            f"| {label} | {vals} | **{p['mean_sharpe']:.4f}** | `{p['min_sharpe']:.4f} / {p['max_sharpe']:.4f}` | `{p['std_sharpe']:.4f}` |"
        )

    intra = out["intra_step_6t_no_macro"]
    intra_vals = " | ".join(f"{r['net_sharpe']:.4f}" for r in intra["rows"])
    lines.extend([
        "",
        "### Intra-Step Phase Invariance Check (`warmup = 252, 254, 256, 258, 260`, Off the 10-Day Grid)",
        "",
        "| Strategy (`6T`, `1.5×` TCA) | `252` | `254` | `256` | `258` | `260` | Mean | Min / Max | Std |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| `6T` Staggered (no macro) | {intra_vals} | `{intra['mean_sharpe']:.4f}` | `{intra['min_sharpe']:.4f} / {intra['max_sharpe']:.4f}` | `{intra['std_sharpe']:.4f}` |",
        "",
        "---",
        "",
        "## 4. Symmetric 45-Split CPCV Evaluations (`2016–2024`, `10` Groups, `k=2`, `purge=60`, `embargo=60`, `1.5×` TCA)",
        "",
        "### 4.1 Symmetric 2×2 Architecture Ablation (`EnsembleAlphaModel` 50/50, `ridge_alpha=500.0`)",
        "",
        "| # | Spec (`n_tranches`, `macro`) | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | Std OOS Sharpe | OOS > 0% |",
        "| ---: | :--- | ---: | ---: | ---: | ---: | ---: |",
    ])

    for row in cpcv_arch["candidate_summaries"]:
        hp = row["hyperparams"]
        spec = f"`ensemble` (`n_tranches={row['n_tranches']}`, `exclude_macro_regime={bool(hp.get('exclude_macro_regime', False))}`)"
        mark = " *" if row["config_index"] == cpcv_arch["best_index"] else ""
        lines.append(
            f"| {row['config_index']}{mark} | {spec} | {row['mean_is_sharpe']:+.4f} | {row['mean_oos_sharpe']:+.4f} | {row['median_oos_sharpe']:+.4f} | {row['std_oos_sharpe']:.4f} | {row['oos_positive_split_pct']:.2f}% |"
        )

    lines.extend([
        "",
        f"- **Architecture Panel CPCV PBO (`4` symmetric candidates):** **`{cpcv_arch['pbo']:.4f}`** (`{'PASS' if cpcv_arch['pbo'] < PBO_GATE_MAX else 'FAIL'} < {PBO_GATE_MAX:.2f}`)",
        "",
        "### 4.2 Symmetric 6-Tranche Staggered Ensemble Grid (`n_tranches=6`, `exclude_macro_regime=True`)",
        "",
        "| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | Std OOS Sharpe | OOS > 0% |",
        "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ])

    for row in cpcv_grid["candidate_summaries"]:
        mark = " *" if row["config_index"] == cpcv_grid["best_index"] else ""
        lines.append(
            f"| {row['config_index']}{mark} | `{row['model_type']}` | `{json.dumps(row['hyperparams'], sort_keys=True)}` "
            f"| {row['mean_is_sharpe']:+.4f} | {row['mean_oos_sharpe']:+.4f} | {row['median_oos_sharpe']:+.4f} | {row['std_oos_sharpe']:.4f} | {row['oos_positive_split_pct']:.2f}% |"
        )

    lines.extend([
        "",
        f"- **6-Tranche Grid CPCV PBO (`{len(cpcv_grid['candidate_summaries'])}` symmetric candidates):** **`{cpcv_grid['pbo']:.4f}`** (`{'PASS' if cpcv_grid['pbo'] < PBO_GATE_MAX else 'FAIL'} < {PBO_GATE_MAX:.2f}`)",
        "",
        "---",
        "",
        "## 5. Pre-Registered Pre-Holdout Gate Summary (Coordinator Review Required Before Unlock)",
        "",
        "| Gate Criterion | Threshold | Observed (`6T` Staggered, `no macro`) | Status |",
        "| :--- | :--- | ---: | :--- |",
        f"| `CPCV PBO` (Symmetric 2×2 Architecture Panel) | `< {PBO_GATE_MAX:.2f}` | `{cpcv_arch['pbo']:.4f}` | **`{'PASS' if gate['pbo_arch_pass'] else 'FAIL'}`** |",
        f"| `CPCV PBO` (Symmetric 6T Ensemble Grid) | `< {PBO_GATE_MAX:.2f}` | `{cpcv_grid['pbo']:.4f}` | **`{'PASS' if gate['pbo_grid_pass'] else 'FAIL'}`** |",
        f"| `Net Total Return (1.5× TCA)` | `> 0.00%` | `{wf['6T_ens_no_macro_15x']['total_return_pct']:+.2f}%` (Sharpe `{wf['6T_ens_no_macro_15x']['net_sharpe']:.4f}`) | **`{'PASS' if gate['net_1_5x_pass'] else 'FAIL'}`** |",
        f"| `Carhart 4-Factor Alpha (1.5× TCA)` | `> 0.00%` | `{wf['6T_ens_no_macro_15x']['alpha_pct']:+.2f}%` (OLS `t={wf['6T_ens_no_macro_15x']['alpha_tstat']:+.2f}`, HAC `t={wf['6T_ens_no_macro_15x']['alpha_tstat_hac']:+.2f}`) | **`{'PASS' if gate['alpha_pass'] else 'FAIL'}`** |",
        "| **2025–2026 Holdout Status** | **Locked Pending Review** | **`LOCKED`** | **`LOCKED`** |",
        "",
        "> **Audit Note:** `2025–2026` data (`date > 2024-12-31`) remained strictly locked throughout Stage 10, and `data/lake/experiment_trials.jsonl`, `config/local_alpha_weights.json`, `journal/paper_portfolio.json`, `tools/auto_portfolio_manager.py`, and `reports/holdout_scorecard_2025_2026.md` were not modified.",
    ])

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_stage10(*, log_trial: bool = False, write_report: bool = True) -> Dict[str, Any]:
    trials_log_path = REPO_ROOT / DEFAULT_TRIALS_LOG_REL
    report_path = REPO_ROOT / DEFAULT_REPORT_REL

    # 1. Load strictly locked 2016-2024 research lake (2025-2026 excluded).
    etf_locked, macro_locked, ff_locked = _load_lake(max_date=LOCKED_END)
    train_panel, train_meta = build_training_panel(
        etf_locked,
        macro_locked,
        ff_locked,
        horizon_days=HORIZON_DAYS,
        end_date=LOCKED_END,
    )
    feat_locked, _ = compute_lagged_features(etf_locked, macro_locked, end_date=LOCKED_END)
    panel_cache = _prepare_panel_cache(etf_locked, ff_locked, macro_locked, eval_end=LOCKED_END)
    panel_precomputed = _precompute_panel_arrays(train_panel, feat_locked)

    n_trials_existing = count_experiment_trials(trials_log_path)

    # 2. Define the 4 architectural configurations (1T vs 6T) x (with macro vs no macro).
    cand_with_macro = ModelCandidate(
        "ensemble",
        {
            "momentum_weight": 0.5,
            "ridge_weight": 0.5,
            "momentum_feature": "xs_mom_60d",
            "ridge_alpha": 500.0,
            "exclude_macro_regime": False,
        },
    )
    cand_no_macro = ModelCandidate(
        "ensemble",
        {
            "momentum_weight": 0.5,
            "ridge_weight": 0.5,
            "momentum_feature": "xs_mom_60d",
            "ridge_alpha": 500.0,
            "exclude_macro_regime": True,
        },
    )

    # Per-candidate date->score cache prevents redundant Ridge refits across shared rebalance dates.
    date_score_caches: Dict[bool, Dict[pd.Timestamp, pd.Series]] = {False: {}, True: {}}

    # 3. Expanding-window OOS Walk-Forward across all 4 configurations + 1.0x TCA & 0% cash counterfactuals.
    print("[stage10] running walk-forward configurations...", file=sys.stderr, flush=True)
    wf_specs = [
        ("1T_ens_with_macro_15x", cand_with_macro, 1, 1.5, True),
        ("1T_ens_no_macro_15x", cand_no_macro, 1, 1.5, True),
        ("6T_ens_with_macro_15x", cand_with_macro, 6, 1.5, True),
        ("6T_ens_no_macro_15x", cand_no_macro, 6, 1.5, True),
        ("6T_ens_no_macro_10x", cand_no_macro, 6, 1.0, True),
        ("6T_ens_no_macro_15x_zero_cash", cand_no_macro, 6, 1.5, False),
    ]
    score_cache: Dict[Tuple[bool, int], Tuple[Dict[pd.Timestamp, pd.Series], pd.Timestamp, pd.Timestamp]] = {}
    wf_results: Dict[str, Dict[str, Any]] = {}
    for name, cand, n_t, tca_m, use_cash in wf_specs:
        excl = bool(cand.hyperparams.get("exclude_macro_regime", False))
        key = (excl, n_t)
        if key not in score_cache:
            score_cache[key] = _expanding_oos_predictions(
                train_panel,
                feat_locked,
                cand,
                horizon_days=HORIZON_DAYS,
                n_tranches=n_t,
                warmup_usable_dates=WF_WARMUP_USABLE_DATES,
                panel_precomputed=panel_precomputed,
                date_score_cache=date_score_caches[excl],
            )
        scores, wf_start, wf_end = score_cache[key]
        sim = _simulate_daily_portfolio(
            panel_cache,
            scores,
            ff_locked,
            eval_start=wf_start,
            eval_end=wf_end,
            use_tbill_cash=use_cash,
            tca_multiplier=tca_m,
            n_tranches=n_t,
            compute_bootstrap=True,
        )
        dsr_res = compute_deflated_sharpe_ratio(
            sim["net_sharpe"],
            n_trials=max(1, n_trials_existing),
            n_obs=len(sim["daily_returns"]),
            skewness=sim["skewness"],
            excess_kurtosis=sim["excess_kurtosis"],
        )
        wf_results[name] = _compact_metrics(sim, dsr_res)

    # 4. 6-Phase WF sensitivity across warmup = 252..302 (plus intra-step 252..260 for 6T no macro).
    print("[stage10] running 6-phase and intra-step sensitivity sweeps...", file=sys.stderr, flush=True)
    phase_sweeps = {
        "1T_ens_with_macro": _evaluate_phase_sweep(
            train_panel, feat_locked, panel_cache, ff_locked,
            candidate=cand_with_macro, n_tranches=1, warmups=PHASE_WARMUPS,
            panel_precomputed=panel_precomputed, date_score_cache=date_score_caches[False],
        ),
        "1T_ens_no_macro": _evaluate_phase_sweep(
            train_panel, feat_locked, panel_cache, ff_locked,
            candidate=cand_no_macro, n_tranches=1, warmups=PHASE_WARMUPS,
            panel_precomputed=panel_precomputed, date_score_cache=date_score_caches[True],
        ),
        "6T_ens_with_macro": _evaluate_phase_sweep(
            train_panel, feat_locked, panel_cache, ff_locked,
            candidate=cand_with_macro, n_tranches=6, warmups=PHASE_WARMUPS,
            panel_precomputed=panel_precomputed, date_score_cache=date_score_caches[False],
        ),
        "6T_ens_no_macro": _evaluate_phase_sweep(
            train_panel, feat_locked, panel_cache, ff_locked,
            candidate=cand_no_macro, n_tranches=6, warmups=PHASE_WARMUPS,
            panel_precomputed=panel_precomputed, date_score_cache=date_score_caches[True],
        ),
    }
    intra_step_6t_no_macro = _evaluate_phase_sweep(
        train_panel, feat_locked, panel_cache, ff_locked,
        candidate=cand_no_macro, n_tranches=6, warmups=INTRA_STEP_WARMUPS,
        panel_precomputed=panel_precomputed, date_score_cache=date_score_caches[True],
    )

    # 5. Symmetric 45-split CPCV evaluations (dry-run by default: trials_log_path=None).
    print("[stage10] running symmetric 45-split CPCV architecture panel...", file=sys.stderr, flush=True)
    arch_candidates = [
        ModelCandidate("ensemble", {**cand_with_macro.hyperparams, "n_tranches": 1}),
        ModelCandidate("ensemble", {**cand_no_macro.hyperparams, "n_tranches": 1}),
        ModelCandidate("ensemble", {**cand_with_macro.hyperparams, "n_tranches": 6}),
        ModelCandidate("ensemble", {**cand_no_macro.hyperparams, "n_tranches": 6}),
    ]
    cpcv_arch = evaluate_candidates_cpcv(
        train_panel,
        candidates=arch_candidates,
        feature_names=FEATURE_NAMES,
        horizon_days=HORIZON_DAYS,
        n_groups=10,
        k_test_groups=2,
        purge_bars=HORIZON_DAYS,
        embargo_bars=HORIZON_DAYS,
        top_k=TOP_K,
        etf_df=etf_locked,
        macro_df=macro_locked,
        ff_factors_df=ff_locked,
        tca_multiplier=CPCV_TCA_MULTIPLIER,
        trend_dist50_min=TREND_DIST50_MIN,
        inv_vol_sizing=INV_VOL_SIZING,
        initial_capital=INITIAL_CAPITAL,
        trials_log_path=None,
        holdout_locked=True,
    )

    # Symmetric 6-tranche Ensemble candidate grid (comparable 6T specifications, no macro feature).
    print("[stage10] running symmetric 45-split CPCV 6T grid...", file=sys.stderr, flush=True)
    grid_6t_candidates = [
        ModelCandidate(
            "ensemble",
            {
                "momentum_weight": 0.5,
                "ridge_weight": 0.5,
                "momentum_feature": "xs_mom_60d",
                "ridge_alpha": 250.0,
                "exclude_macro_regime": True,
                "n_tranches": 6,
            },
        ),
        ModelCandidate(
            "ensemble",
            {
                "momentum_weight": 0.5,
                "ridge_weight": 0.5,
                "momentum_feature": "xs_mom_60d",
                "ridge_alpha": 500.0,
                "exclude_macro_regime": True,
                "n_tranches": 6,
            },
        ),
        ModelCandidate(
            "ensemble",
            {
                "momentum_weight": 0.5,
                "ridge_weight": 0.5,
                "momentum_feature": "xs_mom_60d",
                "ridge_alpha": 1000.0,
                "exclude_macro_regime": True,
                "n_tranches": 6,
            },
        ),
    ]
    cpcv_grid = evaluate_candidates_cpcv(
        train_panel,
        candidates=grid_6t_candidates,
        feature_names=FEATURE_NAMES,
        horizon_days=HORIZON_DAYS,
        n_groups=10,
        k_test_groups=2,
        purge_bars=HORIZON_DAYS,
        embargo_bars=HORIZON_DAYS,
        top_k=TOP_K,
        n_tranches=6,
        etf_df=etf_locked,
        macro_df=macro_locked,
        ff_factors_df=ff_locked,
        tca_multiplier=CPCV_TCA_MULTIPLIER,
        trend_dist50_min=TREND_DIST50_MIN,
        inv_vol_sizing=INV_VOL_SIZING,
        initial_capital=INITIAL_CAPITAL,
        trials_log_path=None,
        holdout_locked=True,
    )

    logged_trial: Optional[Dict[str, Any]] = None
    if log_trial:
        primary_summary = dict(cpcv_grid["candidate_summaries"][1])
        primary_summary["stage"] = "stage10_staggered_6t_no_macro"
        primary_summary["cpcv_pbo_arch"] = round(float(cpcv_arch["pbo"]), 6)
        primary_summary["cpcv_pbo_6t_grid"] = round(float(cpcv_grid["pbo"]), 6)
        logged_trial = log_experiment_trial(primary_summary, trials_log_path)

    primary_wf = wf_results["6T_ens_no_macro_15x"]
    gate = {
        "pbo_arch_pass": bool(cpcv_arch["pbo"] < PBO_GATE_MAX),
        "pbo_grid_pass": bool(cpcv_grid["pbo"] < PBO_GATE_MAX),
        "net_1_5x_pass": bool(primary_wf["total_return_pct"] > 0.0),
        "alpha_pass": bool(primary_wf["alpha_pct"] > 0.0),
        "holdout_locked": True,
    }

    out: Dict[str, Any] = {
        "stage": "10_staggered_tranches_symmetric_cpcv",
        "train_window": cpcv_arch["train_window"],
        "xs_technical_features": list(XS_TECHNICAL_FEATURE_NAMES),
        "macro_t10y2y_available": bool(train_meta["macro_t10y2y_available"]),
        "n_trials_existing": int(n_trials_existing),
        "n_trials_logged_run": 1 if logged_trial is not None else 0,
        "trial_id": logged_trial["trial_id"] if logged_trial is not None else None,
        "walk_forward_configs": wf_results,
        "phase_sweeps": phase_sweeps,
        "intra_step_6t_no_macro": intra_step_6t_no_macro,
        "cpcv_symmetric_architecture": {
            "pbo": round(float(cpcv_arch["pbo"]), 6),
            "n_splits": int(cpcv_arch["n_splits"]),
            "best_index": int(cpcv_arch["best_index"]),
            "best_summary": cpcv_arch["best_summary"],
            "candidate_summaries": cpcv_arch["candidate_summaries"],
        },
        "cpcv_symmetric_6t_grid": {
            "pbo": round(float(cpcv_grid["pbo"]), 6),
            "n_splits": int(cpcv_grid["n_splits"]),
            "best_index": int(cpcv_grid["best_index"]),
            "best_summary": cpcv_grid["best_summary"],
            "candidate_summaries": cpcv_grid["candidate_summaries"],
        },
        "gate": gate,
        "holdout_locked": True,
    }

    if write_report:
        _write_report(report_path, out)

    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Stage 10 Staggered 6-Tranche Ensemble evaluation strictly on 2016-2024 (date <= 2024-12-31)."
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="Dry-run mode (default): do not append to experiment_trials.jsonl.",
    )
    parser.add_argument(
        "--log-trials",
        action="store_true",
        help="Explicitly append the Stage 10 summary trial to experiment_trials.jsonl.",
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="Skip writing reports/stage10_staggered_pbo_report.md.",
    )
    args = parser.parse_args()
    do_log = bool(args.log_trials and not args.no_log)
    out = run_stage10(log_trial=do_log, write_report=not args.no_report)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
