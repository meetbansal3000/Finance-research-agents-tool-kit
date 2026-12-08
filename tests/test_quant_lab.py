"""
Comprehensive unit and integration tests for Quant Lab:
- tools.calc.markowitz_opt
- tools.calc.ma_crossover
- tools.quant_ai_builder
- tools.quant_lab_ui
- agents.meridian_orchestrator (Quant Lab methods)
- connectors.mcp_server (Quant Lab tools)
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from agents.meridian_orchestrator import MeridianMultiAssetOrchestrator
from connectors.mcp_server import MCP_TOOLS, dispatch_tool
from tools.calc.ma_crossover import (
    MACrossoverResult,
    PerformanceMetrics,
    run_ma_crossover_backtest,
)
from tools.calc.markowitz_opt import (
    MarkowitzResult,
    PortfolioPoint,
    ledoit_wolf_covariance,
    run_markowitz_optimization,
)
from tools.quant_ai_builder import (
    POPULAR_COMPANIES,
    SUGGESTED_BASKETS,
    SUGGESTED_MA_TICKERS,
    ai_construct_portfolio,
    format_company_option,
    generate_ai_conviction_views,
    get_company_universe,
    parse_company_option,
)
from tools.quant_lab_ui import _build_metrics_comparison_df


def _make_synthetic_prices(
    tickers=("AAPL", "MSFT", "TLT", "GLD"),
    n_days: int = 300,
    seed: int = 123,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=n_days)
    drifts = np.linspace(0.0006, 0.0001, len(tickers))
    vols = np.linspace(0.016, 0.008, len(tickers))
    data = {}
    for i, sym in enumerate(tickers):
        rets = rng.normal(loc=drifts[i], scale=vols[i], size=n_days)
        data[sym] = 100.0 * np.cumprod(1.0 + rets)
    return pd.DataFrame(data, index=dates)


def _make_regime_price_series(n_days: int = 260) -> pd.Series:
    """Create a deterministic series that trends down, then up, then down to trigger crossovers."""
    dates = pd.bdate_range("2022-01-03", periods=n_days)
    x = np.arange(n_days, dtype=float)
    # Smooth wave + gentle upward drift so fast/slow SMAs cross multiple times
    prices = 100.0 + 0.08 * x + 18.0 * np.sin(x / 18.0)
    return pd.Series(prices, index=dates, name="SYNTH")


# =============================================================================
# 1. Markowitz Optimization Tests
# =============================================================================


class TestMarkowitzOpt:
    def test_ledoit_wolf_covariance_properties(self):
        rng = np.random.default_rng(7)
        rets = rng.normal(0.0004, 0.012, size=(120, 4))
        cov, delta = ledoit_wolf_covariance(rets)
        assert cov.shape == (4, 4)
        assert np.allclose(cov, cov.T, atol=1e-12)
        eigvals = np.linalg.eigvalsh(cov)
        assert np.all(eigvals >= -1e-12)
        assert 0.0 <= delta <= 1.0

    def test_ledoit_wolf_zero_variance_edge_case(self):
        rets = np.zeros((50, 3))
        cov, delta = ledoit_wolf_covariance(rets)
        assert cov.shape == (3, 3)
        assert np.allclose(cov, 0.0)
        assert delta == 0.0

    @pytest.mark.parametrize("cov_method", ["ledoit_wolf", "sample"])
    def test_run_markowitz_optimization_outputs_and_bounds(self, cov_method):
        prices = _make_synthetic_prices()
        res = run_markowitz_optimization(
            prices=prices,
            risk_free_rate=0.04,
            n_simulations=600,
            min_weight=0.05,
            max_weight=0.50,
            cov_method=cov_method,
            frontier_points=20,
            seed=42,
        )
        assert isinstance(res, MarkowitzResult)
        assert res.tickers == list(prices.columns)
        assert res.cov_method == cov_method
        if cov_method == "ledoit_wolf":
            assert res.shrinkage_intensity is not None
            assert 0.0 <= res.shrinkage_intensity <= 1.0
        else:
            assert res.shrinkage_intensity is None

        for pt in (res.min_vol_portfolio, res.max_sharpe_portfolio):
            assert isinstance(pt, PortfolioPoint)
            w_vals = np.array(list(pt.weights.values()))
            assert np.isclose(w_vals.sum(), 1.0, atol=1e-6)
            assert np.all(w_vals >= 0.05 - 1e-6)
            assert np.all(w_vals <= 0.50 + 1e-6)

        assert res.min_vol_portfolio.volatility <= res.max_sharpe_portfolio.volatility + 1e-6
        assert res.max_sharpe_portfolio.sharpe_ratio >= res.min_vol_portfolio.sharpe_ratio - 1e-6

        assert len(res.simulations) == 600
        for col in ["return", "volatility", "sharpe"] + [f"w_{t}" for t in res.tickers]:
            assert col in res.simulations.columns

        assert not res.efficient_frontier.empty
        assert {"return", "volatility", "sharpe"}.issubset(res.efficient_frontier.columns)

    def test_agent_views_blending_and_seed_reproducibility(self):
        prices = _make_synthetic_prices()
        base = run_markowitz_optimization(prices=prices, n_simulations=200, frontier_points=10, seed=99)
        same = run_markowitz_optimization(prices=prices, n_simulations=200, frontier_points=10, seed=99)
        assert np.allclose(base.simulations["sharpe"], same.simulations["sharpe"])

        views = {"AAPL": 0.40, "TLT": -0.05}
        blended = run_markowitz_optimization(
            prices=prices,
            n_simulations=200,
            frontier_points=10,
            agent_views=views,
            view_confidence=0.5,
            seed=99,
        )
        expected_aapl = 0.5 * float(base.expected_returns["AAPL"]) + 0.5 * 0.40
        assert np.isclose(blended.expected_returns["AAPL"], expected_aapl, atol=1e-9)

    def test_markowitz_validation_errors(self):
        prices = _make_synthetic_prices(tickers=("AAPL", "MSFT"), n_days=40)
        with pytest.raises(ValueError, match="at least 2"):
            run_markowitz_optimization(prices[["AAPL"]])
        with pytest.raises(ValueError, match="at least 30"):
            run_markowitz_optimization(prices.iloc[:20])
        with pytest.raises(ValueError, match="Infeasible weight bounds"):
            run_markowitz_optimization(prices, min_weight=0.0, max_weight=0.4)
        with pytest.raises(ValueError, match="cov_method"):
            run_markowitz_optimization(prices, cov_method="invalid")  # type: ignore[arg-type]


# =============================================================================
# 2. MA Crossover Backtest Tests
# =============================================================================


class TestMACrossover:
    def test_no_lookahead_and_warmup_trimming(self):
        prices = _make_regime_price_series(n_days=260)
        fast_w, slow_w = 10, 40
        res = run_ma_crossover_backtest(
            prices=prices,
            ticker="SYNTH",
            fast_window=fast_w,
            slow_window=slow_w,
            initial_capital=100_000.0,
            slippage_bps=5.0,
            commission_bps=1.0,
            risk_free_rate=0.04,
            cash_earns_rf=False,
        )
        assert isinstance(res, MACrossoverResult)
        assert res.ticker == "SYNTH"
        assert res.cost_bps_per_side == pytest.approx(6.0)
        ts = res.timeseries
        assert len(ts) == len(prices) - slow_w

        # Strict t-1 -> t execution: position[t] must equal signal[t-1]
        assert (ts["position"].iloc[1:].to_numpy() == ts["signal"].iloc[:-1].to_numpy()).all()

        assert isinstance(res.strategy_metrics, PerformanceMetrics)
        assert isinstance(res.benchmark_metrics, PerformanceMetrics)
        assert 0.0 <= res.strategy_metrics.time_in_market <= 1.0
        assert res.benchmark_metrics.time_in_market == pytest.approx(1.0)
        assert res.strategy_metrics.max_drawdown <= 0.0

        assert not res.trades.empty
        assert set(["entry_date", "exit_date", "entry_price", "exit_price", "holding_days", "net_return", "net_pnl", "status"]).issubset(
            res.trades.columns
        )
        assert set(res.trades["status"]).issubset({"CLOSED", "OPEN"})

    def test_transaction_costs_and_cash_rf_effects(self):
        prices = _make_regime_price_series(n_days=260)
        low_cost = run_ma_crossover_backtest(
            prices=prices, ticker="SYNTH", fast_window=10, slow_window=40, slippage_bps=0.0, commission_bps=0.0
        )
        high_cost = run_ma_crossover_backtest(
            prices=prices, ticker="SYNTH", fast_window=10, slow_window=40, slippage_bps=50.0, commission_bps=25.0
        )
        assert low_cost.strategy_metrics.total_trades > 0
        assert high_cost.strategy_metrics.total_return < low_cost.strategy_metrics.total_return

        no_rf = run_ma_crossover_backtest(
            prices=prices, ticker="SYNTH", fast_window=10, slow_window=40, cash_earns_rf=False
        )
        with_rf = run_ma_crossover_backtest(
            prices=prices, ticker="SYNTH", fast_window=10, slow_window=40, cash_earns_rf=True, risk_free_rate=0.05
        )
        if no_rf.strategy_metrics.time_in_market < 1.0:
            assert with_rf.strategy_metrics.total_return > no_rf.strategy_metrics.total_return

    def test_ma_validation_errors(self):
        prices = _make_regime_price_series(n_days=100)
        with pytest.raises(ValueError, match="fast_window < slow_window"):
            run_ma_crossover_backtest(prices, fast_window=50, slow_window=50)
        with pytest.raises(ValueError, match="initial_capital"):
            run_ma_crossover_backtest(prices, fast_window=10, slow_window=30, initial_capital=-100.0)
        with pytest.raises(ValueError, match="Need more than"):
            run_ma_crossover_backtest(prices.iloc[:30], fast_window=10, slow_window=30)


# =============================================================================
# 3. Quant AI Builder Tests
# =============================================================================


class TestQuantAIBuilder:
    def test_universe_and_option_formatting(self):
        assert "AAPL" in POPULAR_COMPANIES
        assert len(SUGGESTED_BASKETS) >= 3
        assert len(SUGGESTED_MA_TICKERS) >= 5

        opt = format_company_option("aapl")
        assert opt == "AAPL — Apple Inc."
        assert parse_company_option(opt) == "AAPL"
        assert format_company_option("CUSTOMX") == "CUSTOMX"

        univ = get_company_universe(["custom1", "AAPL"])
        assert univ[0] == "CUSTOM1"
        assert univ.count("AAPL") == 1

    def test_generate_ai_conviction_views_short_and_long_history(self):
        short_prices = _make_synthetic_prices(n_days=90)
        views_s, rat_s = generate_ai_conviction_views(short_prices)
        assert set(views_s.keys()) == set(short_prices.columns)
        for sym, v in views_s.items():
            assert -0.30 <= v <= 0.45
            assert "Regime:" in rat_s[sym]

        long_prices = _make_synthetic_prices(n_days=250)
        views_l, rat_l = generate_ai_conviction_views(long_prices)
        assert set(views_l.keys()) == set(long_prices.columns)
        assert any(("Golden Cross" in txt or "Death Cross" in txt) for txt in rat_l.values())

    def test_ai_construct_portfolio_with_injected_loader(self):
        prices = _make_synthetic_prices(tickers=("AAPL", "MSFT", "TLT", "GLD"), n_days=250)

        def fake_loader(tickers, period):
            return prices[tickers]

        out = ai_construct_portfolio(
            tickers=["AAPL", "MSFT", "TLT", "GLD"],
            period="3y",
            total_capital=100_000.0,
            min_weight=0.05,
            max_weight=0.50,
            n_simulations=300,
            use_ai_views=True,
            apply_to_paper_portfolio=False,
            price_loader=fake_loader,
        )
        assert out["tickers"] == ["AAPL", "MSFT", "TLT", "GLD"]
        assert len(out["allocations"]) == 4
        total_pct = sum(row["weight_pct"] for row in out["allocations"])
        assert np.isclose(total_pct, 100.0, atol=0.1)
        assert out["risk_sentry_audit"] is not None
        assert out["execution_summary"] is None

        with pytest.raises(ValueError, match="at least 2 tickers"):
            ai_construct_portfolio(tickers=["AAPL"], price_loader=fake_loader)


# =============================================================================
# 4. Quant Lab UI Tests
# =============================================================================


class TestQuantLabUI:
    def test_build_metrics_comparison_df(self):
        prices = _make_regime_price_series(n_days=260)
        bt = run_ma_crossover_backtest(
            prices=prices, ticker="SYNTH", fast_window=10, slow_window=40
        )
        df = _build_metrics_comparison_df(bt)
        assert list(df.columns) == ["Metric", "MA Crossover Strategy", "Buy & Hold Benchmark"]
        assert "Market Exposure" in df["Metric"].values
        assert len(df) == 11

    def test_render_quant_lab_apptest_no_exceptions(self):
        from streamlit.testing.v1 import AppTest

        def _app():
            import numpy as np
            import pandas as pd
            from tools.quant_lab_ui import render_quant_lab

            def fake_loader(tickers, period="3y"):
                rng = np.random.default_rng(42)
                dates = pd.bdate_range("2022-01-03", periods=260)
                data = {
                    t: 100.0 * np.cumprod(1.0 + rng.normal(0.0004, 0.012, size=260))
                    for t in tickers
                }
                return pd.DataFrame(data, index=dates)

            render_quant_lab(price_loader=fake_loader, available_tickers=["AAPL", "MSFT", "SPY", "TLT"])

        at = AppTest.from_function(_app)
        at.run(timeout=30)
        assert not at.exception


# =============================================================================
# 5. Meridian Orchestrator & MCP Server Integration Tests
# =============================================================================


class TestOrchestratorAndMCPQuantLab:
    def test_orchestrator_markowitz_and_ma_crossover(self):
        orch = MeridianMultiAssetOrchestrator()
        prices = _make_synthetic_prices(tickers=("AAPL", "MSFT", "TLT"), n_days=120)

        mk = orch.run_markowitz_optimization(
            prices=prices,
            n_simulations=200,
            frontier_points=10,
            enforce_risk_sentry=True,
        )
        assert mk["tickers"] == ["AAPL", "MSFT", "TLT"]
        assert "max_sharpe_portfolio" in mk
        assert "min_vol_portfolio" in mk
        assert "risk_sentry_audit" in mk
        assert mk["provenance_ledger_id"]

        mk_bypass = orch.run_markowitz_optimization(
            prices=prices,
            n_simulations=100,
            frontier_points=10,
            enforce_risk_sentry=False,
        )
        assert mk_bypass["risk_sentry_audit"] == {"status": "BYPASSED"}

        with pytest.raises(ValueError, match="Either 'prices' or 'tickers'"):
            orch.run_markowitz_optimization()

        series = _make_regime_price_series(n_days=120)
        ma = orch.run_ma_crossover_backtest(
            ticker="SYNTH",
            prices=series,
            fast_window=10,
            slow_window=30,
        )
        assert ma["ticker"] == "SYNTH"
        assert "strategy_metrics" in ma
        assert "benchmark_metrics" in ma
        assert "timeseries_summary" in ma
        assert ma["provenance_ledger_id"]

    def test_mcp_server_quant_lab_tools(self):
        tool_names = {t["name"] for t in MCP_TOOLS}
        assert "run_markowitz_optimization" in tool_names
        assert "run_ma_crossover_backtest" in tool_names

        prices = _make_synthetic_prices(tickers=("AAPL", "MSFT", "TLT"), n_days=90)
        mk_res = dispatch_tool(
            "run_markowitz_optimization",
            {
                "prices": prices.to_dict(orient="list"),
                "n_simulations": 150,
                "frontier_points": 10,
                "enforce_risk_sentry": False,
            },
        )
        assert mk_res["tickers"] == ["AAPL", "MSFT", "TLT"]
        assert "max_sharpe_portfolio" in mk_res

        series = _make_regime_price_series(n_days=100)
        ma_res = dispatch_tool(
            "run_ma_crossover_backtest",
            {
                "ticker": "SYNTH",
                "prices": series.tolist(),
                "fast_window": 10,
                "slow_window": 30,
            },
        )
        assert ma_res["ticker"] == "SYNTH"
        assert "strategy_metrics" in ma_res
