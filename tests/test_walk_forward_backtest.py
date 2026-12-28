"""
tests/test_walk_forward_backtest.py
Comprehensive unit test suite for:
1. WalkForwardSplitter: Zero lookahead bias rolling window generation.
2. calculate_institutional_metrics: Total Return, Benchmark Alpha, Sharpe, Sortino, Calmar, Max Drawdown & Duration, Profit Factor, Win Rate, TCA costs.
3. WalkForwardBacktester:
   - EquityMomentumVolFilter with 4-Moment Cornish-Fisher VaR stops & Half-Kelly sizing.
   - OptionsCreditSpreadCarry with POP_CF hurdle and multi-leg option TCA friction.
   - MeanVarianceQP with rolling Markowitz optimization & turnover friction.
4. AlgoOpportunityScanner:
   - Econometric moments estimation (Mean, Vol, Skew, Excess Kurtosis).
   - Positive expectancy condition (E[PnL] > 0, POP_CF >= 65%).
   - Committee gatekeeper approval and Half-Kelly allocation.
5. BacktestSandbox walk-forward integration.
"""


from tools.calc.walk_forward_backtest import (
    WalkForwardSplitter,
    WalkForwardBacktester,
    AlgoOpportunityScanner,
    calculate_institutional_metrics
)
from tools.backtest import BacktestSandbox


def test_walk_forward_splitter():
    total_days = 360
    train_w = 180
    test_w = 60
    step = 60

    splits = WalkForwardSplitter.split(total_days, train_w, test_w, step)
    assert len(splits) >= 2

    for (tr_s, tr_e), (te_s, te_e) in splits:
        # Check window lengths
        assert tr_e - tr_s == train_w
        assert te_e - te_s == test_w
        # Strictly zero lookahead overlap: test starts exactly when train ends
        assert tr_e == te_s
        assert te_e <= total_days


def test_institutional_metrics_calculation():
    # Construct a sample equity curve with a known drawdown
    # Day 0: 100, Day 1: 110, Day 2: 99 (-10% DD), Day 3: 115, Day 4: 120
    portfolio = [100.0, 110.0, 99.0, 115.0, 120.0]
    benchmark = [100.0, 102.0, 104.0, 106.0, 110.0]
    pnls = [10.0, -11.0, 16.0, 5.0]
    tca = [1.50, 1.50, 1.50, 1.50]

    metrics = calculate_institutional_metrics(
        portfolio_series=portfolio,
        benchmark_series=benchmark,
        risk_free_rate_annual=0.0425,
        trade_pnls=pnls,
        tca_costs=tca
    )

    assert metrics["total_return_pct"] == 20.0
    assert metrics["benchmark_return_pct"] == 10.0
    assert metrics["alpha_pct"] == 10.0
    assert metrics["max_drawdown_pct"] == -10.0
    assert metrics["max_drawdown_duration_days"] >= 1
    assert metrics["total_trades"] == 4
    assert metrics["winning_trades"] == 3
    assert metrics["losing_trades"] == 1
    assert metrics["win_rate_pct"] == 75.0
    assert metrics["total_tca_cost_usd"] == 6.0
    assert metrics["profit_factor"] > 1.0
    assert "sharpe_ratio" in metrics
    assert "sortino_ratio" in metrics
    assert "calmar_ratio" in metrics


def test_equity_momentum_cf_filter_backtest():
    tester = WalkForwardBacktester(initial_capital=1000000.0)
    prices_df = tester.generate_synthetic_data(tickers=["AAPL", "MSFT"], days=360, seed=123)

    result = tester.run_equity_momentum_cf_filter(
        prices_df=prices_df,
        tickers=["AAPL"],
        benchmark="SPY",
        train_window=180,
        test_window=60,
        fast_ma=10,
        slow_ma=30
    )

    assert result["strategy"] == "EquityMomentumVolFilter"
    assert result["initial_capital_usd"] == 1000000.0
    assert result["ending_capital_usd"] > 0
    assert len(result["daily_equity"]) > 100
    assert len(result["daily_dates"]) == len(result["daily_equity"])

    m = result["metrics"]
    assert "total_return_pct" in m
    assert "sharpe_ratio" in m
    assert "sortino_ratio" in m
    assert "calmar_ratio" in m
    assert "max_drawdown_pct" in m
    assert m["total_tca_cost_usd"] >= 0.0

    wfe = result["walk_forward_efficiency"]
    assert "wfe_ratio" in wfe
    assert "robustness_verdict" in wfe
    assert len(result["windows"]) >= 2


