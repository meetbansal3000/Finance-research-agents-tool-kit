"""
tools/gs_quant_bridge.py - Goldman Sachs gs-quant Bridge
Provides local offline quantitative risk & econometrics via `gs_quant.timeseries`
without requiring Marquee API credentials, plus optional Marquee session detection
and a pure-NumPy/Pandas fallback when `gs_quant` is not installed.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Union

import numpy as np
import pandas as pd

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from tools.ledger import ProvenanceLedger

try:
    import gs_quant  # noqa: F401
    import gs_quant.timeseries as gs_ts
    from gs_quant.session import GsSession

    _GS_QUANT_AVAILABLE = True
    _GS_QUANT_IMPORT_ERROR: Optional[str] = None
except Exception as exc:  # pragma: no cover - depends on optional gs-quant install
    gs_ts = None  # type: ignore[assignment]
    GsSession = None  # type: ignore[assignment,misc]
    _GS_QUANT_AVAILABLE = False
    _GS_QUANT_IMPORT_ERROR = str(exc)


class GsQuantBridge:
    """Bridge to Goldman Sachs `gs_quant` for local timeseries risk analytics."""

    ENGINE_LOCAL = "GS_QUANT_TIMESERIES_LOCAL"
    ENGINE_FALLBACK = "NUMPY_FALLBACK"

    def __init__(self) -> None:
        self._available = _GS_QUANT_AVAILABLE
        self._import_error = _GS_QUANT_IMPORT_ERROR

    def is_available(self) -> bool:
        """Return True if `gs_quant` and `gs_quant.timeseries` are importable."""
        return bool(self._available and gs_ts is not None)

    def is_marquee_authenticated(self) -> bool:
        """Return True if a Marquee GsSession is active or credentials are configured."""
        if self._available and GsSession is not None:
            try:
                if getattr(GsSession, "current_is_set", False):
                    return True
            except Exception:
                pass
        client_id = os.environ.get("GS_CLIENT_ID", "").strip()
        client_secret = os.environ.get("GS_CLIENT_SECRET", "").strip()
        return bool(client_id and client_secret)

    @staticmethod
    def _normalize_price_series(
        values: Union[pd.Series, List[float], np.ndarray],
        name: str = "return",
    ) -> pd.Series:
        """Convert closes to a clean float pd.Series with a DatetimeIndex."""
        if isinstance(values, pd.Series):
            s = pd.to_numeric(values, errors="coerce").dropna().astype(float)
            if not isinstance(s.index, pd.DatetimeIndex):
                if pd.api.types.is_integer_dtype(s.index):
                    raise ValueError("Integer index")
                idx = pd.to_datetime(s.index, errors="coerce")
                if idx.isna().any():
                    raise ValueError("NaT in index")
                s = s.copy()
                s.index = idx
            s = s.sort_index()
            s.name = name
            return s

        arr = np.asarray(values, dtype=float)
        arr = arr[np.isfinite(arr)]
        idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=len(arr))
        return pd.Series(arr, index=idx, name=name)

    @staticmethod
    def _last_finite(series: pd.Series, default: float = 0.0) -> float:
        """Extract the last finite float from a pd.Series, or return default."""
        if series is None or len(series) == 0:
            return float(default)
        clean = pd.to_numeric(series, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
        if clean.empty:
            return float(default)
        return float(clean.iloc[-1])

    def analyze_return_series(
        self,
        closes: Union[pd.Series, List[float], np.ndarray],
        benchmark_closes: Optional[Union[pd.Series, List[float], np.ndarray]] = None,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> Dict[str, Any]:
        """
        Compute annualized volatility, Sharpe ratio, max drawdown, 20d rolling vol,
        95% daily VaR, and optional beta/correlation vs benchmark using `gs_quant.timeseries`.
        Works 100% offline without Marquee credentials.
        """
        try:
            series = self._normalize_price_series(closes, name="close")
        except Exception:
            arr = np.asarray(closes, dtype=float)
            arr = arr[np.isfinite(arr)]
            idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=len(arr))
            series = pd.Series(arr, index=idx, name="close")

        n_obs = int(len(series))
        marquee_auth = self.is_marquee_authenticated()

        if n_obs < 2:
            return {
                "annualized_vol_pct": 0.0,
                "sharpe_ratio": 0.0,
                "max_drawdown_pct": 0.0,
                "rolling_vol_20d_pct": 0.0,
                "var_95_daily_pct": 0.0,
                "beta_vs_benchmark": None,
                "correlation_vs_benchmark": None,
                "engine_tag": self.ENGINE_LOCAL if self.is_available() else self.ENGINE_FALLBACK,
                "observations": n_obs,
                "marquee_authenticated": marquee_auth,
            }

        beta_vs_benchmark: Optional[float] = None
        correlation_vs_benchmark: Optional[float] = None

        if self.is_available():
            engine_tag = self.ENGINE_LOCAL
            rets = gs_ts.returns(series).replace([np.inf, -np.inf], np.nan).dropna()
            full_window = gs_ts.Window(n_obs, 0)

            ann_vol = self._last_finite(gs_ts.volatility(series, w=full_window), default=0.0)
            roll_w = min(21, max(2, n_obs - 1))
            rolling_vol_20d_pct = self._last_finite(
                gs_ts.volatility(series, w=gs_ts.Window(roll_w, 0)),
                default=ann_vol,
            )
            sharpe_val = self._last_finite(
                gs_ts.sharpe_ratio(series, w=full_window, curve_type=gs_ts.CurveType.EXCESS_RETURNS),
                default=0.0,
            )
            mdd_val = self._last_finite(gs_ts.max_drawdown(series, w=full_window), default=0.0)
            max_drawdown_pct = abs(float(mdd_val)) * 100.0 if abs(float(mdd_val)) <= 1.0 else abs(float(mdd_val))

            rets_np = rets.to_numpy(dtype=float) if len(rets) > 0 else np.array([0.0], dtype=float)
            var_95_daily_pct = abs(float(np.percentile(rets_np, 5))) * 100.0

            if benchmark_closes is not None:
                try:
                    bench = self._normalize_price_series(benchmark_closes, name="benchmark")
                except Exception:
                    b_arr = np.asarray(benchmark_closes, dtype=float)
                    b_arr = b_arr[np.isfinite(b_arr)]
                    b_idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=len(b_arr))
                    bench = pd.Series(b_arr, index=b_idx, name="benchmark")
                aligned = pd.concat([series.rename("asset"), bench.rename("bench")], axis=1).dropna()
                if len(aligned) >= 5:
                    bw = gs_ts.Window(len(aligned), 0)
                    beta_series = gs_ts.beta(aligned["asset"], aligned["bench"], w=bw)
                    beta_raw = self._last_finite(beta_series, default=np.nan)
                    if np.isfinite(beta_raw):
                        beta_vs_benchmark = round(float(beta_raw), 4)
                    corr_series = gs_ts.correlation(aligned["asset"], aligned["bench"], w=bw)
                    corr_raw = self._last_finite(corr_series, default=np.nan)
                    if np.isfinite(corr_raw):
                        correlation_vs_benchmark = round(float(corr_raw), 4)
        else:
            engine_tag = self.ENGINE_FALLBACK
            rets = series.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
            if len(rets) >= 2:
                std_d = float(rets.std(ddof=1))
                mean_d = float(rets.mean())
                ann_vol = std_d * float(np.sqrt(252.0)) * 100.0
                sharpe_val = (mean_d * 252.0) / max(std_d * float(np.sqrt(252.0)), 1e-12)
                roll_tail = rets.tail(20)
                rolling_vol_20d_pct = (
                    float(roll_tail.std(ddof=1)) * float(np.sqrt(252.0)) * 100.0
                    if len(roll_tail) >= 2
                    else ann_vol
                )
                var_95_daily_pct = abs(float(np.percentile(rets.to_numpy(dtype=float), 5))) * 100.0
            else:
                ann_vol = 0.0
                sharpe_val = 0.0
                rolling_vol_20d_pct = 0.0
                var_95_daily_pct = 0.0

            cummax = series.cummax()
            dd = (series / cummax) - 1.0
            max_drawdown_pct = abs(float(dd.min())) * 100.0 if not dd.empty else 0.0

            if benchmark_closes is not None:
                try:
                    bench = self._normalize_price_series(benchmark_closes, name="benchmark")
                except Exception:
                    b_arr = np.asarray(benchmark_closes, dtype=float)
                    b_arr = b_arr[np.isfinite(b_arr)]
                    b_idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=len(b_arr))
                    bench = pd.Series(b_arr, index=b_idx, name="benchmark")
                aligned = pd.concat([series.rename("asset"), bench.rename("bench")], axis=1).dropna()
                if len(aligned) >= 5:
                    a_ret = aligned["asset"].pct_change().dropna()
                    b_ret = aligned["bench"].pct_change().dropna()
                    if len(a_ret) >= 3 and float(b_ret.var(ddof=1)) > 1e-12:
                        beta_vs_benchmark = round(float(a_ret.cov(b_ret) / b_ret.var(ddof=1)), 4)
                    if len(a_ret) >= 3 and float(a_ret.std(ddof=1)) > 1e-12 and float(b_ret.std(ddof=1)) > 1e-12:
                        correlation_vs_benchmark = round(float(a_ret.corr(b_ret)), 4)

        result: Dict[str, Any] = {
            "annualized_vol_pct": round(float(ann_vol), 4),
            "sharpe_ratio": round(float(sharpe_val), 4),
            "max_drawdown_pct": round(float(max_drawdown_pct), 4),
            "rolling_vol_20d_pct": round(float(rolling_vol_20d_pct), 4),
            "var_95_daily_pct": round(float(var_95_daily_pct), 4),
            "beta_vs_benchmark": beta_vs_benchmark,
            "correlation_vs_benchmark": correlation_vs_benchmark,
            "engine_tag": engine_tag,
            "observations": n_obs,
            "marquee_authenticated": marquee_auth,
        }

        if ledger is not None:
            ledger.record(
                tool="tools.gs_quant_bridge.analyze_return_series",
                inputs={"observations": n_obs, "has_benchmark": benchmark_closes is not None},
                output=result,
                raw_value=result["sharpe_ratio"],
                source=f"gs_quant ({engine_tag})",
                notes=(
                    f"Vol={result['annualized_vol_pct']:.2f}%, "
                    f"Sharpe={result['sharpe_ratio']:.2f}, "
                    f"MDD={result['max_drawdown_pct']:.2f}%, "
                    f"VaR95={result['var_95_daily_pct']:.2f}%"
                ),
                source_tag=engine_tag,
            )

        return result

    def evaluate_portfolio_risk_metrics(
        self,
        returns_df: pd.DataFrame,
        weights: Dict[str, float],
        ledger: Optional[ProvenanceLedger] = None,
    ) -> Dict[str, Any]:
        """
        Evaluate portfolio-level risk metrics from an asset daily-returns DataFrame
        and ticker weight mapping using `gs_quant.timeseries`.
        """
        engine_tag = self.ENGINE_LOCAL if self.is_available() else self.ENGINE_FALLBACK
        marquee_auth = self.is_marquee_authenticated()

        if returns_df is None or returns_df.empty or not weights:
            return {
                "annualized_vol_pct": 0.0,
                "sharpe_ratio": 0.0,
                "max_drawdown_pct": 0.0,
                "rolling_vol_20d_pct": 0.0,
                "var_95_daily_pct": 0.0,
                "cvar_95_daily_pct": 0.0,
                "diversification_ratio": 1.0,
                "weights_used": {},
                "observations": 0,
                "engine_tag": engine_tag,
                "marquee_authenticated": marquee_auth,
            }

        common_cols = [col for col in returns_df.columns if col in weights]
        if not common_cols:
            return {
                "annualized_vol_pct": 0.0,
                "sharpe_ratio": 0.0,
                "max_drawdown_pct": 0.0,
                "rolling_vol_20d_pct": 0.0,
                "var_95_daily_pct": 0.0,
                "cvar_95_daily_pct": 0.0,
                "diversification_ratio": 1.0,
                "weights_used": {},
                "observations": 0,
                "engine_tag": engine_tag,
                "marquee_authenticated": marquee_auth,
            }

        df_clean = returns_df[common_cols].apply(pd.to_numeric, errors="coerce").dropna(how="any")
        if df_clean.empty:
            return {
                "annualized_vol_pct": 0.0,
                "sharpe_ratio": 0.0,
                "max_drawdown_pct": 0.0,
                "rolling_vol_20d_pct": 0.0,
                "var_95_daily_pct": 0.0,
                "cvar_95_daily_pct": 0.0,
                "diversification_ratio": 1.0,
                "weights_used": {},
                "observations": 0,
                "engine_tag": engine_tag,
                "marquee_authenticated": marquee_auth,
            }

        raw_w = np.array([float(weights[c]) for c in common_cols], dtype=float)
        total_abs = float(np.sum(np.abs(raw_w)))
        norm_w = raw_w / total_abs if total_abs > 1e-12 else np.full(len(common_cols), 1.0 / len(common_cols))
        weights_used = {c: round(float(w), 6) for c, w in zip(common_cols, norm_w)}

        port_rets = pd.Series(df_clean.to_numpy(dtype=float) @ norm_w, index=df_clean.index, name="portfolio_return")
        if not isinstance(port_rets.index, pd.DatetimeIndex):
            port_rets.index = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=len(port_rets))

        first_dt = port_rets.index[0] - pd.tseries.offsets.BDay(1)
        price_idx = pd.concat([pd.Series([100.0], index=[first_dt]), (1.0 + port_rets).cumprod() * 100.0])

        series_metrics = self.analyze_return_series(price_idx, ledger=None)

        rets_arr = port_rets.to_numpy(dtype=float)
        var_95 = float(np.percentile(rets_arr, 5))
        tail = rets_arr[rets_arr <= var_95]
        cvar_95_daily_pct = abs(float(np.mean(tail))) * 100.0 if len(tail) > 0 else abs(var_95) * 100.0

        indiv_vols = df_clean.std(ddof=1).to_numpy(dtype=float) * float(np.sqrt(252.0)) * 100.0
        weighted_vol_sum = float(np.sum(np.abs(norm_w) * indiv_vols))
        port_vol = float(series_metrics["annualized_vol_pct"])
        diversification_ratio = weighted_vol_sum / max(port_vol, 1e-9) if port_vol > 1e-9 else 1.0

        result: Dict[str, Any] = {
            "annualized_vol_pct": round(float(series_metrics["annualized_vol_pct"]), 4),
            "sharpe_ratio": round(float(series_metrics["sharpe_ratio"]), 4),
            "max_drawdown_pct": round(float(series_metrics["max_drawdown_pct"]), 4),
            "rolling_vol_20d_pct": round(float(series_metrics["rolling_vol_20d_pct"]), 4),
            "var_95_daily_pct": round(abs(var_95) * 100.0, 4),
            "cvar_95_daily_pct": round(cvar_95_daily_pct, 4),
            "diversification_ratio": round(diversification_ratio, 4),
            "weights_used": weights_used,
            "observations": int(len(df_clean)),
            "engine_tag": series_metrics["engine_tag"],
            "marquee_authenticated": series_metrics["marquee_authenticated"],
        }

        if ledger is not None:
            ledger.record(
                tool="tools.gs_quant_bridge.evaluate_portfolio_risk_metrics",
                inputs={"tickers": common_cols, "weights": weights_used, "observations": len(df_clean)},
                output=result,
                raw_value=result["sharpe_ratio"],
                source=f"gs_quant ({result['engine_tag']})",
                notes=(
                    f"Portfolio Vol={result['annualized_vol_pct']:.2f}%, "
                    f"Sharpe={result['sharpe_ratio']:.2f}, "
                    f"MDD={result['max_drawdown_pct']:.2f}%, "
                    f"DivRatio={result['diversification_ratio']:.2f}"
                ),
                source_tag=result["engine_tag"],
            )

        return result
