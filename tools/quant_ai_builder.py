"""
AI-Driven Quant Portfolio Construction & Company Universe Helpers.
Bridges Markowitz Optimization, 50/200 MA Crossover regime signals,
PortfolioRiskSentry, and PaperTradingEngine for both Quant Lab UI and AI Agents.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from tools.calc.ma_crossover import run_ma_crossover_backtest
from tools.calc.markowitz_opt import TRADING_DAYS_PER_YEAR, run_markowitz_optimization

POPULAR_COMPANIES: Dict[str, str] = {
    "AAPL": "Apple Inc.",
    "MSFT": "Microsoft Corp.",
    "NVDA": "NVIDIA Corp.",
    "GOOGL": "Alphabet Inc.",
    "AMZN": "Amazon.com Inc.",
    "META": "Meta Platforms Inc.",
    "TSLA": "Tesla Inc.",
    "BRK-B": "Berkshire Hathaway",
    "AVGO": "Broadcom Inc.",
    "TSM": "Taiwan Semiconductor",
    "AMD": "Advanced Micro Devices",
    "ASML": "ASML Holding",
    "JPM": "JPMorgan Chase",
    "V": "Visa Inc.",
    "UNH": "UnitedHealth Group",
    "JNJ": "Johnson & Johnson",
    "PG": "Procter & Gamble",
    "KO": "Coca-Cola Co.",
    "XOM": "Exxon Mobil Corp.",
    "COST": "Costco Wholesale",
    "SPY": "SPDR S&P 500 ETF",
    "QQQ": "Invesco QQQ (Nasdaq 100)",
    "TLT": "iShares 20+ Yr Treasury Bond",
    "IEF": "iShares 7-10 Yr Treasury Bond",
    "GLD": "SPDR Gold Shares ETF",
    "VNQ": "Vanguard Real Estate ETF",
    "SMH": "VanEck Semiconductor ETF",
    "TCS.NS": "Tata Consultancy Services",
    "INFY.NS": "Infosys Ltd.",
    "RELIANCE.NS": "Reliance Industries",
}

SUGGESTED_BASKETS: Dict[str, Dict[str, Any]] = {
    "Mega-Cap Tech & AI": {
        "tickers": ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META"],
        "description": "High-growth US technology & AI platform leaders.",
        "period": "3y",
        "max_weight": 0.35,
    },
    "All-Weather Multi-Asset": {
        "tickers": ["SPY", "QQQ", "TLT", "GLD", "IEF", "VNQ"],
        "description": "Cross-asset mix of equities, long/mid Treasuries, gold, and real estate.",
        "period": "3y",
        "max_weight": 0.40,
    },
    "Defensive Value & Income": {
        "tickers": ["JNJ", "PG", "KO", "BRK-B", "XOM", "TLT"],
        "description": "Lower-beta cash-flow compounders paired with Treasury ballast.",
        "period": "3y",
        "max_weight": 0.35,
    },
    "Semiconductors & Compute": {
        "tickers": ["NVDA", "AMD", "AVGO", "TSM", "ASML", "SMH"],
        "description": "AI infrastructure, foundry, lithography, and chipmakers.",
        "period": "3y",
        "max_weight": 0.35,
    },
}

SUGGESTED_MA_TICKERS: List[str] = ["SPY", "QQQ", "NVDA", "AAPL", "MSFT", "GLD", "TLT", "TSLA"]


def format_company_option(ticker: str) -> str:
    sym = ticker.strip().upper()
    name = POPULAR_COMPANIES.get(sym)
    return f"{sym} — {name}" if name else sym


def parse_company_option(option: str) -> str:
    return option.split("—")[0].strip().upper()


def get_company_universe(extra_tickers: Optional[List[str]] = None) -> List[str]:
    merged: List[str] = []
    seen = set()
    for t in list(extra_tickers or []) + list(POPULAR_COMPANIES.keys()):
        sym = str(t).strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            merged.append(sym)
    return merged


def generate_ai_conviction_views(
    prices_df: pd.DataFrame,
    risk_free_rate: float = 0.04,
) -> Tuple[Dict[str, float], Dict[str, str]]:
    """
    Generate quantitative + MA-regime AI conviction views (annualized expected returns)
    for each ticker in `prices_df` without requiring external API calls.

    Combines:
    - Annualized historical drift (mean return)
    - 50/200 MA Crossover trend regime signal (+1 bullish / 0 risk-off) when sufficient history exists
    - Risk-adjusted momentum tilt (clipped to [-0.30, +0.45] annualized)
    """
    clean = prices_df.dropna(how="any")
    returns = clean.pct_change().dropna()
    views: Dict[str, float] = {}
    rationales: Dict[str, str] = {}

    for col in clean.columns:
        series = clean[col]
        r = returns[col]
        ann_ret = float(r.mean() * TRADING_DAYS_PER_YEAR) if len(r) > 0 else risk_free_rate
        ann_vol = float(r.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR)) if len(r) > 1 else 0.20

        if len(series) >= 61:
            mom_60 = float(series.iloc[-1] / series.iloc[-61] - 1.0)
        elif len(series) >= 2:
            mom_60 = float(series.iloc[-1] / series.iloc[0] - 1.0)
        else:
            mom_60 = 0.0

        ma_regime = "Neutral"
        ma_tilt = 0.0
        if len(series) >= 205:
            try:
                bt = run_ma_crossover_backtest(
                    prices=series,
                    ticker=str(col),
                    fast_window=50,
                    slow_window=200,
                    risk_free_rate=risk_free_rate,
                )
                sig = int(bt.timeseries["signal"].iloc[-1])
                if sig == 1:
                    ma_regime = "Golden Cross (Bullish)"
                    ma_tilt = 0.03
                else:
                    ma_regime = "Death Cross (Defensive)"
                    ma_tilt = -0.03
            except Exception:
                pass
        elif len(series) >= 60:
            sma20 = float(series.iloc[-20:].mean())
            sma50 = float(series.iloc[-50:].mean())
            if sma20 > sma50:
                ma_regime = "Short-Term Uptrend (20>50)"
                ma_tilt = 0.02
            else:
                ma_regime = "Short-Term Downtrend (20<50)"
                ma_tilt = -0.02

        mom_tilt = float(np.clip(mom_60 * 0.25, -0.06, 0.08))
        blended_view = float(
            np.clip(
                0.55 * ann_ret + 0.45 * (risk_free_rate + 0.04) + ma_tilt + mom_tilt,
                -0.30,
                0.45,
            )
        )
        views[str(col)] = round(blended_view, 4)
        rationales[str(col)] = (
            f"View {blended_view:+.1%} | Regime: {ma_regime} "
            f"| 60d Mom: {mom_60:+.1%} | Ann. Vol: {ann_vol:.1%}"
        )

    return views, rationales


def ai_construct_portfolio(
    tickers: List[str],
    period: str = "3y",
    total_capital: float = 100000.0,
    risk_free_rate: float = 0.04,
    min_weight: float = 0.0,
    max_weight: float = 0.40,
    cov_method: str = "ledoit_wolf",
    view_confidence: float = 0.35,
    n_simulations: int = 10000,
    use_ai_views: bool = True,
    apply_to_paper_portfolio: bool = False,
    price_loader: Optional[Callable[[List[str], str], pd.DataFrame]] = None,
) -> Dict[str, Any]:
    """
    End-to-end AI Portfolio Construction using Markowitz + Ledoit-Wolf + MA-Regime
    Conviction Views + PortfolioRiskSentry audit, with optional PaperTradingEngine execution.
    """
    clean_tickers = [str(t).strip().upper() for t in tickers if str(t).strip()]
    if len(clean_tickers) < 2:
        raise ValueError("Provide at least 2 tickers to construct a portfolio.")

    if price_loader is not None:
        prices_df = price_loader(clean_tickers, period)
    else:
        from agents.meridian_orchestrator import MeridianMultiAssetOrchestrator

        orch = MeridianMultiAssetOrchestrator()
        prices_df = orch._load_historical_closes(clean_tickers, period=period)

    views: Dict[str, float] = {}
    rationales: Dict[str, str] = {}
    if use_ai_views:
        views, rationales = generate_ai_conviction_views(prices_df, risk_free_rate=risk_free_rate)

    mk_res = run_markowitz_optimization(
        prices=prices_df,
        risk_free_rate=risk_free_rate,
        n_simulations=n_simulations,
        min_weight=min_weight,
        max_weight=max_weight,
        cov_method=cov_method,
        agent_views=views if use_ai_views else None,
        view_confidence=view_confidence,
    )

    from agents.meridian_orchestrator import MeridianMultiAssetOrchestrator

    orch = MeridianMultiAssetOrchestrator()
    risk_audit = orch._audit_weights_with_risk_sentry(
        weights=mk_res.max_sharpe_portfolio.weights,
        prices_df=prices_df,
        portfolio_vol=mk_res.max_sharpe_portfolio.volatility,
    )

    latest_prices = {str(col): float(prices_df[col].iloc[-1]) for col in prices_df.columns}
    allocations: List[Dict[str, Any]] = []
    for sym, w in mk_res.max_sharpe_portfolio.weights.items():
        px = latest_prices.get(sym, 0.0)
        dollars = round(float(total_capital) * float(w), 2)
        shares = round(dollars / px, 4) if px > 0 else 0.0
        allocations.append(
            {
                "ticker": sym,
                "company": POPULAR_COMPANIES.get(sym, sym),
                "weight_pct": round(float(w) * 100.0, 2),
                "allocated_usd": dollars,
                "latest_price": round(px, 2),
                "target_shares": shares,
                "ai_view_pct": round(
                    views.get(sym, float(mk_res.expected_returns.get(sym, 0.0))) * 100.0,
                    2,
                ),
                "rationale": rationales.get(sym, "Historical drift baseline"),
            }
        )

    execution_summary = None
    if apply_to_paper_portfolio:
        from tools.paper_trading import PaperTradingEngine

        engine = PaperTradingEngine()
        placed = []
        for row in allocations:
            if row["weight_pct"] > 0.5 and row["target_shares"] > 0 and row["latest_price"] > 0:
                res = engine.place_order(
                    ticker=row["ticker"],
                    side="BUY",
                    quantity=round(row["target_shares"], 2),
                    order_type="MARKET",
                    current_market_price=row["latest_price"],
                    reason="Quant Lab AI Markowitz Construction",
                )
                placed.append({"ticker": row["ticker"], "result": res})
        execution_summary = {"orders_submitted": len(placed), "details": placed}

    return {
        "tickers": mk_res.tickers,
        "period": period,
        "total_capital": float(total_capital),
        "cov_method": mk_res.cov_method,
        "shrinkage_intensity": mk_res.shrinkage_intensity,
        "max_sharpe_portfolio": {
            "weights": mk_res.max_sharpe_portfolio.weights,
            "expected_return": mk_res.max_sharpe_portfolio.expected_return,
            "volatility": mk_res.max_sharpe_portfolio.volatility,
            "sharpe_ratio": mk_res.max_sharpe_portfolio.sharpe_ratio,
        },
        "min_vol_portfolio": {
            "weights": mk_res.min_vol_portfolio.weights,
            "expected_return": mk_res.min_vol_portfolio.expected_return,
            "volatility": mk_res.min_vol_portfolio.volatility,
            "sharpe_ratio": mk_res.min_vol_portfolio.sharpe_ratio,
        },
        "ai_views": views,
        "ai_rationales": rationales,
        "allocations": allocations,
        "risk_sentry_audit": risk_audit,
        "execution_summary": execution_summary,
        "markowitz_result": mk_res,
    }