def test_options_credit_spread_carry_backtest():
    tester = WalkForwardBacktester(initial_capital=1000000.0)
    prices_df = tester.generate_synthetic_data(tickers=["SPY", "QQQ"], days=360, seed=456)

    result = tester.run_options_credit_spread_carry(
        prices_df=prices_df,
        tickers=["SPY"],
        benchmark="SPY",
        train_window=180,
        test_window=60,
        target_delta=0.20,
        min_pop_cf=0.60
    )

    assert result["strategy"] == "OptionsCreditSpreadCarry"
    assert result["initial_capital_usd"] == 1000000.0
    assert result["ending_capital_usd"] > 0
    assert len(result["trades_log"]) >= 1

    m = result["metrics"]
    assert "total_return_pct" in m
    assert "win_rate_pct" in m
    assert m["total_tca_cost_usd"] > 0.0


def test_walk_forward_qp_portfolio_backtest():
    tester = WalkForwardBacktester(initial_capital=1000000.0)
    prices_df = tester.generate_synthetic_data(tickers=["AAPL", "MSFT", "GOOGL"], days=360, seed=789)

    result = tester.run_walk_forward_qp_portfolio(
        prices_df=prices_df,
        tickers=["AAPL", "MSFT", "GOOGL"],
        benchmark="SPY",
        train_window=180,
        test_window=60,
        max_weight=0.50
    )

    assert result["strategy"] == "MeanVarianceQP"
    assert result["initial_capital_usd"] == 1000000.0
    assert result["ending_capital_usd"] > 0
    assert len(result["windows"]) >= 2
    for win in result["windows"]:
        assert "weights" in win
        # Weights should sum to approx 100%
        total_w = sum(win["weights"].values())
        assert 95.0 <= total_w <= 105.0


def test_algo_opportunity_scanner():
    scanner = AlgoOpportunityScanner()
    res = scanner.scan_ticker("NVDA", lookback_days=90)

    assert res["ticker"] == "NVDA"
    assert res["spot_price"] > 0
    assert res["annualized_vol_pct"] > 0
    assert "skewness" in res
    assert "excess_kurtosis" in res
    assert "cf_var_99_daily_pct" in res
    assert res["pop_cf_pct"] >= 50.0
    assert res["half_kelly_allocation_pct"] > 0
    assert res["tca_cost_usd"] > 0
    assert res["committee_verdict"] in [
        "APPROVED", "REJECTED_NEGATIVE_EXPECTANCY", "REJECTED_EXCESS_TAIL_RISK"
    ]

    # Test universe scanning
    opps = scanner.scan_universe(tickers=["AAPL", "MSFT", "NVDA"], min_pop_cf=0.60)
    assert isinstance(opps, list)
    if opps:
        # Check sorted descending by expected PnL
        for i in range(len(opps) - 1):
            assert opps[i]["expected_pnl_usd"] >= opps[i + 1]["expected_pnl_usd"]


def test_backtest_sandbox_walk_forward_wrapper():
    sandbox = BacktestSandbox()
    res = sandbox.run_walk_forward_backtest(
        tickers=["AAPL"],
        strategy="EquityMomentumVolFilter",
        benchmark="SPY",
        train_window=180,
        test_window=60
    )
    assert "metrics" in res
    assert res["initial_capital_usd"] == 1000000.0
    assert "walk_forward_efficiency" in res

    opps = sandbox.scan_algo_opportunities(tickers=["AAPL", "MSFT"], min_pop_cf=0.60)
    assert isinstance(opps, list)


def test_wfe_ratio_insufficient_is_edge_and_bounds():
    from tools.calc.walk_forward_backtest import _compute_walk_forward_efficiency

    low_is = _compute_walk_forward_efficiency([0.01], [-4.73])
    assert low_is["wfe_ratio"] is None
    assert low_is["wfe_status"] == "INSUFFICIENT_IS_EDGE"
    assert low_is["robustness_verdict"] == "INSUFFICIENT_IS_EDGE"
    assert low_is["sharpe_decay"] == -4.74
    assert low_is["oos_positive_folds_pct"] == 0.0

    edge_boundary = _compute_walk_forward_efficiency([0.249], [1.0])
    assert edge_boundary["wfe_ratio"] is None
    assert edge_boundary["wfe_status"] == "INSUFFICIENT_IS_EDGE"

    valid = _compute_walk_forward_efficiency([1.0, 1.0], [0.8, -0.2])
    assert valid["wfe_ratio"] == 0.3
    assert valid["wfe_status"] == "VALID"
    assert valid["robustness_verdict"] == "POTENTIAL_OVERFIT"
    assert valid["sharpe_decay"] == -0.7
    assert valid["oos_positive_folds_pct"] == 50.0

    clamped_hi = _compute_walk_forward_efficiency([0.5], [3.0])
    assert clamped_hi["wfe_ratio"] == 2.0
    assert clamped_hi["robustness_verdict"] == "ROBUST_EDGE"

    clamped_lo = _compute_walk_forward_efficiency([0.5], [-3.0])
    assert clamped_lo["wfe_ratio"] == -2.0


