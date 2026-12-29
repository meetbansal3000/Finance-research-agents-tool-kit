"""
scripts/run_local_alpha_stage6.py
Stage 6 runner: zero-lookahead local regularized alpha model, CPCV selection,
immutable trial ledger logging, frozen Cold Path JSON export, and one-shot
2025-2026 holdout gate evaluation.

Strict Holdout Integrity:
- Filters etf_daily, macro_daily, and ff_factors_daily strictly to <= 2024-12-31
  during feature evaluation, CPCV model selection, trial logging, and artifact export.
- Checks the 3 pre-registered 2016-2024 gates:
    1. PBO < 0.20
    2. Net total return > 0% at 1.5x TCAModelV2 friction (OOS walk-forward)
    3. Positive Carhart 4-factor alpha (net of 1.5x TCAModelV2 friction)
- Unlocks 2025-2026 ONCE using the frozen `config/local_alpha_weights.json` artifact
  ONLY if all 3 gates pass. Otherwise keeps 2025-2026 strictly LOCKED and documents
  the failure honestly in `reports/holdout_scorecard_2025_2026.md`.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import pathlib
import sys
from typing import Any, Dict, List, Optional, Tuple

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
    DEFAULT_ARTIFACT_REL,
    DEFAULT_TRIALS_LOG_REL,
    FEATURE_NAMES,
    ModelCandidate,
    build_model,
    build_training_panel,
    compute_lagged_exec_inputs,
    compute_lagged_features,
    compute_lagged_rf_daily,
    default_model_candidates,
    evaluate_candidates_cpcv,
    export_model_artifact,
    load_model_artifact,
    simulate_portfolio_from_panels,
)
from tools.calc.walk_forward_backtest import calculate_institutional_metrics
from tools.desk_config import DeskV2Config

LOCKED_START = pd.Timestamp("2016-01-01")
LOCKED_END = pd.Timestamp("2024-12-31")
HOLDOUT_START = pd.Timestamp("2025-01-01")
INITIAL_CAPITAL = 200_000.0
HORIZON_DAYS = 60
TOP_K = 5
WF_WARMUP_USABLE_DATES = 252
PBO_GATE_MAX = 0.20
ROUND_TRIP_COST_BPS_CPCV = 12.0
TREND_DIST50_MIN = 0.0
INV_VOL_SIZING = True
CPCV_TCA_MULTIPLIER = 1.5


def _load_lake(
    *,
    max_date: Optional[pd.Timestamp] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    lake_dir = REPO_ROOT / "data" / "lake"
    etf = pd.read_parquet(lake_dir / "etf_daily.parquet")
    macro = pd.read_parquet(lake_dir / "macro_daily.parquet")
    ff = pd.read_parquet(lake_dir / "ff_factors_daily.parquet")

    for df in (etf, macro, ff):
        df["date"] = pd.to_datetime(df["date"]).dt.normalize()

    if max_date is not None:
        cutoff = pd.Timestamp(max_date).normalize()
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


def _simulate_daily_portfolio(
    etf_df: pd.DataFrame,
    scores_by_date: Dict[pd.Timestamp, pd.Series],
    ff_df: pd.DataFrame,
    *,
    macro_df: Optional[pd.DataFrame] = None,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp,
    tca_multiplier: float = 1.0,
    top_k: int = TOP_K,
    horizon_days: int = HORIZON_DAYS,
    inv_vol_sizing: bool = INV_VOL_SIZING,
    initial_capital: float = INITIAL_CAPITAL,
) -> Dict[str, Any]:
    """Simulate a daily-MTM long-only top-K portfolio executing at Open via shared panel engine."""
    df = etf_df[["date", "symbol", "open", "high", "low", "close", "volume"]].copy()
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df["symbol"] = df["symbol"].astype(str).str.upper()
    df = df[df["date"] <= eval_end].copy()
    open_w = df.pivot(index="date", columns="symbol", values="open").sort_index().astype(float)
    close_w = df.pivot(index="date", columns="symbol", values="close").sort_index().astype(float)
    adv20_w, atr_pct_w = compute_lagged_exec_inputs(df)

    all_dates = list(close_w.index)
    all_syms = list(close_w.columns)
    eval_pos = [i for i, d in enumerate(all_dates) if eval_start <= d <= eval_end]
    if len(eval_pos) < 2:
        raise ValueError(f"Insufficient evaluation dates in [{eval_start.date()}, {eval_end.date()}].")

    eval_dates = [all_dates[i] for i in eval_pos]
    sym_to_idx = {s: j for j, s in enumerate(all_syms)}
    score_mat = np.full((len(eval_dates), len(all_syms)), np.nan, dtype=float)
    rebal_mask = np.zeros(len(eval_dates), dtype=bool)
    for step_i in range(0, len(eval_dates), max(1, horizon_days)):
        d = eval_dates[step_i]
        if d in scores_by_date:
            rebal_mask[step_i] = True
            for sym, val in scores_by_date[d].items():
                s_idx = sym_to_idx.get(str(sym).upper())
                if s_idx is not None and np.isfinite(val):
                    score_mat[step_i, s_idx] = float(val)

    rf_lag_arr = compute_lagged_rf_daily(
        pd.DatetimeIndex(all_dates),
        macro_df=macro_df,
        ff_factors_df=ff_df,
        end_date=eval_end,
    )

    sim = simulate_portfolio_from_panels(
        np.asarray(eval_pos, dtype=int),
        open_w.to_numpy(dtype=float),
        close_w.reindex(index=all_dates, columns=all_syms).to_numpy(dtype=float),
        adv20_w.reindex(index=all_dates, columns=all_syms).fillna(500_000.0).to_numpy(dtype=float),
        atr_pct_w.reindex(index=all_dates, columns=all_syms).fillna(1.5).to_numpy(dtype=float),
        score_mat,
        rf_daily_arr=rf_lag_arr,
        horizon_days=horizon_days,
        top_k=top_k,
        tca_multiplier=tca_multiplier,
        inv_vol_sizing=inv_vol_sizing,
        initial_capital=initial_capital,
        rebalance_mask=rebal_mask,
        desk_cfg=DeskV2Config(),
    )
    eq_s = pd.Series(sim["equity_curve"], index=pd.DatetimeIndex(eval_dates), name="equity")
    daily_rets = eq_s.pct_change().dropna()
    round_trip_pnls = list(sim["round_trip_pnls"])
    trades = int(sim["trades"])
    total_tca_usd = float(sim["total_tca_usd"])
    turnover_dollars = float(sim["turnover_dollars"])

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
    boot = stationary_block_bootstrap(
        ret_arr,
        block_size=15,
        n_boot=2000,
        seed=42,
        risk_free_rate_annual=rf_ann_avg,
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
        "trades": int(trades),
        "win_rate_pct": round(win_rate_pct, 2),
        "profit_factor": round(pf, 4) if math.isfinite(pf) else None,
        "total_tca_usd": round(total_tca_usd, 2),
        "turnover_dollars": round(turnover_dollars, 2),
        "skewness": round(r_skew, 4),
        "excess_kurtosis": round(r_ex_kurt, 4),
        "rf_ann_avg": round(rf_ann_avg, 6),
        "bootstrap": boot,
        "factor_alpha": factor_alpha,
        "daily_returns": daily_rets,
    }


def _spy_buy_and_hold(
    etf_df: pd.DataFrame,
    ff_df: pd.DataFrame,
    *,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp,
    initial_capital: float = INITIAL_CAPITAL,
) -> Dict[str, Any]:
    spy = etf_df[(etf_df["symbol"].str.upper() == "SPY") & (etf_df["date"] >= eval_start) & (etf_df["date"] <= eval_end)].copy()
    spy = spy.sort_values("date").set_index("date")
    eq_s = initial_capital * (spy["close"] / float(spy["close"].iloc[0]))
    daily_rets = eq_s.pct_change().dropna()
    ff_sub = ff_df.copy()
    ff_sub["date"] = pd.to_datetime(ff_sub["date"]).dt.normalize()
    rf_aligned = pd.to_numeric(ff_sub.set_index("date")["RF"], errors="coerce").reindex(daily_rets.index).ffill().fillna(0.0)
    rf_ann_avg = float(rf_aligned.mean() * 252.0)
    inst = calculate_institutional_metrics(eq_s, rf_series=rf_aligned * 252.0, risk_free_rate_annual=rf_ann_avg)
    total_ret = float((eq_s.iloc[-1] / initial_capital - 1.0) * 100.0)
    n_years = max(1e-6, len(daily_rets) / 252.0)
    cagr = float(((eq_s.iloc[-1] / initial_capital) ** (1.0 / n_years) - 1.0) * 100.0)
    alpha = compute_factor_alpha(daily_rets, ff_sub)
    return {
        "eval_start": str(eq_s.index[0])[:10],
        "eval_end": str(eq_s.index[-1])[:10],
        "ending_equity": round(float(eq_s.iloc[-1]), 2),
        "total_return_pct": round(total_ret, 2),
        "cagr_pct": round(cagr, 2),
        "net_sharpe": round(float(inst.get("sharpe_ratio", 0.0)), 4),
        "max_drawdown_pct": round(float(inst.get("max_drawdown_pct", 0.0)), 2),
        "factor_alpha": alpha,
    }


def _score_with_trend_gate(model: Any, feat_df: pd.DataFrame) -> pd.Series:
    """Predict expected excess return and filter out assets below their lagged 50-DMA."""
    preds = model.predict(feat_df[list(FEATURE_NAMES)].to_numpy(dtype=float))
    trend_ok = feat_df["dist_50dma"].to_numpy(dtype=float) > TREND_DIST50_MIN
    gated = np.where(trend_ok, preds, -1.0)
    return pd.Series(gated, index=feat_df["symbol"].astype(str).to_numpy())


def _score_xs_momentum_with_trend_gate(feat_df: pd.DataFrame) -> pd.Series:
    """Zero-free-parameter cross-sectional 60d momentum benchmark with lagged 50-DMA gate."""
    mom = feat_df["xs_mom_60d"].to_numpy(dtype=float)
    trend_ok = feat_df["dist_50dma"].to_numpy(dtype=float) > TREND_DIST50_MIN
    gated = np.where(trend_ok & (mom > 0.0), mom, -1.0)
    return pd.Series(gated, index=feat_df["symbol"].astype(str).to_numpy())


def _xs_momentum_oos_predictions(
    panel_df: pd.DataFrame,
    feat_all_df: pd.DataFrame,
    *,
    horizon_days: int = HORIZON_DAYS,
    warmup_usable_dates: int = WF_WARMUP_USABLE_DATES,
) -> Dict[pd.Timestamp, pd.Series]:
    """Generate zero-parameter cross-sectional momentum scores on the exact WF rebalance grid."""
    usable_dates = np.sort(panel_df["date"].unique())
    feat_clean = feat_all_df.dropna(subset=list(FEATURE_NAMES)).copy()
    feat_by_date: Dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(d): grp for d, grp in feat_clean.groupby("date", sort=True)
    }
    eval_dates = [pd.Timestamp(d) for d in usable_dates[warmup_usable_dates:]]
    scores_by_date: Dict[pd.Timestamp, pd.Series] = {}
    for i in range(0, len(eval_dates), max(1, horizon_days)):
        rebal_d = eval_dates[i]
        rebal_pos = int(np.searchsorted(usable_dates, np.datetime64(rebal_d)))
        if rebal_pos - horizon_days < 20:
            continue
        feat_day = feat_by_date.get(rebal_d)
        if feat_day is not None and not feat_day.empty:
            scores_by_date[rebal_d] = _score_xs_momentum_with_trend_gate(feat_day)
    return scores_by_date


def _expanding_oos_predictions(
    panel_df: pd.DataFrame,
    feat_all_df: pd.DataFrame,
    candidate: ModelCandidate,
    *,
    horizon_days: int = HORIZON_DAYS,
    warmup_usable_dates: int = WF_WARMUP_USABLE_DATES,
) -> Tuple[Dict[pd.Timestamp, pd.Series], pd.Timestamp, pd.Timestamp]:
    """Generate strictly out-of-sample expanding-window predictions inside 2016-2024."""
    usable_dates = np.sort(panel_df["date"].unique())
    if usable_dates.size <= warmup_usable_dates + horizon_days:
        raise ValueError(f"Too few usable dates ({usable_dates.size}) for expanding walk-forward.")

    # Group prediction features by date once for fast lookup.
    feat_clean = feat_all_df.dropna(subset=list(FEATURE_NAMES)).copy()
    feat_by_date: Dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(d): grp for d, grp in feat_clean.groupby("date", sort=True)
    }

    eval_dates = [pd.Timestamp(d) for d in usable_dates[warmup_usable_dates:]]
    scores_by_date: Dict[pd.Timestamp, pd.Series] = {}

    for i in range(0, len(eval_dates), max(1, horizon_days)):
        rebal_d = eval_dates[i]
        # Train ONLY on rows whose label horizon completes strictly before rebal_d.
        rebal_pos = int(np.searchsorted(usable_dates, np.datetime64(rebal_d)))
        cutoff_pos = rebal_pos - horizon_days
        if cutoff_pos < 20:
            continue
        train_cutoff_date = pd.Timestamp(usable_dates[cutoff_pos])
        train_slice = panel_df[panel_df["date"] <= train_cutoff_date]
        x_tr = train_slice[list(FEATURE_NAMES)].to_numpy(dtype=float)
        y_tr = train_slice["target_fwd_ret"].to_numpy(dtype=float)

        model = build_model(candidate.model_type, candidate.hyperparams, feature_names=FEATURE_NAMES)
        model.fit(x_tr, y_tr)

        feat_day = feat_by_date.get(rebal_d)
        if feat_day is None or feat_day.empty:
            continue
        scores_by_date[rebal_d] = _score_with_trend_gate(model, feat_day)

    return scores_by_date, eval_dates[0], eval_dates[-1]


def _fmt_pf(val: Optional[float]) -> str:
    return "∞" if val is None else f"{val:.2f}"


def _write_scorecard(
    out_path: pathlib.Path,
    *,
    cpcv_res: Dict[str, Any],
    train_meta: Dict[str, Any],
    wf_1x: Dict[str, Any],
    wf_15x: Dict[str, Any],
    xs_mom_1x: Dict[str, Any],
    xs_mom_15x: Dict[str, Any],
    spy_wf: Dict[str, Any],
    dsr_1x: Dict[str, float],
    dsr_15x: Dict[str, float],
    gate: Dict[str, Any],
    artifact: Dict[str, Any],
    holdout_1x: Optional[Dict[str, Any]],
    holdout_15x: Optional[Dict[str, Any]],
    holdout_spy: Optional[Dict[str, Any]],
) -> None:
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    best_s = cpcv_res["best_summary"]
    lines: List[str] = [
        "# Meridian V2 Stage 6 — Local Regularized Alpha Model & Holdout Scorecard (2025–2026)",
        "",
        f"- **Generated (UTC):** {now_utc}",
        f"- **Winning Model (Aligned CPCV Mean OOS Sharpe):** `{best_s['model_type']}` `{json.dumps(best_s['hyperparams'], sort_keys=True)}` (`horizon={HORIZON_DAYS}d`, `top_k={TOP_K}`, `sizing=inv_atr_14d`)",
        f"- **Frozen Artifact:** `config/local_alpha_weights.json` (`sha256={artifact['artifact_sha256'][:16]}...`)",
        f"- **Trial Ledger (`data/lake/experiment_trials.jsonl`):** `{cpcv_res['n_trials_logged_run']}` trials logged this run | **`N_trials={cpcv_res['n_trials_total']}` cumulative**",
        f"- **Macro Features:** `VIXCLS` available=`{train_meta['vix_available']}`, `T10Y2Y` available=`{train_meta['macro_t10y2y_available']}`",
        f"- **2025–2026 Holdout Status:** **`{'UNLOCKED_EVALUATED (One-Shot)' if gate['passed'] else 'LOCKED (Pre-Holdout Gates Failed)'}`**",
        "",
        "## 1. Pre-Holdout Gate Check (2016–2024 Out-of-Sample Walk-Forward)",
        "",
        "| Gate Criterion | Threshold | Observed | Status |",
        "| :--- | :--- | ---: | :--- |",
        f"| CPCV Probability of Backtest Overfitting (PBO) | `< {PBO_GATE_MAX:.2f}` | `{cpcv_res['pbo']:.4f}` | `{'PASS' if gate['pbo_pass'] else 'FAIL'}` |",
        f"| Net Total Return at `1.5x` TCAModelV2 Friction | `> 0.00%` | `{wf_15x['total_return_pct']:+.2f}%` (Sharpe `{wf_15x['net_sharpe']:.2f}`) | `{'PASS' if gate['net_1_5x_pass'] else 'FAIL'}` |",
        f"| Kenneth French Carhart 4-Factor Alpha (`1.5x` TCA) | `> 0.00%` | `{wf_15x['factor_alpha']['alpha_pct']:+.2f}%` (t=`{wf_15x['factor_alpha']['alpha_tstat']:+.2f}`) | `{'PASS' if gate['alpha_pass'] else 'FAIL'}` |",
        f"| **Overall Holdout Unlock Gate** | **All 3 Pass** | **`{'UNLOCK' if gate['passed'] else 'KEEP LOCKED'}`** | **`{'PASS' if gate['passed'] else 'LOCKED'}`** |",
        "",
        f"## 2. 2016–2024 CPCV Candidate Grid Summary (`{cpcv_res['n_splits']}` Purged & Embargoed Splits, `purge={cpcv_res['best_summary']['purge_bars']}, embargo={cpcv_res['best_summary']['embargo_bars']}`)",
        "",
        "| # | Model | Hyperparameters | Mean IS Sharpe | Mean OOS Sharpe | Median OOS Sharpe | OOS > 0% |",
        "| ---: | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    for row in cpcv_res["candidate_summaries"]:
        mark = " *" if row["config_index"] == cpcv_res["best_index"] else ""
        lines.append(
            f"| {row['config_index']}{mark} | `{row['model_type']}` | `{json.dumps(row['hyperparams'], sort_keys=True)}` "
            f"| {row['mean_is_sharpe']:+.3f} | {row['mean_oos_sharpe']:+.3f} | {row['median_oos_sharpe']:+.3f} | {row['oos_positive_split_pct']:.1f}% |"
        )

    lines.extend([
        "",
        f"\\* Selected model for expanding-window evaluation and frozen Cold Path export (`PBO = {cpcv_res['pbo']:.4f}`).",
        "",
        f"## 3. 2016–2024 Expanding-Window OOS Performance (`{wf_1x['eval_start']}` to `{wf_1x['eval_end']}`, `{wf_1x['n_days']}` Days)",
        "",
        "| Metric | Local Alpha (`1.0x` TCA) | Local Alpha (`1.5x` TCA) | XS Mom+InvVol (`1.5x` TCA) | SPY Buy & Hold |",
        "| :--- | ---: | ---: | ---: | ---: |",
        f"| Ending Equity (`$200,000` start) | ${wf_1x['ending_equity']:,.2f} | ${wf_15x['ending_equity']:,.2f} | ${xs_mom_15x['ending_equity']:,.2f} | ${spy_wf['ending_equity']:,.2f} |",
        f"| Total Return | {wf_1x['total_return_pct']:+.2f}% | {wf_15x['total_return_pct']:+.2f}% | {xs_mom_15x['total_return_pct']:+.2f}% | {spy_wf['total_return_pct']:+.2f}% |",
        f"| CAGR | {wf_1x['cagr_pct']:+.2f}% | {wf_15x['cagr_pct']:+.2f}% | {xs_mom_15x['cagr_pct']:+.2f}% | {spy_wf['cagr_pct']:+.2f}% |",
        f"| Annualized Volatility | {wf_1x['annualized_vol_pct']:.2f}% | {wf_15x['annualized_vol_pct']:.2f}% | {xs_mom_15x['annualized_vol_pct']:.2f}% | — |",
        f"| Net Sharpe (vs. FF RF) | {wf_1x['net_sharpe']:.2f} | {wf_15x['net_sharpe']:.2f} | {xs_mom_15x['net_sharpe']:.2f} | {spy_wf['net_sharpe']:.2f} |",
        f"| Sharpe 95% Bootstrap CI | [{wf_1x['bootstrap']['sharpe_ci_low']:.2f}, {wf_1x['bootstrap']['sharpe_ci_high']:.2f}] | [{wf_15x['bootstrap']['sharpe_ci_low']:.2f}, {wf_15x['bootstrap']['sharpe_ci_high']:.2f}] | [{xs_mom_15x['bootstrap']['sharpe_ci_low']:.2f}, {xs_mom_15x['bootstrap']['sharpe_ci_high']:.2f}] | — |",
        f"| Sortino / Calmar | {wf_1x['sortino_ratio']:.2f} / {wf_1x['calmar_ratio']:.2f} | {wf_15x['sortino_ratio']:.2f} / {wf_15x['calmar_ratio']:.2f} | {xs_mom_15x['sortino_ratio']:.2f} / {xs_mom_15x['calmar_ratio']:.2f} | — |",
        f"| Max Drawdown | {wf_1x['max_drawdown_pct']:.2f}% | {wf_15x['max_drawdown_pct']:.2f}% | {xs_mom_15x['max_drawdown_pct']:.2f}% | {spy_wf['max_drawdown_pct']:.2f}% |",
        f"| Max DD 95% Bootstrap CI | [{wf_1x['bootstrap']['max_drawdown_pct_ci_low']:.2f}%, {wf_1x['bootstrap']['max_drawdown_pct_ci_high']:.2f}%] | [{wf_15x['bootstrap']['max_drawdown_pct_ci_low']:.2f}%, {wf_15x['bootstrap']['max_drawdown_pct_ci_high']:.2f}%] | [{xs_mom_15x['bootstrap']['max_drawdown_pct_ci_low']:.2f}%, {xs_mom_15x['bootstrap']['max_drawdown_pct_ci_high']:.2f}%] | — |",
        f"| Trades / Win Rate / Profit Factor | {wf_1x['trades']} / {wf_1x['win_rate_pct']:.1f}% / {_fmt_pf(wf_1x['profit_factor'])} | {wf_15x['trades']} / {wf_15x['win_rate_pct']:.1f}% / {_fmt_pf(wf_15x['profit_factor'])} | {xs_mom_15x['trades']} / {xs_mom_15x['win_rate_pct']:.1f}% / {_fmt_pf(xs_mom_15x['profit_factor'])} | — |",
        f"| Total TCA Friction Paid | ${wf_1x['total_tca_usd']:,.2f} | ${wf_15x['total_tca_usd']:,.2f} | ${xs_mom_15x['total_tca_usd']:,.2f} | $0.00 |",
        f"| Carhart 4-Factor Alpha (OLS `t`, `p`) | {wf_1x['factor_alpha']['alpha_pct']:+.2f}% ({wf_1x['factor_alpha']['alpha_tstat']:+.2f}, {wf_1x['factor_alpha']['alpha_pvalue']:.4f}) | {wf_15x['factor_alpha']['alpha_pct']:+.2f}% ({wf_15x['factor_alpha']['alpha_tstat']:+.2f}, {wf_15x['factor_alpha']['alpha_pvalue']:.4f}) | {xs_mom_15x['factor_alpha']['alpha_pct']:+.2f}% ({xs_mom_15x['factor_alpha']['alpha_tstat']:+.2f}, {xs_mom_15x['factor_alpha']['alpha_pvalue']:.4f}) | {spy_wf['factor_alpha']['alpha_pct']:+.2f}% ({spy_wf['factor_alpha']['alpha_tstat']:+.2f}, {spy_wf['factor_alpha']['alpha_pvalue']:.4f}) |",
        f"| Alpha HAC `t-stat` (`p-value`) | {wf_1x['factor_alpha']['alpha_tstat_hac']:+.2f} ({wf_1x['factor_alpha']['alpha_pvalue_hac']:.4f}) | {wf_15x['factor_alpha']['alpha_tstat_hac']:+.2f} ({wf_15x['factor_alpha']['alpha_pvalue_hac']:.4f}) | {xs_mom_15x['factor_alpha']['alpha_tstat_hac']:+.2f} ({xs_mom_15x['factor_alpha']['alpha_pvalue_hac']:.4f}) | {spy_wf['factor_alpha']['alpha_tstat_hac']:+.2f} ({spy_wf['factor_alpha']['alpha_pvalue_hac']:.4f}) |",
        f"| Mkt-RF Beta / `R²` | {wf_1x['factor_alpha']['mkt_beta']:.3f} / {wf_1x['factor_alpha']['r_squared']:.3f} | {wf_15x['factor_alpha']['mkt_beta']:.3f} / {wf_15x['factor_alpha']['r_squared']:.3f} | {xs_mom_15x['factor_alpha']['mkt_beta']:.3f} / {xs_mom_15x['factor_alpha']['r_squared']:.3f} | {spy_wf['factor_alpha']['mkt_beta']:.3f} / {spy_wf['factor_alpha']['r_squared']:.3f} |",
        f"| DSR (`N_trials={cpcv_res['n_trials_total']}` from JSONL) | {dsr_1x['dsr']:.4f} (SR*={dsr_1x['expected_max_sharpe']:.2f}) | {dsr_15x['dsr']:.4f} (SR*={dsr_15x['expected_max_sharpe']:.2f}) | — | — |",
        "",
        f"*(Zero-parameter XS Momentum + InvVol `1.0x` TCA reference: Return `{xs_mom_1x['total_return_pct']:+.2f}%`, Net Sharpe `{xs_mom_1x['net_sharpe']:.2f}`, Max DD `{xs_mom_1x['max_drawdown_pct']:.2f}%`, Carhart Alpha `{xs_mom_1x['factor_alpha']['alpha_pct']:+.2f}%`.)*",
        "",
        "## 4. 2025–2026 Holdout Evaluation",
        "",
    ])

    if gate["passed"] and holdout_1x is not None and holdout_15x is not None and holdout_spy is not None:
        lines.extend([
            f"All three pre-registered 2016–2024 gates passed. The frozen `config/local_alpha_weights.json` snapshot was loaded **once** with **zero refitting or tuning** and evaluated on `{holdout_1x['eval_start']}` to `{holdout_1x['eval_end']}` (`{holdout_1x['n_days']}` trading days; factor alpha uses overlapping Kenneth French rows through `n_obs={int(holdout_1x['factor_alpha']['n_obs'])}`).",
            "",
            "| Metric | Frozen Model (`1.0x` TCA) | Frozen Model (`1.5x` TCA) | SPY Buy & Hold |",
            "| :--- | ---: | ---: | ---: |",
            f"| Ending Equity (`$200,000` start) | ${holdout_1x['ending_equity']:,.2f} | ${holdout_15x['ending_equity']:,.2f} | ${holdout_spy['ending_equity']:,.2f} |",
            f"| Total Return | {holdout_1x['total_return_pct']:+.2f}% | {holdout_15x['total_return_pct']:+.2f}% | {holdout_spy['total_return_pct']:+.2f}% |",
            f"| CAGR | {holdout_1x['cagr_pct']:+.2f}% | {holdout_15x['cagr_pct']:+.2f}% | {holdout_spy['cagr_pct']:+.2f}% |",
            f"| Annualized Volatility | {holdout_1x['annualized_vol_pct']:.2f}% | {holdout_15x['annualized_vol_pct']:.2f}% | — |",
            f"| Net Sharpe (vs. FF RF) | {holdout_1x['net_sharpe']:.2f} | {holdout_15x['net_sharpe']:.2f} | {holdout_spy['net_sharpe']:.2f} |",
            f"| Sharpe 95% Bootstrap CI | [{holdout_1x['bootstrap']['sharpe_ci_low']:.2f}, {holdout_1x['bootstrap']['sharpe_ci_high']:.2f}] | [{holdout_15x['bootstrap']['sharpe_ci_low']:.2f}, {holdout_15x['bootstrap']['sharpe_ci_high']:.2f}] | — |",
            f"| Max Drawdown | {holdout_1x['max_drawdown_pct']:.2f}% | {holdout_15x['max_drawdown_pct']:.2f}% | {holdout_spy['max_drawdown_pct']:.2f}% |",
            f"| Trades / Win Rate / Profit Factor | {holdout_1x['trades']} / {holdout_1x['win_rate_pct']:.1f}% / {_fmt_pf(holdout_1x['profit_factor'])} | {holdout_15x['trades']} / {holdout_15x['win_rate_pct']:.1f}% / {_fmt_pf(holdout_15x['profit_factor'])} | — |",
            f"| Total TCA Friction Paid | ${holdout_1x['total_tca_usd']:,.2f} | ${holdout_15x['total_tca_usd']:,.2f} | $0.00 |",
            f"| Carhart 4-Factor Alpha (OLS `t`, `p`) | {holdout_1x['factor_alpha']['alpha_pct']:+.2f}% ({holdout_1x['factor_alpha']['alpha_tstat']:+.2f}, {holdout_1x['factor_alpha']['alpha_pvalue']:.4f}) | {holdout_15x['factor_alpha']['alpha_pct']:+.2f}% ({holdout_15x['factor_alpha']['alpha_tstat']:+.2f}, {holdout_15x['factor_alpha']['alpha_pvalue']:.4f}) | {holdout_spy['factor_alpha']['alpha_pct']:+.2f}% ({holdout_spy['factor_alpha']['alpha_tstat']:+.2f}, {holdout_spy['factor_alpha']['alpha_pvalue']:.4f}) |",
            f"| Mkt-RF Beta / `R²` | {holdout_1x['factor_alpha']['mkt_beta']:.3f} / {holdout_1x['factor_alpha']['r_squared']:.3f} | {holdout_15x['factor_alpha']['mkt_beta']:.3f} / {holdout_15x['factor_alpha']['r_squared']:.3f} | {holdout_spy['factor_alpha']['mkt_beta']:.3f} / {holdout_spy['factor_alpha']['r_squared']:.3f} |",
            "",
            "> **Note:** Idle cash earns strictly t-1 lagged 3-month T-bill yield (`DGS3MO / 100 / 252`, fallback FF `RF`). Factor alpha uses overlapping Kenneth French rows (available through `2026-10-30`). This single one-shot holdout read is now exhausted — do **not** retune on 2025–2026.",
        ])
    else:
        failed = [
            name for name, ok in (
                (f"PBO < {PBO_GATE_MAX:.2f} (observed {cpcv_res['pbo']:.4f})", gate["pbo_pass"]),
                (f"1.5x TCA net return > 0% (observed {wf_15x['total_return_pct']:+.2f}%)", gate["net_1_5x_pass"]),
                (f"Carhart 4-factor alpha > 0% at 1.5x TCA (observed {wf_15x['factor_alpha']['alpha_pct']:+.2f}%)", gate["alpha_pass"]),
            )
            if not ok
        ]
        lines.extend([
            "> **2025–2026 Holdout Remains STRICTLY LOCKED.** Rows after `2024-12-31` were **never loaded, inspected, or evaluated** during Stage 6.",
            "",
            "**Failed Gate(s):**",
        ])
        for item in failed:
            lines.append(f"- {item}")
        lines.extend([
            "",
            "No hyperparameters, features, or portfolio rules were tuned after observing the gate result. The frozen 2016–2024 Cold Path artifact (`config/local_alpha_weights.json`) is exported for reproducibility and auditability, and 2025–2026 remains preserved untouched for future genuine research iterations.",
        ])

    lines.extend([
        "",
        "## 5. Methodological & Audit Notes",
        "",
        f"- **Zero-Lookahead Feature Guarantee:** All `{len(FEATURE_NAMES)}` return-prediction features (`{', '.join(FEATURE_NAMES)}`) shift OHLCV and FRED macro series (`VIXCLS`, `T10Y2Y`) strictly by `+1` bar prior to rolling windows and cross-sectional z-scoring (`compute_lagged_features`); `atr_pct_14d` is excluded from `X` and retained strictly in `compute_lagged_exec_inputs` for `1 / atr_pct_14d` sizing.",
        f"- **Stage 6 Refinement (`horizon={HORIZON_DAYS}d` + `dist_50dma > 0` Trend Gate):** Quarterly `{HORIZON_DAYS}d` horizon matches `xs_mom_60d`/`xs_mom_120d` and cuts rebalance turnover 3x; gating out assets below their lagged 50-DMA lowers max drawdown while preserving strict zero lookahead.",
        "- **Trial Accounting:** Every candidate evaluation appends an immutable JSON line to `data/lake/experiment_trials.jsonl`; `N_trials` supplied to `compute_deflated_sharpe_ratio` is read directly from that file.",
        "- **Stage 5 Comparison:** Stage 5 AutoPilot baseline (2016–2024) returned `+8.35%` (Sharpe `-0.25`, MaxDD `-9.14%`, Carhart alpha `-1.85%`) at `1.0x` TCA and `+5.52%` (Sharpe `-0.34`, MaxDD `-11.78%`, alpha `-2.10%`) at `1.5x` TCA.",
        "- **Cash Yield Convention:** Idle cash earns strictly `t-1` lagged daily 3-month T-bill yield (`DGS3MO / 100.0 / 252.0`, forward-filled and clipped `>= 0.0`, falling back to `ff_factors_daily` `RF`) on `cash_weight = max(0.0, 1.0 - sum(abs(weights)))`.",
        "- **Production Safety:** `journal/paper_portfolio.json` and live production alerts were never accessed or modified.",
    ])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    trials_log_path = REPO_ROOT / DEFAULT_TRIALS_LOG_REL
    artifact_path = REPO_ROOT / DEFAULT_ARTIFACT_REL
    scorecard_path = REPO_ROOT / "reports" / "holdout_scorecard_2025_2026.md"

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

    # 2. Evaluate simplified regularized linear candidate grid under aligned daily CPCV (45 splits).
    candidates = default_model_candidates()
    cpcv_res = evaluate_candidates_cpcv(
        train_panel,
        candidates=candidates,
        feature_names=FEATURE_NAMES,
        horizon_days=HORIZON_DAYS,
        n_groups=10,
        k_test_groups=2,
        purge_bars=HORIZON_DAYS,
        embargo_bars=HORIZON_DAYS,
        top_k=TOP_K,
        round_trip_cost_bps=ROUND_TRIP_COST_BPS_CPCV,
        etf_df=etf_locked,
        macro_df=macro_locked,
        ff_factors_df=ff_locked,
        tca_multiplier=CPCV_TCA_MULTIPLIER,
        trend_dist50_min=TREND_DIST50_MIN,
        inv_vol_sizing=INV_VOL_SIZING,
        initial_capital=INITIAL_CAPITAL,
        trials_log_path=trials_log_path,
        holdout_locked=True,
    )
    winner: ModelCandidate = cpcv_res["best_candidate"]

    # 3. Honest expanding-window OOS daily MTM evaluation inside 2016-2024 at 1.0x and 1.5x TCA.
    oos_scores, wf_start, wf_end = _expanding_oos_predictions(
        train_panel,
        feat_locked,
        winner,
        horizon_days=HORIZON_DAYS,
        warmup_usable_dates=WF_WARMUP_USABLE_DATES,
    )
    wf_1x = _simulate_daily_portfolio(
        etf_locked, oos_scores, ff_locked, macro_df=macro_locked, eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.0, inv_vol_sizing=INV_VOL_SIZING
    )
    wf_15x = _simulate_daily_portfolio(
        etf_locked, oos_scores, ff_locked, macro_df=macro_locked, eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.5, inv_vol_sizing=INV_VOL_SIZING
    )
    xs_mom_scores = _xs_momentum_oos_predictions(
        train_panel,
        feat_locked,
        horizon_days=HORIZON_DAYS,
        warmup_usable_dates=WF_WARMUP_USABLE_DATES,
    )
    xs_mom_1x = _simulate_daily_portfolio(
        etf_locked, xs_mom_scores, ff_locked, macro_df=macro_locked, eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.0, inv_vol_sizing=INV_VOL_SIZING
    )
    xs_mom_15x = _simulate_daily_portfolio(
        etf_locked, xs_mom_scores, ff_locked, macro_df=macro_locked, eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.5, inv_vol_sizing=INV_VOL_SIZING
    )
    candidate_oos_15x: List[Dict[str, Any]] = []
    for cand in candidates:
        c_scores, _, _ = _expanding_oos_predictions(
            train_panel,
            feat_locked,
            cand,
            horizon_days=HORIZON_DAYS,
            warmup_usable_dates=WF_WARMUP_USABLE_DATES,
        )
        c_sim = _simulate_daily_portfolio(
            etf_locked, c_scores, ff_locked, macro_df=macro_locked, eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.5, inv_vol_sizing=INV_VOL_SIZING
        )
        candidate_oos_15x.append({
            "model_type": cand.model_type,
            "hyperparams": dict(cand.hyperparams),
            "ending_equity": c_sim["ending_equity"],
            "total_return_pct": c_sim["total_return_pct"],
            "cagr_pct": c_sim["cagr_pct"],
            "net_sharpe": c_sim["net_sharpe"],
            "max_drawdown_pct": c_sim["max_drawdown_pct"],
            "calmar_ratio": c_sim["calmar_ratio"],
            "trades": c_sim["trades"],
            "win_rate_pct": c_sim["win_rate_pct"],
            "profit_factor": c_sim["profit_factor"],
            "total_tca_usd": c_sim["total_tca_usd"],
            "alpha_pct": round(float(c_sim["factor_alpha"]["alpha_pct"]), 4),
            "alpha_tstat": round(float(c_sim["factor_alpha"]["alpha_tstat"]), 4),
            "alpha_pvalue": round(float(c_sim["factor_alpha"]["alpha_pvalue"]), 4),
            "alpha_tstat_hac": round(float(c_sim["factor_alpha"]["alpha_tstat_hac"]), 4),
            "mkt_beta": round(float(c_sim["factor_alpha"]["mkt_beta"]), 4),
        })
    spy_wf = _spy_buy_and_hold(etf_locked, ff_locked, eval_start=wf_start, eval_end=wf_end)

    n_trials_total = int(cpcv_res["n_trials_total"])
    dsr_1x = compute_deflated_sharpe_ratio(
        wf_1x["net_sharpe"],
        n_trials=n_trials_total,
        n_obs=len(wf_1x["daily_returns"]),
        skewness=wf_1x["skewness"],
        excess_kurtosis=wf_1x["excess_kurtosis"],
    )
    dsr_15x = compute_deflated_sharpe_ratio(
        wf_15x["net_sharpe"],
        n_trials=n_trials_total,
        n_obs=len(wf_15x["daily_returns"]),
        skewness=wf_15x["skewness"],
        excess_kurtosis=wf_15x["excess_kurtosis"],
    )

    # 4. Check pre-registered 2016-2024 holdout unlock gates.
    pbo_pass = bool(cpcv_res["pbo"] < PBO_GATE_MAX)
    net_1_5x_pass = bool(wf_15x["total_return_pct"] > 0.0)
    alpha_pass = bool(wf_15x["factor_alpha"]["alpha_pct"] > 0.0)
    gate = {
        "passed": bool(pbo_pass and net_1_5x_pass and alpha_pass),
        "pbo_pass": pbo_pass,
        "net_1_5x_pass": net_1_5x_pass,
        "alpha_pass": alpha_pass,
        "thresholds": {
            "pbo_max": PBO_GATE_MAX,
            "net_total_return_1_5x_min_pct": 0.0,
            "carhart_alpha_1_5x_min_pct": 0.0,
        },
        "observed": {
            "pbo": round(float(cpcv_res["pbo"]), 6),
            "net_total_return_1_5x_pct": wf_15x["total_return_pct"],
            "net_sharpe_1_5x": wf_15x["net_sharpe"],
            "carhart_alpha_1_5x_pct": round(float(wf_15x["factor_alpha"]["alpha_pct"]), 4),
            "carhart_alpha_1_5x_tstat": round(float(wf_15x["factor_alpha"]["alpha_tstat"]), 4),
        },
    }

    # 5. Fit winning model once on locked 2016-2024 panel and export immutable Cold Path JSON snapshot.
    frozen_model = build_model(winner.model_type, winner.hyperparams, feature_names=FEATURE_NAMES)
    frozen_model.fit(
        train_panel[list(FEATURE_NAMES)].to_numpy(dtype=float),
        train_panel["target_fwd_ret"].to_numpy(dtype=float),
    )
    validation_summary = {
        "n_splits": cpcv_res["n_splits"],
        "n_trials_logged_run": cpcv_res["n_trials_logged_run"],
        "n_trials_total": n_trials_total,
        "pbo": round(float(cpcv_res["pbo"]), 6),
        "cpcv_evaluation_mode": cpcv_res["best_summary"].get("evaluation_mode", "aligned_daily_portfolio"),
        "cpcv_tca_multiplier": CPCV_TCA_MULTIPLIER,
        "inv_vol_sizing": INV_VOL_SIZING,
        "cpcv_mean_is_sharpe": cpcv_res["best_summary"]["mean_is_sharpe"],
        "cpcv_mean_oos_sharpe": cpcv_res["best_summary"]["mean_oos_sharpe"],
        "cpcv_median_oos_sharpe": cpcv_res["best_summary"]["median_oos_sharpe"],
        "cpcv_oos_positive_split_pct": cpcv_res["best_summary"]["oos_positive_split_pct"],
        "wf_window": {"start": wf_1x["eval_start"], "end": wf_1x["eval_end"], "n_days": wf_1x["n_days"]},
        "wf_1_0x": {
            "total_return_pct": wf_1x["total_return_pct"],
            "cagr_pct": wf_1x["cagr_pct"],
            "net_sharpe": wf_1x["net_sharpe"],
            "max_drawdown_pct": wf_1x["max_drawdown_pct"],
            "alpha_pct": round(float(wf_1x["factor_alpha"]["alpha_pct"]), 4),
            "alpha_tstat": round(float(wf_1x["factor_alpha"]["alpha_tstat"]), 4),
            "alpha_tstat_hac": round(float(wf_1x["factor_alpha"]["alpha_tstat_hac"]), 4),
            "mkt_beta": round(float(wf_1x["factor_alpha"]["mkt_beta"]), 4),
            "dsr": round(float(dsr_1x["dsr"]), 6),
        },
        "wf_1_5x": {
            "total_return_pct": wf_15x["total_return_pct"],
            "cagr_pct": wf_15x["cagr_pct"],
            "net_sharpe": wf_15x["net_sharpe"],
            "max_drawdown_pct": wf_15x["max_drawdown_pct"],
            "alpha_pct": round(float(wf_15x["factor_alpha"]["alpha_pct"]), 4),
            "alpha_tstat": round(float(wf_15x["factor_alpha"]["alpha_tstat"]), 4),
            "alpha_tstat_hac": round(float(wf_15x["factor_alpha"]["alpha_tstat_hac"]), 4),
            "mkt_beta": round(float(wf_15x["factor_alpha"]["mkt_beta"]), 4),
            "dsr": round(float(dsr_15x["dsr"]), 6),
        },
        "xs_momentum_inv_vol_1_5x": {
            "total_return_pct": xs_mom_15x["total_return_pct"],
            "cagr_pct": xs_mom_15x["cagr_pct"],
            "net_sharpe": xs_mom_15x["net_sharpe"],
            "max_drawdown_pct": xs_mom_15x["max_drawdown_pct"],
            "alpha_pct": round(float(xs_mom_15x["factor_alpha"]["alpha_pct"]), 4),
            "alpha_tstat": round(float(xs_mom_15x["factor_alpha"]["alpha_tstat"]), 4),
            "mkt_beta": round(float(xs_mom_15x["factor_alpha"]["mkt_beta"]), 4),
        },
    }
    artifact = export_model_artifact(
        frozen_model,
        artifact_path,
        feature_names=FEATURE_NAMES,
        horizon_days=HORIZON_DAYS,
        train_window=cpcv_res["train_window"],
        validation_summary=validation_summary,
        holdout_gate=gate,
        holdout_locked=not gate["passed"],
        macro_t10y2y_available=bool(train_meta["macro_t10y2y_available"]),
        data_sources={
            "etf": "alpaca_sip (data/lake/etf_daily.parquet)",
            "macro": "fred_csv DGS3MO/VIXCLS/T10Y2Y (data/lake/macro_daily.parquet)",
            "factors": "kenneth_french_csv (data/lake/ff_factors_daily.parquet)",
        },
    )

    # 6. Unlock 2025-2026 ONCE only if ALL 3 pre-registered gates passed.
    holdout_1x: Optional[Dict[str, Any]] = None
    holdout_15x: Optional[Dict[str, Any]] = None
    holdout_spy: Optional[Dict[str, Any]] = None
    if gate["passed"]:
        # Load strictly from immutable Cold Path JSON artifact (verify SHA-256).
        loaded_model, _ = load_model_artifact(artifact_path, verify_hash=True)
        etf_full, macro_full, ff_full = _load_lake(max_date=None)
        # Compute strictly lagged features across full timeline so early Jan 2025 uses late 2024 lags cleanly.
        feat_full, _ = compute_lagged_features(etf_full, macro_full, end_date=None)
        feat_ho = feat_full[(feat_full["date"] >= HOLDOUT_START)].dropna(subset=list(FEATURE_NAMES))
        ho_scores: Dict[pd.Timestamp, pd.Series] = {}
        for d, grp in feat_ho.groupby("date", sort=True):
            ho_scores[pd.Timestamp(d)] = _score_with_trend_gate(loaded_model, grp)
        ho_end = pd.Timestamp(etf_full["date"].max())
        holdout_1x = _simulate_daily_portfolio(
            etf_full, ho_scores, ff_full, macro_df=macro_full, eval_start=HOLDOUT_START, eval_end=ho_end, tca_multiplier=1.0
        )
        holdout_15x = _simulate_daily_portfolio(
            etf_full, ho_scores, ff_full, macro_df=macro_full, eval_start=HOLDOUT_START, eval_end=ho_end, tca_multiplier=1.5
        )
        holdout_spy = _spy_buy_and_hold(etf_full, ff_full, eval_start=HOLDOUT_START, eval_end=ho_end)

    # 7. Write holdout scorecard report.
    _write_scorecard(
        scorecard_path,
        cpcv_res=cpcv_res,
        train_meta=train_meta,
        wf_1x=wf_1x,
        wf_15x=wf_15x,
        xs_mom_1x=xs_mom_1x,
        xs_mom_15x=xs_mom_15x,
        spy_wf=spy_wf,
        dsr_1x=dsr_1x,
        dsr_15x=dsr_15x,
        gate=gate,
        artifact=artifact,
        holdout_1x=holdout_1x,
        holdout_15x=holdout_15x,
        holdout_spy=holdout_spy,
    )

    summary_out = {
        "winner": {"model_type": winner.model_type, "hyperparams": winner.hyperparams},
        "pbo": round(float(cpcv_res["pbo"]), 6),
        "n_trials_total": n_trials_total,
        "cpcv_best": cpcv_res["best_summary"],
        "wf_1x": validation_summary["wf_1_0x"],
        "wf_15x": validation_summary["wf_1_5x"],
        "xs_momentum_inv_vol_15x": validation_summary["xs_momentum_inv_vol_1_5x"],
        "cpcv_candidate_summaries": cpcv_res["candidate_summaries"],
        "candidate_oos_15x": candidate_oos_15x,
        "gate": gate,
        "holdout_status": "UNLOCKED_EVALUATED" if gate["passed"] else "LOCKED",
        "holdout_1x": (
            {
                "total_return_pct": holdout_1x["total_return_pct"],
                "net_sharpe": holdout_1x["net_sharpe"],
                "max_drawdown_pct": holdout_1x["max_drawdown_pct"],
                "alpha_pct": round(float(holdout_1x["factor_alpha"]["alpha_pct"]), 4),
                "alpha_tstat": round(float(holdout_1x["factor_alpha"]["alpha_tstat"]), 4),
            }
            if holdout_1x
            else None
        ),
        "holdout_15x": (
            {
                "total_return_pct": holdout_15x["total_return_pct"],
                "net_sharpe": holdout_15x["net_sharpe"],
                "max_drawdown_pct": holdout_15x["max_drawdown_pct"],
                "alpha_pct": round(float(holdout_15x["factor_alpha"]["alpha_pct"]), 4),
                "alpha_tstat": round(float(holdout_15x["factor_alpha"]["alpha_tstat"]), 4),
            }
            if holdout_15x
            else None
        ),
        "artifact_sha256": artifact["artifact_sha256"],
        "scorecard_path": str(scorecard_path),
    }
    print(json.dumps(summary_out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
