"""
scripts/run_stage9_ensemble.py
Phase 9B runner: zero-grid-search 50/50 Fixed-Weight Ensemble (`EnsembleAlphaModel`)
combining cross-sectionally standardized `xs_momentum_rule` (`xs_mom_60d`) +
orthogonalized `RidgeAlphaModel(alpha=500.0)` with `dist_50dma > 0` trend gate,
`1 / atr_pct_14d` sizing, and strictly `t-1` `DGS3MO` T-bill cash yield.

Strict Holdout Integrity:
- Evaluates strictly on 2016-2024 (`date <= 2024-12-31`).
- Appends 1 immutable trial for `EnsembleAlphaModel` to `data/lake/experiment_trials.jsonl`
  (unless `--no-log` is supplied for repeatable dry-run checks).
- Checks the 3 pre-registered holdout gates (`CPCV PBO < 0.20`, `Net Total Return (1.5x TCA) > 0%`,
  `Carhart 4-Factor Alpha (1.5x TCA) > 0%`). If ANY gate fails, keeps `holdout_locked=True`,
  never loads/inspects 2025-2026 rows, and leaves `config/local_alpha_weights.json` and
  `reports/holdout_scorecard_2025_2026.md` untouched.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
from typing import Any, Dict, Optional, Tuple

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
    EnsembleAlphaModel,
    ModelCandidate,
    build_model,
    build_training_panel,
    compute_lagged_exec_inputs,
    compute_lagged_features,
    compute_lagged_rf_daily,
    count_experiment_trials,
    evaluate_candidates_cpcv,
    export_model_artifact,
    load_model_artifact,
    log_experiment_trial,
    simulate_portfolio_from_panels,
)
from tools.calc.walk_forward_backtest import calculate_institutional_metrics
from tools.desk_config import DeskV2Config

LOCKED_END = pd.Timestamp("2024-12-31")
HOLDOUT_START = pd.Timestamp("2025-01-01")
INITIAL_CAPITAL = 200_000.0
HORIZON_DAYS = 60
TOP_K = 5
WF_WARMUP_USABLE_DATES = 252
PBO_GATE_MAX = 0.20
TREND_DIST50_MIN = 0.0
INV_VOL_SIZING = True
CPCV_TCA_MULTIPLIER = 1.5


def _load_lake(*, max_date: Optional[pd.Timestamp] = None) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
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
    warmup_usable_dates: int = WF_WARMUP_USABLE_DATES,
) -> Tuple[Dict[pd.Timestamp, pd.Series], pd.Timestamp, pd.Timestamp]:
    usable_dates = np.sort(panel_df["date"].unique())
    if usable_dates.size <= warmup_usable_dates + horizon_days:
        raise ValueError(f"Too few usable dates ({usable_dates.size}) for expanding walk-forward.")

    feat_clean = feat_all_df.dropna(subset=list(FEATURE_NAMES)).copy()
    feat_by_date: Dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(d): grp for d, grp in feat_clean.groupby("date", sort=True)
    }

    eval_dates = [pd.Timestamp(d) for d in usable_dates[warmup_usable_dates:]]
    scores_by_date: Dict[pd.Timestamp, pd.Series] = {}

    for i in range(0, len(eval_dates), max(1, horizon_days)):
        rebal_d = eval_dates[i]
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


def _simulate_daily_portfolio(
    etf_df: pd.DataFrame,
    scores_by_date: Dict[pd.Timestamp, pd.Series],
    ff_df: pd.DataFrame,
    *,
    macro_df: Optional[pd.DataFrame] = None,
    use_tbill_cash: bool = True,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp,
    tca_multiplier: float = 1.5,
    top_k: int = TOP_K,
    horizon_days: int = HORIZON_DAYS,
    inv_vol_sizing: bool = INV_VOL_SIZING,
    initial_capital: float = INITIAL_CAPITAL,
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

    cash_rates = (
        compute_lagged_rf_daily(
            pd.DatetimeIndex(all_dates),
            macro_df=macro_df,
            ff_factors_df=ff_df,
            end_date=eval_end,
        )
        if use_tbill_cash
        else None
    )

    sim = simulate_portfolio_from_panels(
        np.asarray(eval_pos, dtype=int),
        open_w.to_numpy(dtype=float),
        close_w.reindex(index=all_dates, columns=all_syms).to_numpy(dtype=float),
        adv20_w.reindex(index=all_dates, columns=all_syms).fillna(500_000.0).to_numpy(dtype=float),
        atr_pct_w.reindex(index=all_dates, columns=all_syms).fillna(1.5).to_numpy(dtype=float),
        score_mat,
        cash_daily_rates=cash_rates,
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


def _compact_metrics(sim: Dict[str, Any], dsr_res: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    fa = sim["factor_alpha"]
    out = {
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
        "alpha_pct": round(float(fa["alpha_pct"]), 4),
        "alpha_tstat": round(float(fa["alpha_tstat"]), 4),
        "alpha_pvalue": round(float(fa["alpha_pvalue"]), 4),
        "alpha_tstat_hac": round(float(fa["alpha_tstat_hac"]), 4),
        "alpha_pvalue_hac": round(float(fa["alpha_pvalue_hac"]), 4),
        "mkt_beta": round(float(fa["mkt_beta"]), 4),
        "r_squared": round(float(fa["r_squared"]), 4),
        "sharpe_ci_95": [round(float(sim["bootstrap"]["sharpe_ci_low"]), 4), round(float(sim["bootstrap"]["sharpe_ci_high"]), 4)],
        "max_dd_ci_95": [round(float(sim["bootstrap"]["max_drawdown_pct_ci_low"]), 2), round(float(sim["bootstrap"]["max_drawdown_pct_ci_high"]), 2)],
    }
    if dsr_res is not None:
        out["dsr"] = round(float(dsr_res["dsr"]), 6)
        out["expected_max_sharpe"] = round(float(dsr_res["expected_max_sharpe"]), 4)
    return out


def run_stage9(*, log_trial: bool = True) -> Dict[str, Any]:
    trials_log_path = REPO_ROOT / DEFAULT_TRIALS_LOG_REL
    artifact_path = REPO_ROOT / DEFAULT_ARTIFACT_REL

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

    # 2. Zero-grid-search 50/50 Fixed-Weight Ensemble vs its two components on aligned 45-split CPCV.
    ens_candidate = ModelCandidate(
        "ensemble",
        {
            "momentum_weight": 0.5,
            "ridge_weight": 0.5,
            "momentum_feature": "xs_mom_60d",
            "ridge_alpha": 500.0,
        },
    )
    cpcv_candidates = [
        ModelCandidate("xs_momentum_rule", {"feature_name": "xs_mom_60d"}),
        ModelCandidate("ridge", {"alpha": 500.0}),
        ens_candidate,
    ]
    cpcv_res = evaluate_candidates_cpcv(
        train_panel,
        candidates=cpcv_candidates,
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
        trials_log_path=None,  # Log only the single new Ensemble trial below (1 trial max).
        holdout_locked=True,
    )

    ens_cpcv_summary = dict(cpcv_res["candidate_summaries"][2])
    ens_cpcv_summary["ensemble_spec"] = "50% xs_z(xs_mom_60d) + 50% xs_z(orthogonalized_ridge_500)"
    ens_cpcv_summary["cash_yield_mode"] = "lagged_t_minus_1_DGS3MO"
    ens_cpcv_summary["cpcv_pbo_vs_components"] = round(float(cpcv_res["pbo"]), 6)

    logged_trial: Optional[Dict[str, Any]] = None
    if log_trial:
        logged_trial = log_experiment_trial(ens_cpcv_summary, trials_log_path)
    n_trials_total = count_experiment_trials(trials_log_path)

    # 3. Expanding-window OOS walk-forward (2017-06-27 to 2024-10-04) at 1.0x and 1.5x TCA + 0% cash counterfactual.
    ens_oos_scores, wf_start, wf_end = _expanding_oos_predictions(
        train_panel,
        feat_locked,
        ens_candidate,
        horizon_days=HORIZON_DAYS,
        warmup_usable_dates=WF_WARMUP_USABLE_DATES,
    )
    ens_wf_1x = _simulate_daily_portfolio(
        etf_locked, ens_oos_scores, ff_locked, macro_df=macro_locked, use_tbill_cash=True,
        eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.0,
    )
    ens_wf_15x = _simulate_daily_portfolio(
        etf_locked, ens_oos_scores, ff_locked, macro_df=macro_locked, use_tbill_cash=True,
        eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.5,
    )
    ens_wf_15x_zero_cash = _simulate_daily_portfolio(
        etf_locked, ens_oos_scores, ff_locked, macro_df=None, use_tbill_cash=False,
        eval_start=wf_start, eval_end=wf_end, tca_multiplier=1.5,
    )

    dsr_1x = compute_deflated_sharpe_ratio(
        ens_wf_1x["net_sharpe"],
        n_trials=n_trials_total,
        n_obs=len(ens_wf_1x["daily_returns"]),
        skewness=ens_wf_1x["skewness"],
        excess_kurtosis=ens_wf_1x["excess_kurtosis"],
    )
    dsr_15x = compute_deflated_sharpe_ratio(
        ens_wf_15x["net_sharpe"],
        n_trials=n_trials_total,
        n_obs=len(ens_wf_15x["daily_returns"]),
        skewness=ens_wf_15x["skewness"],
        excess_kurtosis=ens_wf_15x["excess_kurtosis"],
    )

    # 4. Enforce the 3 pre-registered holdout gates honestly.
    pbo_val = float(cpcv_res["pbo"])
    pbo_pass = bool(pbo_val < PBO_GATE_MAX)
    net_1_5x_pass = bool(ens_wf_15x["total_return_pct"] > 0.0)
    alpha_pass = bool(ens_wf_15x["factor_alpha"]["alpha_pct"] > 0.0)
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
            "pbo": round(pbo_val, 6),
            "net_total_return_1_5x_pct": ens_wf_15x["total_return_pct"],
            "net_sharpe_1_5x": ens_wf_15x["net_sharpe"],
            "carhart_alpha_1_5x_pct": round(float(ens_wf_15x["factor_alpha"]["alpha_pct"]), 4),
            "carhart_alpha_1_5x_tstat": round(float(ens_wf_15x["factor_alpha"]["alpha_tstat"]), 4),
        },
    }

    holdout_status = "LOCKED"
    artifact_sha256: Optional[str] = None
    if gate["passed"]:
        # Only unlock & touch config/local_alpha_weights.json + 2025-2026 holdout if ALL 3 gates pass.
        frozen_model: EnsembleAlphaModel = build_model(
            ens_candidate.model_type,
            ens_candidate.hyperparams,
            feature_names=FEATURE_NAMES,
        )  # type: ignore[assignment]
        frozen_model.fit(
            train_panel[list(FEATURE_NAMES)].to_numpy(dtype=float),
            train_panel["target_fwd_ret"].to_numpy(dtype=float),
        )
        artifact = export_model_artifact(
            frozen_model,
            artifact_path,
            feature_names=FEATURE_NAMES,
            horizon_days=HORIZON_DAYS,
            train_window=cpcv_res["train_window"],
            validation_summary={"pbo": round(pbo_val, 6), "n_trials_total": n_trials_total},
            holdout_gate=gate,
            holdout_locked=False,
            macro_t10y2y_available=bool(train_meta["macro_t10y2y_available"]),
        )
        artifact_sha256 = artifact["artifact_sha256"]
        loaded_model, _ = load_model_artifact(artifact_path, verify_hash=True)
        _ = loaded_model
        holdout_status = "UNLOCKED_READY"

    return {
        "phase": "9B_50_50_fixed_weight_ensemble",
        "train_window": cpcv_res["train_window"],
        "n_trials_logged_run": 1 if logged_trial is not None else 0,
        "trial_id": logged_trial["trial_id"] if logged_trial is not None else None,
        "n_trials_total": n_trials_total,
        "cpcv_pbo": round(pbo_val, 6),
        "cpcv_candidate_summaries": cpcv_res["candidate_summaries"],
        "wf_window": {"start": ens_wf_1x["eval_start"], "end": ens_wf_1x["eval_end"], "n_days": ens_wf_1x["n_days"]},
        "ensemble_wf_1_0x_tbill": _compact_metrics(ens_wf_1x, dsr_1x),
        "ensemble_wf_1_5x_tbill": _compact_metrics(ens_wf_15x, dsr_15x),
        "ensemble_wf_1_5x_zero_cash": _compact_metrics(ens_wf_15x_zero_cash),
        "gate": gate,
        "holdout_locked": not gate["passed"],
        "holdout_status": holdout_status,
        "artifact_sha256": artifact_sha256,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 9B 50/50 Fixed-Weight Ensemble evaluation (2016-2024).")
    parser.add_argument("--no-log", action="store_true", help="Do not append a trial line to experiment_trials.jsonl.")
    args = parser.parse_args()
    out = run_stage9(log_trial=not args.no_log)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