def test_wfe_threshold_applied_across_all_three_classic_strategies():
    tester = WalkForwardBacktester(initial_capital=1000000.0)
    # Build downward-drifting series so avg_is < 0.25 across classic strategies
    dates = __import__("pandas").date_range("2024-01-01", periods=300, freq="B")
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(7)
    base = 200.0 * np.cumprod(1.0 + rng.normal(-0.002, 0.012, size=len(dates)))
    alt = 150.0 * np.cumprod(1.0 + rng.normal(-0.002, 0.014, size=len(dates)))
    spy = 400.0 * np.cumprod(1.0 + rng.normal(-0.001, 0.010, size=len(dates)))
    df = pd.DataFrame({"AAA": base, "BBB": alt, "SPY": spy}, index=dates)

    for res in (
        tester.run_equity_momentum_cf_filter(df, ["AAA"], train_window=180, test_window=60),
        tester.run_options_credit_spread_carry(df, ["AAA"], train_window=180, test_window=60),
        tester.run_walk_forward_qp_portfolio(df, ["AAA", "BBB"], train_window=180, test_window=60),
    ):
        wfe = res["walk_forward_efficiency"]
        assert wfe["wfe_ratio"] is None
        assert wfe["wfe_status"] == "INSUFFICIENT_IS_EDGE"
        assert "sharpe_decay" in wfe
        assert "oos_positive_folds_pct" in wfe


def test_calculate_institutional_metrics_with_rf_series():
    import pandas as pd

    dates = pd.date_range("2025-01-01", periods=6, freq="B")
    port = pd.Series([100.0, 101.0, 102.0, 103.0, 104.0, 105.0], index=dates)
    low_rf = pd.Series([0.0] * 6, index=dates)
    high_rf = pd.Series([0.50] * 6, index=dates)

    m_low = calculate_institutional_metrics(port, rf_series=low_rf)
    m_high = calculate_institutional_metrics(port, rf_series=high_rf)
    m_default = calculate_institutional_metrics(port)

    assert m_low["sharpe_ratio"] > m_default["sharpe_ratio"] > m_high["sharpe_ratio"]

    # Positional array fallback matches Series index alignment
    m_pos = calculate_institutional_metrics(port.tolist(), rf_series=pd.Series([0.0] * 5))
    assert m_pos["sharpe_ratio"] == m_low["sharpe_ratio"]


def test_autopilot_walk_forward_custom_tickers_zero_lookahead_and_open_close_exec(monkeypatch):
    import datetime
    from zoneinfo import ZoneInfo
    import numpy as np
    import pandas as pd
    from tools.auto_portfolio_manager import AutoPortfolioManager, DEFAULT_LONG_CANDIDATES
    from tools.calc.walk_forward_backtest import WalkForwardBacktester

    custom_sym = "ZZZQ"
    assert custom_sym not in DEFAULT_LONG_CANDIDATES

    et_tz = ZoneInfo("America/New_York")
    idx = pd.date_range(end=datetime.datetime(2026, 12, 16, 16, 0, tzinfo=et_tz), periods=130, freq="B")

    def _build_df(seed: int, drift: float, start: float) -> pd.DataFrame:
        rng = np.random.default_rng(seed)
        c = [start]
        for s in rng.normal(drift, 0.008, size=len(idx) - 1):
            c.append(max(5.0, c[-1] * (1.0 + float(s))))
        c_arr = np.asarray(c, dtype=float)
        o_arr = c_arr * 0.999
        return pd.DataFrame(
            {
                "Open": o_arr,
                "High": np.maximum(o_arr, c_arr) * 1.005,
                "Low": np.minimum(o_arr, c_arr) * 0.995,
                "Close": c_arr,
                "Volume": np.full(len(idx), 2_000_000.0),
            },
            index=idx,
        )

    base_custom = _build_df(101, 0.0035, 100.0)
    spy_df = _build_df(202, 0.0004, 480.0)

    # Spike Close on the very first OOS bar (d_idx == 100) without changing its Open.
    first_oos_idx = 100
    target_close_val = float(base_custom["Close"].iloc[first_oos_idx]) * 10.0
    spiked_custom = base_custom.copy()
    spiked_custom.iloc[first_oos_idx, spiked_custom.columns.get_loc("Close")] = target_close_val
    spiked_custom.iloc[first_oos_idx, spiked_custom.columns.get_loc("High")] = target_close_val

    seen_calls = []
    orig_scan = AutoPortfolioManager.scan_opportunities

    def _spy_scan(self, *args, **kwargs):
        dmap = kwargs.get("ohlcv_daily_map") or {}
        seen_calls.append({
            "long_candidates": list(kwargs.get("long_candidates") or []),
            "short_candidates": list(kwargs.get("short_candidates") or []),
            "max_close": (
                float(dmap[custom_sym]["Close"].max())
                if custom_sym in dmap and not dmap[custom_sym].empty
                else None
            ),
            "last_date": (
                dmap[custom_sym].index[-1]
                if custom_sym in dmap and not dmap[custom_sym].empty
                else None
            ),
        })
        return orig_scan(self, *args, **kwargs)

    monkeypatch.setattr(AutoPortfolioManager, "scan_opportunities", _spy_scan)

    wf = WalkForwardBacktester(initial_capital=200_000.0)
    res_base = wf.run_autopilot_walk_forward(
        tickers=[custom_sym],
        benchmark="SPY",
        train_window=100,
        test_window=10,
        step_days=10,
        ohlcv_map={custom_sym: base_custom, "SPY": spy_df},
        allow_synthetic_fallback=False,
    )
    first_call_base = seen_calls[0]
    assert first_call_base["long_candidates"] == [custom_sym]
    assert first_call_base["short_candidates"] == []
    assert first_call_base["last_date"] == idx[first_oos_idx - 1]
    assert first_call_base["last_date"] < idx[first_oos_idx]

    # Verify benchmark_is_sharpe vs is_sharpe labeling
    w0 = res_base["windows"][0]
    assert "benchmark_is_sharpe" in w0 and isinstance(w0["benchmark_is_sharpe"], float)
    assert w0["is_sharpe"] is None
    assert res_base["walk_forward_efficiency"]["is_sharpe_basis"] == "benchmark_equal_weight_universe"
    assert "benchmark_is_avg_sharpe" in res_base["walk_forward_efficiency"]

    # Re-run on spiked Close for first OOS bar: signal slice on first OOS bar must be identical!
    seen_calls.clear()
    wf.run_autopilot_walk_forward(
        tickers=[custom_sym],
        benchmark="SPY",
        train_window=100,
        test_window=10,
        step_days=10,
        ohlcv_map={custom_sym: spiked_custom, "SPY": spy_df},
        allow_synthetic_fallback=False,
    )
    assert seen_calls[0]["max_close"] == first_call_base["max_close"]
    assert seen_calls[0]["max_close"] < target_close_val


def test_verify_research_lake_checks_invariants(tmp_path):
    import pandas as pd
    from scripts.build_research_lake import ETF_UNIVERSE, verify_research_lake

    dates = pd.date_range("2024-01-02", periods=3, freq="B")
    etf_rows = [
        {
            "date": d,
            "symbol": sym,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 1000.0,
            "source": "alpaca_sip",
        }
        for sym in ETF_UNIVERSE
        for d in dates
    ]
    pd.DataFrame(etf_rows).to_parquet(tmp_path / "etf_daily.parquet", index=False)
    pd.DataFrame({"date": dates, "DGS3MO": [4.5, 4.51, 4.49], "VIXCLS": [14.0, 14.5, 13.8]}).to_parquet(
        tmp_path / "macro_daily.parquet", index=False
    )
    pd.DataFrame(
        {"date": dates, "Mkt-RF": [0.001, -0.002, 0.003], "SMB": [0.0, 0.001, -0.001], "HML": [0.0, 0.0, 0.001], "RF": [0.0002, 0.0002, 0.0002], "Mom": [0.001, 0.0, -0.001]}
    ).to_parquet(tmp_path / "ff_factors_daily.parquet", index=False)

    assert verify_research_lake(tmp_path)["ok"] is True

    # Break price positivity and verify failure
    bad = pd.DataFrame(etf_rows)
    bad.loc[0, "close"] = 0.0
    bad.to_parquet(tmp_path / "etf_daily.parquet", index=False)
    bad_res = verify_research_lake(tmp_path)
    assert bad_res["ok"] is False
    assert any("non-positive" in e for e in bad_res["errors"])
