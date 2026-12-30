"""
connectors/mcp_server.py - Model Context Protocol (MCP) Server
Standard JSON-RPC 2.0 / MCP Server over stdio connecting the Meridian Financial
Research Workstation, Quantitative Desks, Probability Simulator, and $1,000,000
Paper Trading Engine to external AI clients (Claude Desktop, Claude Code, Cursor, Windsurf, Roo Code).
"""

import asyncio
import concurrent.futures
import datetime
import importlib
import inspect
import json
import math
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools.ticker_search import lookup_primary_ticker, search_company_tickers
from tools.multi_asset_data import MultiAssetDataEngine
from tools.calc.derivatives_math import BlackScholesEngine
from tools.calc.probability_simulator import (
    EconometricProbabilitySimulator,
    cornish_fisher_quantile
)
from tools.paper_trading import get_paper_trading_engine, INITIAL_PORTFOLIO_CASH
from agents.meridian_orchestrator import MeridianMultiAssetOrchestrator
from terminal.cache import SQLiteTTLCache
from terminal.config import get_config as get_terminal_config
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub, normalize_symbol as normalize_terminal_symbol
from terminal.providers.alpaca_feed import AlpacaMarketProvider
from terminal.providers.edgar_provider import EdgarProvider
from terminal.providers.fred_provider import FredProvider
from terminal.research_bridge import ResearchBridge, verify_signal_hash
from tools.ledger import ProvenanceLedger, resolve_ledger_refs
from tools.promotion_scorecard import evaluate_promotion_scorecard
import yfinance as yf

try:
    from tools.promotion_scorecard import PaperShadowEvaluator
except ImportError:  # pragma: no cover - optional until Phase 10A lands
    PaperShadowEvaluator = None  # type: ignore[assignment]

KiteCLIClient: Any = None
HybridIndiaMarketService: Any = None

_ORIG_DEPS: Dict[str, Any] = {
    "SQLiteTTLCache": SQLiteTTLCache,
    "get_terminal_config": get_terminal_config,
    "DeskBridge": DeskBridge,
    "MarketHub": MarketHub,
    "AlpacaMarketProvider": AlpacaMarketProvider,
    "EdgarProvider": EdgarProvider,
    "FredProvider": FredProvider,
    "ResearchBridge": ResearchBridge,
    "evaluate_promotion_scorecard": evaluate_promotion_scorecard,
    "PaperShadowEvaluator": PaperShadowEvaluator,
    "KiteCLIClient": KiteCLIClient,
    "HybridIndiaMarketService": HybridIndiaMarketService,
}

READ_ONLY_MERIDIAN_TOOLS = (
    "meridian_get_desk_risk_state",
    "meridian_get_market_bars",
    "meridian_get_sec_financials",
    "meridian_get_macro_snapshot",
    "meridian_get_research_signal",
    "meridian_get_promotion_scorecard",
    "kite_doctor_status",
    "india_market_quote",
    "kite_search_instruments",
    "kite_portfolio_snapshot",
    "kite_option_chain",
    "nyse_imbalance_snapshot",
    "nyse_imbalance_symbol",
    "nyse_clearing_price_calc",
    "related_companies_network",
)


# =============================================================================
# TOOL DEFINITIONS & SCHEMAS (Model Context Protocol Standard)
# =============================================================================

MCP_TOOLS = [
    {
        "name": "resolve_ticker",
        "description": "Intelligently resolves informal company names (e.g. 'micron', 'apple', 'nvidia', 'tesla') or ticker symbols (e.g. 'MU', 'AAPL', 'NVDA') to official market symbols, live quotes, ATM options strikes, and real-time implied volatility.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Company name or ticker symbol to resolve (e.g. 'apple', 'micron', 'MU', 'NVDA', 'BTC-USD')"
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "get_live_quote",
        "description": "Fetches real-time market quote (last price, day change, day change %, volume, currency, timestamp) for any stock, ETF, crypto (e.g. 'BTC-USD'), or commodity/futures (e.g. 'CL=F', 'GC=F').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Ticker symbol (e.g. 'AAPL', 'MU', 'BTC-USD', 'ES=F', 'GC=F')"
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "get_options_chain",
        "description": "Fetches live options expiration chains, strikes, bid/ask spreads, open interest, volume, put-call ratio (PCR), and implied volatility for any equity or ETF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Underlying equity or ETF ticker (e.g. 'AAPL', 'NVDA', 'SPY')"
                },
                "expiration": {
                    "type": "string",
                    "description": "Optional ISO expiration date (YYYY-MM-DD). If omitted, selects nearest active monthly expiry."
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "calculate_options_greeks",
        "description": "Calculates institutional Black-Scholes fair value and first/second-order Greeks (Delta, Gamma, Theta, Vega, Rho, Vanna, Volga) for a specific call or put option contract.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spot": {
                    "type": "number",
                    "description": "Current price of the underlying asset in USD"
                },
                "strike": {
                    "type": "number",
                    "description": "Option strike price in USD"
                },
                "dte": {
                    "type": "integer",
                    "description": "Calendar days to expiration"
                },
                "iv": {
                    "type": "number",
                    "description": "Implied volatility as decimal (e.g. 0.35 for 35%)"
                },
                "r": {
                    "type": "number",
                    "description": "Annualized risk-free interest rate (default: 0.045 for 4.5%)",
                    "default": 0.045
                },
                "option_type": {
                    "type": "string",
                    "enum": ["call", "put"],
                    "description": "Option type: 'call' or 'put'",
                    "default": "call"
                }
            },
            "required": ["spot", "strike", "dte", "iv"]
        }
    },
    {
        "name": "analyze_options_strategy",
        "description": "Evaluates multi-leg options strategies (Iron Condor, Straddle, Strangle, Bull Call Spread, Bear Put Spread, Collar, Covered Call). Returns net debit/credit, max profit, max loss, breakeven points, risk/reward ratio, and strategic payoff curve.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Underlying asset ticker symbol"
                },
                "spot": {
                    "type": "number",
                    "description": "Current spot price in USD"
                },
                "legs": {
                    "type": "array",
                    "description": "List of strategy legs",
                    "items": {
                        "type": "object",
                        "properties": {
                            "strike": {"type": "number"},
                            "option_type": {"type": "string", "enum": ["call", "put", "stock"]},
                            "side": {"type": "string", "enum": ["buy", "sell"]},
                            "premium": {"type": "number"},
                            "quantity": {"type": "number", "default": 1.0},
                            "dte": {"type": "integer", "default": 30}
                        },
                        "required": ["strike", "option_type", "side", "premium"]
                    }
                }
            },
            "required": ["symbol", "spot", "legs"]
        }
    },
    {
        "name": "simulate_econometric_probability",
        "description": "Runs quantitative econometric simulations conforming to Black-Scholes and Bloomberg OVME standards: Log-normal PDF/CDF probability cones (+/- 1, 2, 3 sigma), probability of reaching or touching price targets (hitting time / barrier touch), options probability of profit (POP), and Cornish-Fisher skewness/kurtosis-adjusted VaR/CVaR.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["pdf_cdf", "single_stock", "options_strategy", "cornish_fisher"],
                    "description": "Simulation mode to run"
                },
                "spot": {
                    "type": "number",
                    "description": "Current underlying spot price"
                },
                "dte": {
                    "type": "integer",
                    "description": "Days to expiration horizon",
                    "default": 30
                },
                "volatility": {
                    "type": "number",
                    "description": "Annualized volatility as decimal (e.g. 0.25)",
                    "default": 0.25
                },
                "target_price": {
                    "type": "number",
                    "description": "Target price for single-stock probability simulation"
                },
                "drift": {
                    "type": "number",
                    "description": "Expected annualized drift / return",
                    "default": 0.045
                },
                "lower_barrier": {
                    "type": "number",
                    "description": "Downside touch barrier price"
                },
                "upper_barrier": {
                    "type": "number",
                    "description": "Upside touch barrier price"
                },
                "legs": {
                    "type": "array",
                    "description": "Options legs for strategy simulation"
                }
            },
            "required": ["mode", "spot"]
        }
    },
    {
        "name": "execute_paper_trade",
        "description": "Executes an institutional paper order mirroring live market conditions against the $1,000,000.00 simulation portfolio. Supports Equities, Options (x100 multiplier), Futures (CME initial margin), and Crypto Perpetuals. Signs execution receipt with cryptographic HMAC-SHA256 ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Asset ticker symbol"
                },
                "asset_class": {
                    "type": "string",
                    "enum": ["Equities", "Options", "Futures", "Crypto", "Fixed Income"],
                    "description": "Asset class of the trade"
                },
                "side": {
                    "type": "string",
                    "enum": ["BUY", "SELL"],
                    "description": "Order side"
                },
                "quantity": {
                    "type": "number",
                    "description": "Quantity or number of contracts/shares"
                },
                "price": {
                    "type": "number",
                    "description": "Execution price per unit in USD"
                },
                "strategy_type": {
                    "type": "string",
                    "description": "Strategy label (e.g. 'Standard', 'Covered Call', 'Momentum Breakout')",
                    "default": "Standard"
                },
                "multiplier": {
                    "type": "number",
                    "description": "Contract multiplier (e.g. 100 for equity options, 50 for ES futures)",
                    "default": 1.0
                },
                "margin_per_unit": {
                    "type": "number",
                    "description": "Margin requirement per contract (for Futures)",
                    "default": 0.0
                },
                "notes": {
                    "type": "string",
                    "description": "Optional trade thesis or rationale",
                    "default": ""
                }
            },
            "required": ["symbol", "asset_class", "side", "quantity", "price"]
        }
    },
    {
        "name": "get_paper_portfolio",
        "description": "Retrieves real-time paper trading portfolio status: total equity, available cash balance, active open positions, cost bases, current market values, total unrealized P&L, realized P&L, and portfolio return %.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "close_paper_position",
        "description": "Closes an active position in the $1,000,000 paper trading portfolio at the specified or live market price. Realizes P&L, credits cash balance, and generates cryptographic provenance receipt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "position_id": {
                    "type": "string",
                    "description": "Position ID to close (e.g. 'POS_0001')"
                },
                "exit_price": {
                    "type": "number",
                    "description": "Optional exit price. If omitted, fetches live market quote automatically."
                },
                "reason": {
                    "type": "string",
                    "description": "Reason for closing position (default: 'Market Close')",
                    "default": "Market Close"
                }
            },
            "required": ["position_id"]
        }
    },
    {
        "name": "run_multi_asset_committee",
        "description": "Convenes the institutional 5-Desk Multi-Asset Investment Committee (Options Greek Strategist, Futures & Commodity Desk, Fixed Income Macro Agent, Crypto Derivatives Agent, and Cross-Asset Risk Officer) to audit a multi-asset portfolio, conduct crisis stress tests, evaluate leverage/margin, and issue CRO signoff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "portfolio_name": {
                    "type": "string",
                    "description": "Name or identifier of the portfolio"
                },
                "total_capital": {
                    "type": "number",
                    "description": "Total investment capital in USD (e.g. 1000000.0)"
                },
                "allocations": {
                    "type": "object",
                    "description": "Dollar allocation dictionary across asset classes (e.g. {'Equities': 400000.0, 'Options': 100000.0, 'Futures': 200000.0, 'Crypto': 100000.0, 'Fixed Income': 200000.0})"
                }
            },
            "required": ["portfolio_name", "total_capital", "allocations"]
        }
    },
    {
        "name": "run_markowitz_optimization",
        "description": "Runs institutional Markowitz mean-variance portfolio optimization with Ledoit-Wolf shrinkage covariance, bounded-simplex Monte Carlo simulations, SLSQP efficient frontier, optional Black-Litterman-style agent conviction views, and PortfolioRiskSentry pre-trade risk audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tickers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of asset ticker symbols (e.g. ['AAPL', 'MSFT', 'NVDA', 'GLD'])"
                },
                "period": {
                    "type": "string",
                    "description": "Historical lookback period for DataLayer/yfinance (e.g. '1y', '2y', '5y')",
                    "default": "2y"
                },
                "prices": {
                    "type": "object",
                    "description": "Optional pre-loaded price dictionary {ticker: [prices...]} for offline deterministic runs"
                },
                "risk_free_rate": {
                    "type": "number",
                    "description": "Annualized risk-free rate as decimal (default: 0.04)",
                    "default": 0.04
                },
                "n_simulations": {
                    "type": "integer",
                    "description": "Number of bounded-simplex Monte Carlo portfolios (default: 10000)",
                    "default": 10000
                },
                "min_weight": {
                    "type": "number",
                    "description": "Minimum weight per asset in [0, 1]",
                    "default": 0.0
                },
                "max_weight": {
                    "type": "number",
                    "description": "Maximum weight per asset in [0, 1]",
                    "default": 1.0
                },
                "cov_method": {
                    "type": "string",
                    "enum": ["ledoit_wolf", "sample"],
                    "description": "Covariance estimation method: 'ledoit_wolf' or 'sample'",
                    "default": "ledoit_wolf"
                },
                "agent_views": {
                    "type": "object",
                    "description": "Optional agent expected-return conviction views {ticker: annualized_return}"
                },
                "view_confidence": {
                    "type": "number",
                    "description": "Blending confidence tau in [0, 1] for agent_views",
                    "default": 0.30
                },
                "frontier_points": {
                    "type": "integer",
                    "description": "Number of SLSQP efficient frontier points",
                    "default": 50
                },
                "seed": {
                    "type": "integer",
                    "description": "Random seed for Monte Carlo sampling",
                    "default": 42
                },
                "enforce_risk_sentry": {
                    "type": "boolean",
                    "description": "Route final Max Sharpe weights through PortfolioRiskSentry",
                    "default": True
                }
            }
        }
    },
    {
        "name": "run_ma_crossover_backtest",
        "description": "Runs a strict no-lookahead Moving Average (MA) Crossover backtest with post-warmup trimming, multiplicative transaction costs (slippage + commission bps), BUY/SELL/OPEN trade log, and Strategy vs Buy-and-Hold risk-adjusted performance metrics.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Asset ticker symbol (e.g. 'SPY', 'AAPL', 'NVDA')",
                    "default": "SPY"
                },
                "period": {
                    "type": "string",
                    "description": "Historical lookback period for DataLayer/yfinance (e.g. '2y', '3y', '5y')",
                    "default": "3y"
                },
                "prices": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "Optional pre-loaded close price series for offline deterministic runs"
                },
                "fast_window": {
                    "type": "integer",
                    "description": "Fast SMA window in trading days (default: 50)",
                    "default": 50
                },
                "slow_window": {
                    "type": "integer",
                    "description": "Slow SMA window in trading days (default: 200)",
                    "default": 200
                },
                "initial_capital": {
                    "type": "number",
                    "description": "Starting capital in USD (default: 100000.0)",
                    "default": 100000.0
                },
                "slippage_bps": {
                    "type": "number",
                    "description": "One-way slippage in basis points (default: 5.0)",
                    "default": 5.0
                },
                "commission_bps": {
                    "type": "number",
                    "description": "One-way commission in basis points (default: 1.0)",
                    "default": 1.0
                },
                "risk_free_rate": {
                    "type": "number",
                    "description": "Annualized risk-free rate as decimal (default: 0.04)",
                    "default": 0.04
                },
                "cash_earns_rf": {
                    "type": "boolean",
                    "description": "Whether flat cash earns the risk-free rate",
                    "default": False
                }
            },
            "required": ["ticker"]
        }
    },
    {
        "name": "meridian_get_desk_risk_state",
        "description": "Strictly read-only snapshot of the Meridian trading desk portfolio state (equity, cash, positions, open orders, recent events, watchlist) plus quantitative risk_telemetry from DeskBridge.get_desk_state(). Never mutates portfolio files or executes orders.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "meridian_get_market_bars",
        "description": "Strictly read-only fetch of cached and stitched OHLCV market bars for US equities or crypto pairs via MarketHub / AlpacaMarketProvider. Supports 1m, 5m, 15m, 1h, and 1D timeframes and degrades gracefully offline with structured warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Equity or crypto ticker symbol (e.g. 'SPY', 'AAPL', 'NVDA', 'BTC/USD')"
                },
                "timeframe": {
                    "type": "string",
                    "enum": ["1m", "5m", "15m", "1h", "1D"],
                    "description": "Bar timeframe (default: '1D')",
                    "default": "1D"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of bars to return (1-2000, default: 60)",
                    "default": 60
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "meridian_get_sec_financials",
        "description": "Strictly read-only fetch of cached SEC EDGAR XBRL financial statements (income statement, balance sheet, cash flow), margins, and YoY growth summary via EdgarProvider (edgartools). Degrades gracefully offline with structured warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "US equity ticker symbol (e.g. 'AAPL', 'MSFT', 'NVDA')"
                },
                "period": {
                    "type": "string",
                    "enum": ["annual", "quarterly"],
                    "description": "Reporting period ('annual' or 'quarterly', default: 'annual')",
                    "default": "annual"
                },
                "periods": {
                    "type": "integer",
                    "description": "Number of reporting periods to include (1-10, default: 4)",
                    "default": 4
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "meridian_get_macro_snapshot",
        "description": "Strictly read-only macroeconomic snapshot (US Treasury yield curve, 10Y-2Y spread, VIX, 3M T-bill, Fed Funds, and recent history) via FredProvider. Degrades gracefully offline using local macro_daily.parquet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Trailing days of macro history to include (1-365, default: 90)",
                    "default": 90
                }
            }
        }
    },
    {
        "name": "meridian_get_research_signal",
        "description": "Strictly read-only query of the latest Point-in-Time (PIT) ResearchSignal and recent history summary for a symbol via ResearchBridge. Never triggers LLM runs or mutates the SQLite ledger.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Ticker symbol (e.g. 'AAPL', 'NVDA', 'SPY')"
                },
                "history_limit": {
                    "type": "integer",
                    "description": "Maximum number of recent PIT signals to include in history summary (1-100, default: 10)",
                    "default": 10
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "meridian_get_promotion_scorecard",
        "description": "Strictly read-only evaluation of the 20-trading-day paper shadow promotion scorecard via evaluate_promotion_scorecard and PaperShadowEvaluator. Never writes scorecard, log, or portfolio files.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "kite_doctor_status",
        "description": "Strictly read-only health check of the Zerodha Kite CLI installation, session state, active market mode (Live Kite vs 24/7 Fallback), and IST market clock. Credentials and config paths are strictly redacted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "no_live": {
                    "type": "boolean",
                    "description": "If true, skip live /user/margins ping and check local session presence only (default: false).",
                    "default": False
                }
            }
        }
    },
    {
        "name": "india_market_quote",
        "description": "Strictly read-only 24/7 Indian equity/index quote in INR via HybridIndiaMarketService (uses live Zerodha Kite when authenticated, else automatic yfinance NSE/BSE fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Indian ticker symbol (e.g. 'NSE:RELIANCE', 'TCS.NS', 'NSE:NIFTY 50', 'RELIANCE')"
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "kite_search_instruments",
        "description": "Strictly read-only offline search of Indian NSE/BSE/NFO/BFO/MCX instruments using the local Kite instrument cache with built-in blue-chip NSE catalog fallback.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (company name or tradingsymbol, e.g. 'TCS', 'INFY', 'NIFTY')"
                },
                "exchange": {
                    "type": "string",
                    "description": "Optional exchange filter ('NSE', 'BSE', 'NFO', 'BFO', 'MCX'; omit or null for all)",
                    "default": "NSE"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matching instruments to return (1-100, default: 20)",
                    "default": 20
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "kite_portfolio_snapshot",
        "description": "Strictly read-only Zerodha Kite portfolio snapshot in INR: equity/MTF holdings, net/day positions, equity/commodity margins, and mutual fund holdings/SIPs. Degrades gracefully when session is missing or expired.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_mtf_only": {
                    "type": "boolean",
                    "description": "Filter holdings to MTF-funded positions only (default: false)",
                    "default": False
                },
                "include_mf": {
                    "type": "boolean",
                    "description": "Include Mutual Fund holdings and active SIPs (default: true)",
                    "default": True
                }
            }
        }
    },
    {
        "name": "kite_option_chain",
        "description": "Strictly read-only NFO/BFO Indian index & equity option chain with Put-Call Ratio (PCR), strikes, bid/ask, LTP, and open interest around ATM spot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Option underlying symbol (e.g. 'NIFTY', 'BANKNIFTY', 'FINNIFTY', 'SENSEX')",
                    "default": "NIFTY"
                },
                "expiry": {
                    "type": "string",
                    "description": "Optional expiry date (YYYY-MM-DD); defaults to nearest expiry"
                },
                "strikes": {
                    "type": "integer",
                    "description": "Number of strikes above and below ATM to include (1-30, default: 10)",
                    "default": 10
                }
            },
            "required": ["underlying"]
        }
    },
    {
        "name": "kite_order_dry_run",
        "description": "Strictly DRY-RUN ONLY Zerodha Kite order preview, required margin check, and Indian statutory charge calculator (STT, stamp duty, SEBI, exchange fees, GST). NEVER passes --confirm or submits a live order.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "exchange": {
                    "type": "string",
                    "enum": ["NSE", "BSE", "NFO", "BFO", "MCX", "CDS"],
                    "description": "Indian exchange segment",
                    "default": "NSE"
                },
                "tradingsymbol": {
                    "type": "string",
                    "description": "Exchange tradingsymbol (e.g. 'INFY', 'RELIANCE', 'TCS')"
                },
                "transaction_type": {
                    "type": "string",
                    "enum": ["BUY", "SELL"],
                    "description": "Order transaction side"
                },
                "order_type": {
                    "type": "string",
                    "enum": ["MARKET", "LIMIT", "SL", "SL-M"],
                    "description": "Order type",
                    "default": "LIMIT"
                },
                "quantity": {
                    "type": "integer",
                    "description": "Order quantity (shares/units)"
                },
                "product": {
                    "type": "string",
                    "enum": ["CNC", "MIS", "NRML"],
                    "description": "Product code (default: 'CNC')",
                    "default": "CNC"
                },
                "price": {
                    "type": "number",
                    "description": "Limit price in INR (required for LIMIT/SL)"
                },
                "trigger_price": {
                    "type": "number",
                    "description": "Trigger price in INR (for SL/SL-M)"
                },
                "validity": {
                    "type": "string",
                    "description": "Order validity ('DAY' or 'IOC', default: 'DAY')",
                    "default": "DAY"
                },
                "variety": {
                    "type": "string",
                    "description": "Order variety ('regular' or 'amo', default: 'regular')",
                    "default": "regular"
                },
                "tag": {
                    "type": "string",
                    "description": "Optional order tag"
                }
            },
            "required": ["exchange", "tradingsymbol", "transaction_type", "order_type", "quantity"]
        }
    },
    {
        "name": "nyse_imbalance_snapshot",
        "description": "Strictly read-only NYSE opening/closing auction order imbalance snapshot with auction clock, market summary, sector breakdown, and per-symbol metrics. Zero-fabrication default (sim=False returns live/uploaded SQLite records only; pass sim=True for deterministic synthetic replay).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "auction_type": {
                    "type": "string",
                    "enum": ["OPEN", "CLOSE", "HALT", "IPO"],
                    "description": "NYSE auction type (default: 'CLOSE')",
                    "default": "CLOSE"
                },
                "symbols": {
                    "anyOf": [
                        {
                            "type": "array",
                            "items": {"type": "string"}
                        },
                        {
                            "type": "string"
                        }
                    ],
                    "description": "Optional list of ticker symbols or comma-separated string (e.g. ['JPM', 'WMT'] or 'JPM,WMT')"
                },
                "sim": {
                    "type": "boolean",
                    "description": "If true, return deterministic synthetic replay (SYNTHETIC_SIM); default false (zero-fabrication live/uploaded feed only)",
                    "default": False
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of symbol snapshots to return (1-200, default: 25)",
                    "default": 25
                }
            }
        }
    },
    {
        "name": "nyse_imbalance_symbol",
        "description": "Strictly read-only intraday NYSE auction imbalance trajectory for a single symbol: latest snapshot, delta imbalance, paired liquidity growth %, side-flip detection, price drift bps, and ordered history points.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "NYSE ticker symbol (e.g. 'JPM', 'BA', 'IBM')"
                },
                "auction_type": {
                    "type": "string",
                    "enum": ["OPEN", "CLOSE", "HALT", "IPO"],
                    "description": "NYSE auction type (default: 'CLOSE')",
                    "default": "CLOSE"
                },
                "sim": {
                    "type": "boolean",
                    "description": "If true, return deterministic synthetic trajectory (SYNTHETIC_SIM); default false (zero-fabrication live/uploaded feed only)",
                    "default": False
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of history points to return (2-200, default: 40)",
                    "default": 40
                }
            },
            "required": ["symbol"]
        }
    },
    {
        "name": "nyse_clearing_price_calc",
        "description": "Deterministic NYSE Rule 7.35P auction clearing-price calculator. Evaluates MOC/MOO/LOC/LOO/LIMIT/DQUOTE orders with optional lower/upper collars and returns exact clearing price, paired shares, residual imbalance, dislocation bps, collar clamping flag, and cumulative price ladder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference_price": {
                    "type": "number",
                    "description": "Auction reference price (> 0)"
                },
                "orders": {
                    "type": "array",
                    "description": "Auction order book entries",
                    "items": {
                        "type": "object",
                        "properties": {
                            "side": {
                                "type": "string",
                                "enum": ["BUY", "SELL"],
                                "description": "Order side"
                            },
                            "order_type": {
                                "type": "string",
                                "enum": ["MOC", "MOO", "LOC", "LOO", "LIMIT", "DQUOTE"],
                                "description": "Auction order type",
                                "default": "LOC"
                            },
                            "quantity": {
                                "type": "integer",
                                "description": "Share quantity (> 0)"
                            },
                            "limit_price": {
                                "type": "number",
                                "description": "Limit price (> 0; required for non-market orders LOC/LOO/LIMIT/DQUOTE)"
                            }
                        },
                        "required": ["side", "order_type", "quantity"]
                    }
                },
                "lower_collar": {
                    "type": "number",
                    "description": "Optional lower auction collar price (> 0)"
                },
                "upper_collar": {
                    "type": "number",
                    "description": "Optional upper auction collar price (> 0)"
                }
            },
            "required": ["reference_price", "orders"]
        }
    },
    {
        "name": "related_companies_network",
        "description": "Strictly read-only live related-companies peer network graph (1-hop or 2-hop) sourced from Massive /v1/related-companies with optional Finnhub fallback and zero fabrication. Returns vis.js-ready vis_nodes/vis_edges alongside structured nodes, edges, metrics, source, and warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Root ticker symbol (e.g. 'NVDA', 'JPM', 'AAPL')"
                },
                "depth": {
                    "type": "integer",
                    "description": "Network expansion depth: 1 or 2 (default: 1)",
                    "enum": [1, 2],
                    "default": 1
                },
                "max_peers": {
                    "type": "integer",
                    "description": "Maximum direct peers to keep per expansion (1-25, default: 10)",
                    "default": 10
                },
                "enrich": {
                    "type": "boolean",
                    "description": "Enrich nodes with Massive /v3/reference/tickers metadata (default: false)",
                    "default": False
                },
                "check_mutual": {
                    "type": "boolean",
                    "description": "Check reciprocal peer links to flag mutual connections (default: true)",
                    "default": True
                }
            },
            "required": ["symbol"]
        }
    }
]


# =============================================================================
# TOOL EXECUTION DISPATCHER
# =============================================================================

def handle_resolve_ticker(query: str) -> Dict[str, Any]:
    clean_q = (query or "").strip()
    sym = lookup_primary_ticker(clean_q) or clean_q.upper()
    sym = sym.strip().upper()

    name = sym
    exchange = "US"
    asset_type = "EQUITY"
    try:
        matches = search_company_tickers(clean_q, max_results=3)
        for m in matches:
            if m.get("symbol", "").upper() == sym:
                name = m.get("name", sym)
                exchange = m.get("exchange", "US")
                asset_type = m.get("type", "EQUITY")
                break
        if name == sym and matches:
            name = matches[0].get("name", sym)
            exchange = matches[0].get("exchange", "US")
            asset_type = matches[0].get("type", "EQUITY")
    except Exception:
        pass

    price = 0.0
    change_pct = 0.0
    currency = "USD"
    try:
        t = yf.Ticker(sym)
        fi = getattr(t, "fast_info", None)
        p_val = getattr(fi, "last_price", None) or getattr(fi, "previous_close", None)
        if p_val and float(p_val) > 0:
            price = float(p_val)
            prev = getattr(fi, "previous_close", price)
            if prev and prev > 0:
                change_pct = ((price - prev) / prev) * 100.0
            currency = getattr(fi, "currency", "USD") or "USD"
    except Exception:
        price = 100.0

    atm_strike = price
    atm_iv_pct = 35.0
    dte = 30
    expirations: List[str] = []
    pcr_oi = 1.0
    selected_expiry = ""

    try:
        m_engine = MultiAssetDataEngine()
        opt = m_engine.get_options_chain(sym)
        if opt:
            atm_strike = float(opt.get("atm_strike", price))
            expirations = opt.get("available_expirations", [])
            selected_expiry = opt.get("selected_expiration", "")
            pcr_oi = float(opt.get("put_call_ratio_oi", 1.0))
            if selected_expiry:
                import datetime
                try:
                    exp_date = datetime.date.fromisoformat(selected_expiry)
                    dte = max(1, (exp_date - datetime.date.today()).days)
                except Exception:
                    dte = 30
            atm_calls = [c for c in opt.get("calls", []) if abs(c["strike"] - atm_strike) < 0.01]
            if atm_calls and atm_calls[0].get("iv_pct", 0.0) > 0:
                atm_iv_pct = float(atm_calls[0]["iv_pct"])
            elif opt.get("calls"):
                closest = min(opt["calls"], key=lambda c: abs(c["strike"] - atm_strike))
                if closest.get("iv_pct", 0.0) > 0:
                    atm_iv_pct = float(closest["iv_pct"])
    except Exception:
        pass

    return {
        "query": clean_q,
        "symbol": sym,
        "name": name,
        "exchange": exchange,
        "type": asset_type,
        "price": round(price, 2) if price > 0 else 100.0,
        "change_pct": round(change_pct, 2),
        "currency": currency,
        "atm_strike": round(atm_strike, 2) if atm_strike > 0 else round(price, 2),
        "atm_iv_pct": round(atm_iv_pct, 1) if atm_iv_pct > 0 else 35.0,
        "dte": int(dte),
        "expirations": expirations,
        "selected_expiry": selected_expiry,
        "pcr_oi": round(pcr_oi, 2),
        "resolved": True
    }


def handle_get_live_quote(symbol: str) -> Dict[str, Any]:
    sym = (symbol or "").strip().upper()
    try:
        t = yf.Ticker(sym)
        fi = getattr(t, "fast_info", None)
        price = float(getattr(fi, "last_price", None) or getattr(fi, "previous_close", None) or 100.0)
        prev = float(getattr(fi, "previous_close", None) or price)
        change = price - prev
        change_pct = ((price - prev) / prev * 100.0) if prev > 0 else 0.0
        volume = float(getattr(fi, "last_volume", None) or 0.0)
        currency = getattr(fi, "currency", "USD") or "USD"
        return {
            "symbol": sym,
            "last_price": round(price, 2),
            "change": round(change, 2),
            "change_pct": round(change_pct, 2),
            "volume": volume,
            "currency": currency,
            "status": "LIVE"
        }
    except Exception as e:
        return {
            "symbol": sym,
            "last_price": 100.0,
            "change": 0.0,
            "change_pct": 0.0,
            "volume": 0.0,
            "currency": "USD",
            "status": f"Fallback quote ({str(e)})"
        }


def handle_get_options_chain(symbol: str, expiration: Optional[str] = None) -> Dict[str, Any]:
    m_engine = MultiAssetDataEngine()
    chain = m_engine.get_options_chain(symbol=symbol, expiration=expiration)
    # Simplify payload for LLM consumption
    return {
        "underlying_symbol": chain.get("underlying_symbol"),
        "underlying_price": chain.get("underlying_price"),
        "available_expirations": chain.get("available_expirations", []),
        "selected_expiration": chain.get("selected_expiration"),
        "atm_strike": chain.get("atm_strike"),
        "put_call_ratio_oi": chain.get("put_call_ratio_oi"),
        "total_call_oi": chain.get("total_call_oi"),
        "total_put_oi": chain.get("total_put_oi"),
        "calls_count": len(chain.get("calls", [])),
        "puts_count": len(chain.get("puts", [])),
        "sample_atm_calls": chain.get("calls", [])[:5],
        "sample_atm_puts": chain.get("puts", [])[:5]
    }


def handle_calculate_options_greeks(
    spot: float,
    strike: float,
    dte: int,
    iv: float,
    r: float = 0.045,
    option_type: str = "call"
) -> Dict[str, Any]:
    t_years = max(1, dte) / 365.0
    opt_type_clean = option_type.lower().strip()

    greeks = BlackScholesEngine.price_and_greeks(
        spot=spot,
        strike=strike,
        time_to_expiry=t_years,
        risk_free_rate=r,
        volatility=iv,
        dividend_yield=0.0,
        option_type=opt_type_clean
    )

    return {
        "spot": spot,
        "strike": strike,
        "dte": dte,
        "iv": iv,
        "risk_free_rate": r,
        "option_type": opt_type_clean,
        "fair_value": greeks["price"],
        "delta": greeks["delta"],
        "gamma": greeks["gamma"],
        "theta_per_day": greeks["theta_daily"],
        "vega_per_1pct": greeks["vega"],
        "rho": greeks["rho"],
        "vanna": greeks["vanna"],
        "volga": greeks["volga"]
    }


def handle_analyze_options_strategy(
    symbol: str,
    spot: float,
    legs: List[Dict[str, Any]]
) -> Dict[str, Any]:
    bs = BlackScholesEngine()
    result = bs.analyze_strategy_legs(
        spot=spot,
        legs=legs,
        risk_free_rate=0.045
    )
    result["strategy_name"] = f"Custom Strategy ({symbol})"
    return result


def handle_simulate_econometric_probability(
    mode: str,
    spot: float,
    dte: int = 30,
    volatility: float = 0.25,
    target_price: Optional[float] = None,
    drift: float = 0.045,
    lower_barrier: Optional[float] = None,
    upper_barrier: Optional[float] = None,
    legs: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, Any]:
    sim = EconometricProbabilitySimulator()
    t_years = max(1, dte) / 365.0

    if mode == "pdf_cdf":
        cone = sim.calculate_lognormal_distribution(
            spot=spot,
            volatility=volatility,
            time_years=t_years,
            drift=drift
        )
        return {
            "mode": "pdf_cdf",
            "spot": spot,
            "dte": dte,
            "volatility": volatility,
            "expected_ranges": cone.get("sigma_cones"),
            "drift_parameters": cone.get("parameters")
        }

    elif mode == "single_stock":
        tgt = target_price if target_price and target_price > 0 else round(spot * 1.05, 2)
        stop = lower_barrier if lower_barrier and lower_barrier > 0 else round(spot * 0.95, 2)
        res = sim.simulate_equity_probability(
            spot=spot,
            target_price=tgt,
            stop_loss_price=stop,
            horizon_days=dte,
            volatility=volatility,
            drift=drift
        )
        return res

    elif mode == "options_strategy":
        sample_legs = legs or [
            {"strike": round(spot, 2), "option_type": "call", "side": "buy", "premium": round(spot * 0.03, 2), "dte": dte, "volatility": volatility}
        ]
        res = sim.simulate_options_strategy_probability(
            spot=spot,
            legs=sample_legs,
            drift=drift
        )
        return res

    elif mode == "cornish_fisher":
        z_norm_95 = 1.644853
        z_norm_99 = 2.326348
        z_95 = cornish_fisher_quantile(z_norm_95, skewness=-0.5, excess_kurtosis=1.5)
        z_99 = cornish_fisher_quantile(z_norm_99, skewness=-0.5, excess_kurtosis=1.5)
        var_95_pct = abs(z_95) * volatility * (t_years ** 0.5) * 100.0
        var_99_pct = abs(z_99) * volatility * (t_years ** 0.5) * 100.0
        return {
            "mode": "cornish_fisher",
            "spot": spot,
            "horizon_days": dte,
            "volatility_annualized": volatility,
            "assumed_skewness": -0.5,
            "assumed_excess_kurtosis": 1.5,
            "cornish_fisher_z_95": round(z_95, 4),
            "cornish_fisher_z_99": round(z_99, 4),
            "parametric_var_95_pct": round(var_95_pct, 2),
            "parametric_var_99_pct": round(var_99_pct, 2),
            "dollar_var_95": round(spot * (var_95_pct / 100.0), 2),
            "dollar_var_99": round(spot * (var_99_pct / 100.0), 2)
        }

    else:
        raise ValueError(f"Unknown simulation mode '{mode}'. Choose from: pdf_cdf, single_stock, options_strategy, cornish_fisher")


def handle_execute_paper_trade(
    symbol: str,
    asset_class: str,
    side: str,
    quantity: float,
    price: float,
    strategy_type: str = "Standard",
    multiplier: float = 1.0,
    margin_per_unit: float = 0.0,
    notes: str = "",
    thesis: Optional[str] = None,
    invalidation_condition: Optional[str] = None,
    review_date: Optional[Any] = None
) -> Dict[str, Any]:
    engine = get_paper_trading_engine()
    clean_thesis = thesis or (notes if len(notes) >= 5 else f"Systematic execution thesis for {symbol}")
    clean_inval = invalidation_condition or f"Market adverse regime shift or stop loss trigger for {symbol}"
    clean_rev = review_date or (datetime.date.today() + datetime.timedelta(days=30)).isoformat()

    success, msg, pos = engine.execute_trade(
        symbol=symbol,
        asset_class=asset_class,
        side=side,
        quantity=quantity,
        price=price,
        strategy_type=strategy_type,
        multiplier=multiplier,
        margin_per_unit=margin_per_unit,
        notes=notes,
        thesis=clean_thesis,
        invalidation_condition=clean_inval,
        review_date=clean_rev
    )
    portfolio = engine.load_portfolio()
    return {
        "success": success,
        "message": msg,
        "trade": pos,
        "remaining_cash": portfolio.get("cash_balance"),
        "total_equity": portfolio.get("total_equity")
    }


def handle_get_paper_portfolio() -> Dict[str, Any]:
    engine = get_paper_trading_engine()
    engine.mark_to_market()
    data = engine.load_portfolio()
    return {
        "initial_cash": data.get("initial_cash", INITIAL_PORTFOLIO_CASH),
        "cash_balance": data.get("cash_balance"),
        "total_equity": data.get("total_equity"),
        "total_unrealized_pnl": data.get("total_unrealized_pnl"),
        "total_realized_pnl": data.get("total_realized_pnl"),
        "portfolio_return_pct": data.get("portfolio_return_pct", 0.0),
        "open_positions_count": len(data.get("positions", [])),
        "positions": data.get("positions", []),
        "closed_trades_count": len(data.get("closed_trades", []))
    }


def handle_close_paper_position(
    position_id: str,
    exit_price: Optional[float] = None,
    reason: str = "Market Close"
) -> Dict[str, Any]:
    engine = get_paper_trading_engine()
    success, msg, closed = engine.close_position(
        position_id=position_id,
        exit_price=exit_price,
        reason=reason
    )
    portfolio = engine.load_portfolio()
    return {
        "success": success,
        "message": msg,
        "closed_trade": closed,
        "new_cash_balance": portfolio.get("cash_balance"),
        "total_equity": portfolio.get("total_equity"),
        "total_realized_pnl": portfolio.get("total_realized_pnl")
    }


def handle_run_multi_asset_committee(
    portfolio_name: str,
    total_capital: float,
    allocations: Dict[str, float]
) -> Dict[str, Any]:
    orch = MeridianMultiAssetOrchestrator()
    report = orch.run_multi_asset_committee(
        portfolio_name=portfolio_name,
        total_capital_usd=total_capital,
        allocations_usd=allocations
    )
    return report


def handle_run_markowitz_optimization(
    tickers: Optional[List[str]] = None,
    period: str = "2y",
    prices: Optional[Any] = None,
    risk_free_rate: float = 0.04,
    n_simulations: int = 10_000,
    min_weight: float = 0.0,
    max_weight: float = 1.0,
    cov_method: str = "ledoit_wolf",
    agent_views: Optional[Dict[str, float]] = None,
    view_confidence: float = 0.30,
    frontier_points: int = 50,
    seed: int = 42,
    enforce_risk_sentry: bool = True,
) -> Dict[str, Any]:
    orch = MeridianMultiAssetOrchestrator()
    return orch.run_markowitz_optimization(
        tickers=tickers,
        period=period,
        prices=prices,
        risk_free_rate=risk_free_rate,
        n_simulations=n_simulations,
        min_weight=min_weight,
        max_weight=max_weight,
        cov_method=cov_method,
        agent_views=agent_views,
        view_confidence=view_confidence,
        frontier_points=frontier_points,
        seed=seed,
        enforce_risk_sentry=enforce_risk_sentry,
    )


def handle_run_ma_crossover_backtest(
    ticker: str = "SPY",
    period: str = "3y",
    prices: Optional[Any] = None,
    fast_window: int = 50,
    slow_window: int = 200,
    initial_capital: float = 100_000.0,
    slippage_bps: float = 5.0,
    commission_bps: float = 1.0,
    risk_free_rate: float = 0.04,
    cash_earns_rf: bool = False,
) -> Dict[str, Any]:
    orch = MeridianMultiAssetOrchestrator()
    return orch.run_ma_crossover_backtest(
        ticker=ticker,
        period=period,
        prices=prices,
        fast_window=fast_window,
        slow_window=slow_window,
        initial_capital=initial_capital,
        slippage_bps=slippage_bps,
        commission_bps=commission_bps,
        risk_free_rate=risk_free_rate,
        cash_earns_rf=cash_earns_rf,
    )


def _resolve_dep(local_name: str, module_name: str, attr_name: Optional[str] = None) -> Any:
    """Resolve dependency honoring monkeypatches on either this module or the origin module."""
    target_attr = attr_name or local_name
    local_val = globals().get(local_name)
    orig_val = _ORIG_DEPS.get(local_name)
    if local_val is not None and local_val is not orig_val:
        return local_val
    mod = importlib.import_module(module_name)
    return getattr(mod, target_attr, local_val)


def _is_dep_patched(local_name: str, module_name: str, attr_name: Optional[str] = None) -> bool:
    """Return True if a dependency was monkeypatched locally or on its defining module."""
    target_attr = attr_name or local_name
    local_val = globals().get(local_name)
    orig_val = _ORIG_DEPS.get(local_name)
    if local_val is not None and local_val is not orig_val:
        return True
    try:
        mod = importlib.import_module(module_name)
        return getattr(mod, target_attr, None) is not orig_val
    except Exception:
        return False


def _run_async_safe(coro: Any) -> Any:
    """Execute an async coroutine safely from sync code, including when an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _to_jsonable(obj: Any) -> Any:
    """Recursively convert Pydantic models, dates, paths, and non-finite floats into JSON-safe values."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        try:
            return _to_jsonable(obj.model_dump(mode="json"))
        except TypeError:
            return _to_jsonable(obj.model_dump())
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_to_jsonable(v) for v in obj]
    if hasattr(obj, "item") and callable(obj.item):
        try:
            return _to_jsonable(obj.item())
        except Exception:
            return str(obj)
    return str(obj)


async def _aclose_if_possible(obj: Any) -> None:
    """Safely close async/sync resources created for a single read-only tool invocation."""
    if obj is None:
        return
    aclose_fn = getattr(obj, "aclose", None)
    if callable(aclose_fn):
        res = aclose_fn()
        if inspect.isawaitable(res):
            await res
        return
    close_fn = getattr(obj, "close", None)
    if callable(close_fn):
        res = close_fn()
        if inspect.isawaitable(res):
            await res


def handle_meridian_get_desk_risk_state(
    portfolio_file: Optional[str] = None,
    watchlist_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only portfolio state + risk_telemetry via DeskBridge.get_desk_state()."""
    try:
        bridge_cls = _resolve_dep("DeskBridge", "terminal.desk_bridge", "DeskBridge")
        kwargs: Dict[str, Any] = {}
        if portfolio_file is not None:
            kwargs["portfolio_file"] = portfolio_file
        if watchlist_file is not None:
            kwargs["watchlist_file"] = watchlist_file
        bridge = bridge_cls(**kwargs)
        raw_state = bridge.get_desk_state()
        state = _to_jsonable(raw_state) if isinstance(raw_state, dict) else {"raw": _to_jsonable(raw_state)}
        warnings = list(state.get("warnings") or [])

        if "risk_telemetry" not in state or not isinstance(state.get("risk_telemetry"), dict):
            try:
                risk_mod = importlib.import_module("tools.risk_engine")
                build_fn = getattr(risk_mod, "build_risk_telemetry", None)
                if callable(build_fn):
                    state["risk_telemetry"] = _to_jsonable(build_fn(state))
                else:
                    state["risk_telemetry"] = {}
                    warnings.append("risk_telemetry unavailable: build_risk_telemetry not found.")
            except Exception as exc:
                state["risk_telemetry"] = {}
                warnings.append(f"risk_telemetry fallback unavailable: {exc}")

        state["warnings"] = warnings
        state["read_only"] = True
        return state
    except Exception as exc:
        return {
            "available": False,
            "read_only": True,
            "equity": 0.0,
            "cash": 0.0,
            "initial_cash": 0.0,
            "unrealized_pnl": 0.0,
            "realized_pnl": 0.0,
            "positions": [],
            "open_orders": [],
            "recent_events": [],
            "watchlist": [],
            "portfolio_exists": False,
            "risk_telemetry": {},
            "warnings": [f"Desk risk state unavailable: {exc}"],
        }


def handle_meridian_get_market_bars(
    symbol: str,
    timeframe: str = "1D",
    limit: int = 60,
    sim: bool = False,
) -> Dict[str, Any]:
    """Strictly read-only cached/stitched OHLCV bars via MarketHub / AlpacaMarketProvider."""
    norm_sym = normalize_terminal_symbol(symbol or "")
    clean_tf = str(timeframe or "1D").strip() or "1D"
    try:
        safe_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        safe_limit = 60

    if not norm_sym:
        return {
            "symbol": "",
            "timeframe": clean_tf,
            "count": 0,
            "bars": [],
            "source": "none",
            "warnings": ["Symbol must not be empty."],
            "read_only": True,
        }

    async def _fetch() -> Dict[str, Any]:
        cfg_fn = _resolve_dep("get_terminal_config", "terminal.config", "get_config")
        cache_cls = _resolve_dep("SQLiteTTLCache", "terminal.cache", "SQLiteTTLCache")
        provider_cls = _resolve_dep("AlpacaMarketProvider", "terminal.providers.alpaca_feed", "AlpacaMarketProvider")
        hub_cls = _resolve_dep("MarketHub", "terminal.market_hub", "MarketHub")

        cfg = cfg_fn()
        cache = cache_cls(cfg.cache_db)
        provider = None
        try:
            provider = provider_cls(config=cfg, cache=cache)
            hub = hub_cls(config=cfg, cache=cache, alpaca_provider=provider)
            res = hub.get_bars(norm_sym, timeframe=clean_tf, limit=safe_limit, sim=bool(sim))
            payload = await res if inspect.isawaitable(res) else res
            payload_dict = _to_jsonable(payload) if isinstance(payload, dict) else {"bars": _to_jsonable(payload)}

            bars = list(payload_dict.get("bars") or [])
            warnings = list(payload_dict.get("warnings") or [])
            source = str(payload_dict.get("source") or "alpaca")
            resolved_sym = str(payload_dict.get("symbol") or norm_sym)
            resolved_tf = str(payload_dict.get("timeframe") or clean_tf)

            if not bars and not sim:
                cache_key = f"alpaca:bars:{resolved_sym}:{resolved_tf}:{safe_limit}:{getattr(cfg, 'market_feed', 'iex')}"
                cached_entry = cache.get(cache_key)
                if isinstance(cached_entry, dict) and cached_entry.get("bars"):
                    bars = _to_jsonable(cached_entry.get("bars") or [])[-safe_limit:]
                    source = "cache"

            return {
                "symbol": resolved_sym,
                "timeframe": resolved_tf,
                "count": len(bars),
                "bars": bars,
                "source": source,
                "warnings": warnings,
                "read_only": True,
            }
        finally:
            await _aclose_if_possible(provider)
            await _aclose_if_possible(cache)

    try:
        return _run_async_safe(_fetch())
    except Exception as exc:
        return {
            "symbol": norm_sym,
            "timeframe": clean_tf,
            "count": 0,
            "bars": [],
            "source": "error",
            "warnings": [f"Market bars unavailable for {norm_sym}: {exc}"],
            "read_only": True,
        }


def handle_meridian_get_sec_financials(
    symbol: str,
    period: str = "annual",
    periods: int = 4,
) -> Dict[str, Any]:
    """Strictly read-only cached edgartools XBRL financial statements & summary via EdgarProvider."""
    norm_sym = (symbol or "").strip().upper()
    clean_period = "quarterly" if str(period or "annual").strip().lower() == "quarterly" else "annual"
    try:
        safe_periods = max(1, min(int(periods), 10))
    except (TypeError, ValueError):
        safe_periods = 4

    if not norm_sym:
        return {
            "symbol": "",
            "available": False,
            "period": clean_period,
            "statements": {},
            "margins": {},
            "yoy_growth": {},
            "summary": {},
            "warnings": ["Symbol must not be empty."],
            "source": "edgartools",
            "read_only": True,
        }

    async def _fetch() -> Dict[str, Any]:
        cfg_fn = _resolve_dep("get_terminal_config", "terminal.config", "get_config")
        cache_cls = _resolve_dep("SQLiteTTLCache", "terminal.cache", "SQLiteTTLCache")
        provider_cls = _resolve_dep("EdgarProvider", "terminal.providers.edgar_provider", "EdgarProvider")

        cfg = cfg_fn()
        cache = cache_cls(cfg.cache_db)
        provider = None
        try:
            provider = provider_cls(config=cfg, cache=cache)
            res = provider.get_financials(norm_sym, period=clean_period, periods=safe_periods)
            raw = await res if inspect.isawaitable(res) else res
            data = _to_jsonable(raw) if isinstance(raw, dict) else {"raw": _to_jsonable(raw)}
            statements = data.get("statements") if isinstance(data.get("statements"), dict) else {}
            margins = data.get("margins") if isinstance(data.get("margins"), dict) else {}
            yoy_growth = data.get("yoy_growth") if isinstance(data.get("yoy_growth"), dict) else {}

            stmt_row_counts = {
                name: len((stmt or {}).get("rows") or [])
                for name, stmt in statements.items()
                if isinstance(stmt, dict)
            }
            latest_margin_period = max(margins.keys()) if margins else None
            latest_growth_period = max(yoy_growth.keys()) if yoy_growth else None
            has_data = any(cnt > 0 for cnt in stmt_row_counts.values())

            data["available"] = has_data
            data["summary"] = {
                "latest_margin_period": latest_margin_period,
                "latest_margins": margins.get(latest_margin_period) if latest_margin_period else {},
                "latest_growth_period": latest_growth_period,
                "latest_yoy_growth": yoy_growth.get(latest_growth_period) if latest_growth_period else {},
                "statement_row_counts": stmt_row_counts,
            }
            data["warnings"] = list(data.get("warnings") or [])
            data["read_only"] = True
            return data
        finally:
            await _aclose_if_possible(provider)
            await _aclose_if_possible(cache)

    try:
        return _run_async_safe(_fetch())
    except Exception as exc:
        return {
            "symbol": norm_sym,
            "available": False,
            "cik": None,
            "company_name": None,
            "period": clean_period,
            "statements": {},
            "margins": {},
            "yoy_growth": {},
            "summary": {},
            "warnings": [f"SEC financials unavailable for {norm_sym}: {exc}"],
            "source": "edgartools",
            "read_only": True,
        }


def handle_meridian_get_macro_snapshot(days: int = 90) -> Dict[str, Any]:
    """Strictly read-only yield curve, VIX, and macro spreads via FredProvider."""
    try:
        safe_days = max(1, min(int(days), 365))
    except (TypeError, ValueError):
        safe_days = 90

    async def _fetch() -> Dict[str, Any]:
        cfg_fn = _resolve_dep("get_terminal_config", "terminal.config", "get_config")
        cache_cls = _resolve_dep("SQLiteTTLCache", "terminal.cache", "SQLiteTTLCache")
        provider_cls = _resolve_dep("FredProvider", "terminal.providers.fred_provider", "FredProvider")

        cfg = cfg_fn()
        cache = cache_cls(cfg.cache_db)
        provider = None
        try:
            provider = provider_cls(config=cfg, cache=cache)
            res = provider.get_macro_snapshot(days=safe_days)
            raw = await res if inspect.isawaitable(res) else res
            snap = _to_jsonable(raw) if not isinstance(raw, dict) else _to_jsonable(raw)
            if not isinstance(snap, dict):
                snap = {"raw": snap}

            t10y2y = snap.get("t10y2y")
            curve_inverted = (float(t10y2y) < 0.0) if isinstance(t10y2y, (int, float)) else None
            history = snap.get("history") if isinstance(snap.get("history"), list) else []
            snap["spreads"] = {
                "t10y2y": t10y2y,
                "curve_inverted": curve_inverted,
            }
            snap["history_count"] = len(history)
            snap["warnings"] = list(snap.get("warnings") or [])
            snap["read_only"] = True
            return snap
        finally:
            await _aclose_if_possible(provider)
            await _aclose_if_possible(cache)

    try:
        return _run_async_safe(_fetch())
    except Exception as exc:
        return {
            "as_of": "",
            "yield_curve": [],
            "t10y2y": None,
            "vix": None,
            "dgs3mo": None,
            "fed_funds": None,
            "spreads": {"t10y2y": None, "curve_inverted": None},
            "history": [],
            "history_count": 0,
            "warnings": [f"Macro snapshot unavailable: {exc}"],
            "read_only": True,
        }


def handle_meridian_get_research_signal(
    symbol: str,
    history_limit: int = 10,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only latest PIT ResearchSignal + recent history summary via ResearchBridge."""
    norm_sym = (symbol or "").strip().upper()
    try:
        safe_limit = max(1, min(int(history_limit), 100))
    except (TypeError, ValueError):
        safe_limit = 10

    if not norm_sym:
        return {
            "symbol": "",
            "available": False,
            "latest": None,
            "ledger_hash_valid": None,
            "recent_count": 0,
            "history_summary": [],
            "warnings": ["Symbol must not be empty."],
            "read_only": True,
        }

    try:
        cfg_fn = _resolve_dep("get_terminal_config", "terminal.config", "get_config")
        bridge_cls = _resolve_dep("ResearchBridge", "terminal.research_bridge", "ResearchBridge")
        bridge_patched = _is_dep_patched("ResearchBridge", "terminal.research_bridge", "ResearchBridge")

        resolved_db = Path(db_path) if db_path is not None else Path(cfg_fn().cache_db)
        if not bridge_patched and not resolved_db.is_file():
            return {
                "symbol": norm_sym,
                "available": False,
                "latest": None,
                "ledger_hash_valid": None,
                "recent_count": 0,
                "history_summary": [],
                "warnings": [f"PIT research ledger not found at {resolved_db}; returning empty read-only result."],
                "read_only": True,
            }

        bridge = bridge_cls(db_path=resolved_db)
        latest = bridge.get_latest_signal(norm_sym)
        history = bridge.get_signal_history(norm_sym, limit=safe_limit) or []

        warnings: List[str] = []
        hash_valid: Optional[bool] = None
        if latest is None:
            warnings.append(f"No persisted PIT research signal found for {norm_sym}.")
        else:
            try:
                hash_valid = bool(verify_signal_hash(latest))
            except Exception:
                hash_valid = None

        history_summary: List[Dict[str, Any]] = []
        for item in history:
            d = _to_jsonable(item)
            if isinstance(d, dict):
                history_summary.append(
                    {
                        "as_of_utc": d.get("as_of_utc", ""),
                        "conviction_score": d.get("conviction_score"),
                        "risk_veto": d.get("risk_veto"),
                        "model_version": d.get("model_version", ""),
                        "catalyst_window": d.get("catalyst_window", ""),
                        "ledger_hash": d.get("ledger_hash", ""),
                    }
                )

        return {
            "symbol": norm_sym,
            "available": latest is not None,
            "latest": _to_jsonable(latest),
            "ledger_hash_valid": hash_valid,
            "recent_count": len(history_summary),
            "history_summary": history_summary,
            "warnings": warnings,
            "read_only": True,
        }
    except Exception as exc:
        return {
            "symbol": norm_sym,
            "available": False,
            "latest": None,
            "ledger_hash_valid": None,
            "recent_count": 0,
            "history_summary": [],
            "warnings": [f"Research signal unavailable for {norm_sym}: {exc}"],
            "read_only": True,
        }


def _evaluate_paper_shadow_readonly(
    evaluator_cls: Any,
    *,
    journal_dir: Optional[str] = None,
    reports_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Invoke PaperShadowEvaluator strictly read-only across supported method signatures."""
    evaluator = evaluator_cls()
    eval_fn = getattr(evaluator, "evaluate", None)
    if not callable(eval_fn):
        return {"available": False, "warnings": ["PaperShadowEvaluator.evaluate is not callable."]}

    sig = inspect.signature(eval_fn)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    call_kwargs: Dict[str, Any] = {}
    if journal_dir is not None and (accepts_kwargs or "journal_dir" in params):
        call_kwargs["journal_dir"] = journal_dir
    if reports_dir is not None and (accepts_kwargs or "reports_dir" in params):
        call_kwargs["reports_dir"] = reports_dir

    # Try calling with optional directory kwargs first; if required data args exist, load read-only data.
    try:
        return _to_jsonable(eval_fn(**call_kwargs))
    except TypeError:
        from tools.desk_data_loader import (
            DEFAULT_JOURNAL_DIR,
            load_drift_summaries,
            load_portfolio_state,
            load_shadow_trades,
        )

        j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
        pf = load_portfolio_state(journal_dir=j_dir)
        drifts = load_drift_summaries(journal_dir=j_dir, limit=60)
        shadows = load_shadow_trades(journal_dir=j_dir, limit=500)

        candidate_args: Dict[str, Any] = {
            "journal_dir": j_dir,
            "portfolio_state": pf,
            "drift_summaries": drifts,
            "shadow_trades": shadows,
            "closed_trades": list(pf.get("closed_trades") or []),
            "daily_returns": [],
            "shadow_days": len({str(d.get("session_date") or "") for d in drifts if d.get("session_date")}),
            "empirical_slippage_bps": 0.0,
            "ledger_drift_count": 0,
            "risk_breach_count": 0,
            "hot_path_p99_ms": 0.0,
        }
        filtered_kwargs = {
            k: v for k, v in candidate_args.items() if accepts_kwargs or k in params
        }
        return _to_jsonable(eval_fn(**filtered_kwargs))


def handle_meridian_get_promotion_scorecard(
    journal_dir: Optional[str] = None,
    reports_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only 20-day shadow promotion scorecard via evaluate_promotion_scorecard + PaperShadowEvaluator."""
    warnings: List[str] = []
    scorecard: Dict[str, Any] = {}

    try:
        eval_scorecard_fn = _resolve_dep(
            "evaluate_promotion_scorecard",
            "tools.promotion_scorecard",
            "evaluate_promotion_scorecard",
        )
        sc_kwargs: Dict[str, Any] = {}
        if journal_dir is not None:
            sc_kwargs["journal_dir"] = journal_dir
        if reports_dir is not None:
            sc_kwargs["reports_dir"] = reports_dir
        raw_sc = eval_scorecard_fn(**sc_kwargs)
        scorecard = _to_jsonable(raw_sc) if isinstance(raw_sc, dict) else {"raw": _to_jsonable(raw_sc)}
    except Exception as exc:
        warnings.append(f"evaluate_promotion_scorecard failed: {exc}")
        scorecard = {
            "available": False,
            "status": "BLOCKED",
            "all_gates_passed": False,
            "gates": [],
            "summary": {},
        }

    paper_shadow: Dict[str, Any]
    try:
        evaluator_cls = _resolve_dep(
            "PaperShadowEvaluator",
            "tools.promotion_scorecard",
            "PaperShadowEvaluator",
        )
        if evaluator_cls is not None:
            paper_shadow = _evaluate_paper_shadow_readonly(
                evaluator_cls,
                journal_dir=journal_dir,
                reports_dir=reports_dir,
            )
        else:
            paper_shadow = {
                "available": False,
                "status": scorecard.get("status", "IN_PROGRESS"),
                "warnings": ["PaperShadowEvaluator not installed in tools.promotion_scorecard."],
            }
            warnings.append("PaperShadowEvaluator not available; returning base promotion scorecard only.")
    except Exception as exc:
        paper_shadow = {
            "available": False,
            "status": "IN_PROGRESS",
            "warnings": [f"PaperShadowEvaluator read-only evaluation failed: {exc}"],
        }
        warnings.append(f"PaperShadowEvaluator failed: {exc}")

    existing_warnings = list(scorecard.get("warnings") or [])
    scorecard["paper_shadow"] = paper_shadow
    scorecard["warnings"] = existing_warnings + warnings
    scorecard["read_only"] = True
    return scorecard


def _get_kite_client_instance() -> Any:
    """Resolve KiteCLIClient lazily (honoring module-level overrides for tests)."""
    cls = _resolve_dep("KiteCLIClient", "tools.kite_cli_client", "KiteCLIClient")
    return cls()


def _get_india_market_service_instance(kite_client: Any = None) -> Any:
    """Resolve HybridIndiaMarketService lazily (honoring module-level overrides for tests)."""
    cls = _resolve_dep("HybridIndiaMarketService", "tools.india_market", "HybridIndiaMarketService")
    return cls(kite_client=kite_client)


def _is_kite_session_error(exc: Exception) -> bool:
    err_type = str(getattr(exc, "error_type", "") or "").lower()
    msg = str(exc or "").lower()
    return (
        "missingsession" in err_type
        or "session" in err_type
        or "missing session" in msg
        or "session expired" in msg
        or "kite auth login" in msg
    )


def handle_kite_doctor_status(no_live: bool = False) -> Dict[str, Any]:
    """Strictly read-only Kite CLI installation + redacted session check + IST market clock."""
    try:
        client = _get_kite_client_instance()
        installed = bool(client.is_installed())
        version = client.version() if installed else None
        doc: Dict[str, Any] = {}
        if installed:
            raw_doc = client.doctor(no_live=bool(no_live))
            if isinstance(raw_doc, dict):
                doc = raw_doc

        svc = _get_india_market_service_instance(kite_client=client)
        svc_status = svc.status() if hasattr(svc, "status") else {}
        if not isinstance(svc_status, dict):
            svc_status = {}

        session_active = bool(
            svc_status.get("session_active")
            if "session_active" in svc_status
            else doc.get("ok")
        )
        ist_market = svc_status.get("ist_market")
        if not isinstance(ist_market, dict):
            try:
                ind_mod = importlib.import_module("tools.india_market")
                ist_market = ind_mod.is_india_market_open()
            except Exception:
                ist_market = {"is_open": False, "session": "UNKNOWN", "ist_time": ""}

        raw_auth = doc.get("auth") if isinstance(doc.get("auth"), dict) else {}
        redacted_auth = {
            "user_id_present": bool((raw_auth.get("user_id") or {}).get("present")),
            "access_token_present": bool((raw_auth.get("access_token") or {}).get("present")),
            "redacted": True,
        }

        return _to_jsonable(
            {
                "installed": installed,
                "version": version or doc.get("version"),
                "session_active": session_active,
                "mode": "Live Kite" if session_active else "24/7 Public NSE/BSE Fallback",
                "ist_market": ist_market,
                "auth": redacted_auth,
                "api": doc.get("api") if isinstance(doc.get("api"), dict) else {},
                "setup": list(doc.get("setup") or []),
                "credentials_redacted": True,
                "login_hint": "" if session_active else "Run `kite auth login` in your terminal.",
                "read_only": True,
            }
        )
    except Exception as exc:
        return {
            "installed": False,
            "version": None,
            "session_active": False,
            "mode": "24/7 Public NSE/BSE Fallback",
            "ist_market": {"is_open": False, "session": "UNKNOWN", "ist_time": ""},
            "auth": {"user_id_present": False, "access_token_present": False, "redacted": True},
            "api": {},
            "setup": [],
            "credentials_redacted": True,
            "login_hint": "Run `kite auth login` in your terminal.",
            "warnings": [f"Kite doctor status check failed: {exc}"],
            "read_only": True,
        }


def handle_india_market_quote(symbol: str) -> Dict[str, Any]:
    """Strictly read-only hybrid Indian market quote in INR (Live Kite -> yfinance fallback)."""
    clean_sym = (symbol or "").strip()
    if not clean_sym:
        return {
            "ok": False,
            "symbol": "",
            "currency": "INR",
            "warnings": ["Symbol must not be empty."],
            "read_only": True,
        }
    try:
        client = _get_kite_client_instance()
        svc = _get_india_market_service_instance(kite_client=client)
        quote = svc.get_quote(clean_sym)
        out = _to_jsonable(quote) if isinstance(quote, dict) else {"raw": _to_jsonable(quote)}
        out.setdefault("currency", "INR")
        out["ok"] = out.get("last_price") is not None
        out["read_only"] = True
        return out
    except Exception as exc:
        return {
            "ok": False,
            "symbol": clean_sym,
            "currency": "INR",
            "last_price": None,
            "source": "error",
            "warnings": [f"Indian market quote unavailable for {clean_sym}: {exc}"],
            "read_only": True,
        }


def handle_kite_search_instruments(
    query: str,
    exchange: Optional[str] = "NSE",
    limit: int = 20,
) -> Dict[str, Any]:
    """Strictly read-only offline instrument search via HybridIndiaMarketService."""
    clean_q = (query or "").strip()
    try:
        safe_limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        safe_limit = 20
    clean_exch = exchange.strip().upper() if isinstance(exchange, str) and exchange.strip() else None

    if not clean_q:
        return {
            "query": "",
            "exchange": clean_exch,
            "count": 0,
            "matches": [],
            "warnings": ["Query must not be empty."],
            "read_only": True,
        }
    try:
        client = _get_kite_client_instance()
        svc = _get_india_market_service_instance(kite_client=client)
        matches = svc.search_instruments(clean_q, exchange=clean_exch, limit=safe_limit) or []
        json_matches = _to_jsonable(list(matches))
        return {
            "query": clean_q,
            "exchange": clean_exch,
            "count": len(json_matches),
            "matches": json_matches,
            "read_only": True,
        }
    except Exception as exc:
        return {
            "query": clean_q,
            "exchange": clean_exch,
            "count": 0,
            "matches": [],
            "warnings": [f"Instrument search unavailable: {exc}"],
            "read_only": True,
        }


def handle_kite_portfolio_snapshot(
    include_mtf_only: bool = False,
    include_mf: bool = True,
) -> Dict[str, Any]:
    """Strictly read-only Zerodha Kite holdings, positions, margins, and mutual funds snapshot."""
    warnings: List[str] = []
    try:
        client = _get_kite_client_instance()
        if not client.is_installed():
            return {
                "ok": False,
                "installed": False,
                "session_active": False,
                "needs_login": True,
                "hint": "Kite CLI is not installed. Install kite CLI and run `kite auth login`.",
                "currency": "INR",
                "holdings": [],
                "positions": {"net": [], "day": []},
                "margins": {},
                "mf_holdings": [],
                "mf_sips": [],
                "warnings": ["Kite CLI binary not installed."],
                "read_only": True,
            }

        holdings: List[Any] = []
        positions: Dict[str, Any] = {"net": [], "day": []}
        margins: Dict[str, Any] = {}
        mf_holdings: List[Any] = []
        mf_sips: List[Any] = []
        needs_login = False

        try:
            holdings = client.get_holdings(mtf_only=bool(include_mtf_only)) or []
        except Exception as exc:
            if _is_kite_session_error(exc):
                needs_login = True
            warnings.append(f"holdings: {exc}")

        if not needs_login:
            try:
                if hasattr(client, "get_positions_raw"):
                    raw_pos = client.get_positions_raw() or {}
                    positions = raw_pos if isinstance(raw_pos, dict) else {"net": list(raw_pos), "day": []}
                else:
                    positions = {"net": client.get_positions() or [], "day": []}
            except Exception as exc:
                if _is_kite_session_error(exc):
                    needs_login = True
                warnings.append(f"positions: {exc}")

            try:
                margins = client.get_margins() or {}
            except Exception as exc:
                if _is_kite_session_error(exc):
                    needs_login = True
                warnings.append(f"margins: {exc}")

            if include_mf:
                try:
                    mf_holdings = client.get_mf_holdings() or []
                except Exception as exc:
                    warnings.append(f"mf_holdings: {exc}")
                try:
                    mf_sips = client.get_mf_sips() or []
                except Exception as exc:
                    warnings.append(f"mf_sips: {exc}")

        if needs_login:
            return {
                "ok": False,
                "installed": True,
                "session_active": False,
                "needs_login": True,
                "hint": "Run `kite auth login` in your terminal to inspect Zerodha portfolio, margins, and mutual funds.",
                "currency": "INR",
                "holdings": [],
                "positions": {"net": [], "day": []},
                "margins": {},
                "mf_holdings": [],
                "mf_sips": [],
                "warnings": warnings,
                "read_only": True,
            }

        return _to_jsonable(
            {
                "ok": True,
                "installed": True,
                "session_active": True,
                "needs_login": False,
                "currency": "INR",
                "holdings": holdings,
                "positions": positions,
                "margins": margins,
                "mf_holdings": mf_holdings,
                "mf_sips": mf_sips,
                "warnings": warnings,
                "read_only": True,
            }
        )
    except Exception as exc:
        return {
            "ok": False,
            "installed": False,
            "session_active": False,
            "needs_login": True,
            "hint": "Run `kite auth login` in your terminal.",
            "currency": "INR",
            "holdings": [],
            "positions": {"net": [], "day": []},
            "margins": {},
            "mf_holdings": [],
            "mf_sips": [],
            "warnings": [f"Kite portfolio snapshot unavailable: {exc}"],
            "read_only": True,
        }


def handle_kite_option_chain(
    underlying: str = "NIFTY",
    expiry: Optional[str] = None,
    strikes: int = 10,
) -> Dict[str, Any]:
    """Strictly read-only NFO/BFO option chain + PCR via HybridIndiaMarketService."""
    clean_und = (underlying or "NIFTY").strip().upper()
    try:
        safe_strikes = max(1, min(int(strikes), 30))
    except (TypeError, ValueError):
        safe_strikes = 10
    clean_exp = expiry.strip() if isinstance(expiry, str) and expiry.strip() else None

    try:
        client = _get_kite_client_instance()
        svc = _get_india_market_service_instance(kite_client=client)
        chain = svc.get_option_chain(
            underlying=clean_und,
            expiry=clean_exp,
            strikes=safe_strikes,
        )
        out = _to_jsonable(chain) if isinstance(chain, dict) else {"raw": _to_jsonable(chain)}
        if "ok" not in out:
            out["ok"] = not bool(out.get("needs_login"))
        out["read_only"] = True
        return out
    except Exception as exc:
        return {
            "ok": False,
            "needs_login": _is_kite_session_error(exc),
            "underlying": clean_und,
            "hint": "Run `kite auth login` in your terminal for live NFO/BFO option chains.",
            "warnings": [f"Option chain unavailable for {clean_und}: {exc}"],
            "read_only": True,
        }


def handle_kite_order_dry_run(
    exchange: str,
    tradingsymbol: str,
    transaction_type: str,
    order_type: str,
    quantity: int,
    product: str = "CNC",
    price: Optional[float] = None,
    trigger_price: Optional[float] = None,
    validity: str = "DAY",
    variety: str = "regular",
    tag: Optional[str] = None,
    confirm: bool = False,
) -> Dict[str, Any]:
    """
    Strictly DRY-RUN ONLY Zerodha Kite order preview + margin + statutory charge estimation.
    NEVER invokes submit_order or passes --confirm.
    """
    if confirm:
        return {
            "ok": False,
            "dry_run_only": True,
            "confirmed": False,
            "error": "Live order execution (--confirm) is strictly forbidden on kite_order_dry_run.",
        }

    clean_exch = str(exchange or "NSE").strip().upper()
    clean_sym = str(tradingsymbol or "").strip().upper()
    clean_tx = str(transaction_type or "BUY").strip().upper()
    clean_ot = str(order_type or "LIMIT").strip().upper()
    clean_prod = str(product or "CNC").strip().upper()
    clean_qty = max(1, int(quantity))
    clean_var = str(variety or "regular").strip().lower()

    if not clean_sym:
        return {
            "ok": False,
            "dry_run_only": True,
            "confirmed": False,
            "error": "tradingsymbol must not be empty.",
        }

    warnings: List[str] = []
    preview: Optional[Dict[str, Any]] = None
    margins: Any = None
    charges: Any = None
    needs_login = False

    order_spec: Dict[str, Any] = {
        "exchange": clean_exch,
        "tradingsymbol": clean_sym,
        "transaction_type": clean_tx,
        "variety": clean_var,
        "product": clean_prod,
        "order_type": clean_ot,
        "quantity": clean_qty,
        "price": float(price or 0.0),
        "trigger_price": float(trigger_price or 0.0),
    }

    try:
        client = _get_kite_client_instance()
        try:
            preview = client.preview_order(
                exchange=clean_exch,
                tradingsymbol=clean_sym,
                transaction_type=clean_tx,
                order_type=clean_ot,
                quantity=clean_qty,
                product=clean_prod,
                price=float(price) if price is not None and float(price) > 0 else None,
                trigger_price=float(trigger_price) if trigger_price is not None and float(trigger_price) > 0 else None,
                validity=validity,
                variety=clean_var,
                tag=tag,
            )
        except Exception as exc:
            if _is_kite_session_error(exc):
                needs_login = True
            warnings.append(f"preview_order: {exc}")

        try:
            margins = client.calculate_order_margins([order_spec])
        except Exception as exc:
            if _is_kite_session_error(exc):
                needs_login = True
            warnings.append(f"calculate_order_margins: {exc}")

        try:
            charges = client.calculate_order_charges([order_spec])
        except Exception as exc:
            if _is_kite_session_error(exc):
                needs_login = True
            warnings.append(f"calculate_order_charges: {exc}")

        return _to_jsonable(
            {
                "ok": preview is not None,
                "dry_run_only": True,
                "confirmed": False,
                "needs_login": needs_login,
                "hint": "Run `kite auth login` in your terminal for live margin/charge simulation." if needs_login else "",
                "order_spec": order_spec,
                "preview": preview,
                "margins": margins,
                "charges": charges,
                "warnings": warnings,
            }
        )
    except Exception as exc:
        return {
            "ok": False,
            "dry_run_only": True,
            "confirmed": False,
            "needs_login": _is_kite_session_error(exc),
            "order_spec": order_spec,
            "preview": None,
            "margins": None,
            "charges": None,
            "warnings": [f"Dry-run preview failed: {exc}"],
        }


def _normalize_symbol_list_arg(symbols: Any) -> Optional[List[str]]:
    if symbols is None:
        return None
    if isinstance(symbols, str):
        parsed = [part.strip().upper() for part in symbols.split(",") if part.strip()]
        return parsed or None
    if isinstance(symbols, (list, tuple, set)):
        parsed = [str(part).strip().upper() for part in symbols if str(part).strip()]
        return parsed or None
    cleaned = str(symbols).strip().upper()
    return [cleaned] if cleaned else None


def handle_nyse_imbalance_snapshot(
    auction_type: str = "CLOSE",
    symbols: Any = None,
    sim: bool = False,
    limit: int = 25,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only NYSE auction imbalance universe snapshot."""
    from tools.nyse_imbalance import NYSEImbalanceService, NYSEImbalanceStore

    safe_limit = max(1, min(int(limit), 200))
    sym_list = _normalize_symbol_list_arg(symbols)
    store = NYSEImbalanceStore(db_path=db_path) if db_path else None
    svc = NYSEImbalanceService(store=store)
    result = svc.get_snapshot(
        auction_type=auction_type,
        symbols=sym_list,
        sim=bool(sim),
        limit=safe_limit,
    )
    out = _to_jsonable(result)
    out["read_only"] = True
    return out


def handle_nyse_imbalance_symbol(
    symbol: str,
    auction_type: str = "CLOSE",
    sim: bool = False,
    limit: int = 40,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only NYSE auction imbalance trajectory for a single symbol."""
    from tools.nyse_imbalance import NYSEImbalanceService, NYSEImbalanceStore

    clean_sym = str(symbol or "").strip().upper()
    if not clean_sym:
        raise ValueError("symbol must be non-empty")
    safe_limit = max(2, min(int(limit), 200))
    store = NYSEImbalanceStore(db_path=db_path) if db_path else None
    svc = NYSEImbalanceService(store=store)
    result = svc.get_history(
        symbol=clean_sym,
        auction_type=auction_type,
        sim=bool(sim),
        limit=safe_limit,
    )
    analytics = result.get("analytics") or {}
    out = _to_jsonable(result)
    out["latest"] = _to_jsonable(analytics.get("latest"))
    out["read_only"] = True
    return out


def handle_nyse_clearing_price_calc(
    reference_price: float,
    orders: List[Dict[str, Any]],
    lower_collar: Optional[float] = None,
    upper_collar: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministic NYSE Rule 7.35P auction clearing-price calculation."""
    from tools.nyse_imbalance import AuctionOrder, compute_auction_clearing_price

    if not isinstance(orders, (list, tuple)):
        raise ValueError("orders must be a list of order objects")
    parsed_orders = [
        o if isinstance(o, AuctionOrder) else AuctionOrder(**o)
        for o in orders
    ]
    res = compute_auction_clearing_price(
        orders=parsed_orders,
        reference_price=float(reference_price),
        lower_collar=float(lower_collar) if lower_collar is not None else None,
        upper_collar=float(upper_collar) if upper_collar is not None else None,
    )
    out = _to_jsonable(res.model_dump())
    out["read_only"] = True
    return out


def handle_related_companies_network(
    symbol: str,
    depth: int = 1,
    max_peers: int = 10,
    enrich: bool = False,
    check_mutual: bool = True,
) -> Dict[str, Any]:
    """Strictly read-only live related companies peer network graph."""
    from tools.related_companies import RelatedCompaniesService

    clean_sym = str(symbol or "").strip().upper()
    if not clean_sym:
        raise ValueError("symbol must be non-empty")
    safe_depth = max(1, min(int(depth), 2))
    safe_max_peers = max(1, min(int(max_peers), 25))

    svc = RelatedCompaniesService()
    graph = svc.get_network_sync(
        symbol=clean_sym,
        depth=safe_depth,
        max_peers=safe_max_peers,
        enrich=bool(enrich),
        check_mutual=bool(check_mutual),
    )
    out = _to_jsonable(graph.model_dump())
    out["read_only"] = True
    return out


def dispatch_tool(
    tool_name: str,
    arguments: Dict[str, Any],
    ledger: Optional[ProvenanceLedger] = None,
    current_step: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute tool by name with arguments, optionally resolving zero-copy ledger refs."""
    if ledger is not None and arguments:
        arguments, _refs, ref_errors = resolve_ledger_refs(arguments, ledger, current_step=current_step)
        if ref_errors:
            raise ValueError(f"Ledger reference resolution failed for '{tool_name}': {'; '.join(ref_errors)}")
    if tool_name == "resolve_ticker":
        return handle_resolve_ticker(arguments.get("query", ""))
    elif tool_name == "get_live_quote":
        return handle_get_live_quote(arguments.get("symbol", ""))
    elif tool_name == "get_options_chain":
        return handle_get_options_chain(
            symbol=arguments.get("symbol", ""),
            expiration=arguments.get("expiration")
        )
    elif tool_name == "calculate_options_greeks":
        return handle_calculate_options_greeks(
            spot=float(arguments["spot"]),
            strike=float(arguments["strike"]),
            dte=int(arguments["dte"]),
            iv=float(arguments["iv"]),
            r=float(arguments.get("r", 0.045)),
            option_type=arguments.get("option_type", "call")
        )
    elif tool_name == "analyze_options_strategy":
        return handle_analyze_options_strategy(
            symbol=arguments["symbol"],
            spot=float(arguments["spot"]),
            legs=arguments["legs"]
        )
    elif tool_name == "simulate_econometric_probability":
        return handle_simulate_econometric_probability(
            mode=arguments["mode"],
            spot=float(arguments["spot"]),
            dte=int(arguments.get("dte", 30)),
            volatility=float(arguments.get("volatility", 0.25)),
            target_price=float(arguments["target_price"]) if "target_price" in arguments and arguments["target_price"] is not None else None,
            drift=float(arguments.get("drift", 0.045)),
            lower_barrier=float(arguments["lower_barrier"]) if "lower_barrier" in arguments and arguments["lower_barrier"] is not None else None,
            upper_barrier=float(arguments["upper_barrier"]) if "upper_barrier" in arguments and arguments["upper_barrier"] is not None else None,
            legs=arguments.get("legs")
        )
    elif tool_name == "execute_paper_trade":
        return handle_execute_paper_trade(
            symbol=arguments["symbol"],
            asset_class=arguments["asset_class"],
            side=arguments["side"],
            quantity=float(arguments["quantity"]),
            price=float(arguments["price"]),
            strategy_type=arguments.get("strategy_type", "Standard"),
            multiplier=float(arguments.get("multiplier", 1.0)),
            margin_per_unit=float(arguments.get("margin_per_unit", 0.0)),
            notes=arguments.get("notes", ""),
            thesis=arguments.get("thesis"),
            invalidation_condition=arguments.get("invalidation_condition"),
            review_date=arguments.get("review_date")
        )
    elif tool_name == "get_paper_portfolio":
        return handle_get_paper_portfolio()
    elif tool_name == "close_paper_position":
        exit_p = float(arguments["exit_price"]) if "exit_price" in arguments and arguments["exit_price"] is not None else None
        return handle_close_paper_position(
            position_id=arguments["position_id"],
            exit_price=exit_p,
            reason=arguments.get("reason", "Market Close")
        )
    elif tool_name == "run_multi_asset_committee":
        return handle_run_multi_asset_committee(
            portfolio_name=arguments["portfolio_name"],
            total_capital=float(arguments["total_capital"]),
            allocations=arguments["allocations"]
        )
    elif tool_name == "run_markowitz_optimization":
        return handle_run_markowitz_optimization(
            tickers=arguments.get("tickers"),
            period=arguments.get("period", "2y"),
            prices=arguments.get("prices"),
            risk_free_rate=float(arguments.get("risk_free_rate", 0.04)),
            n_simulations=int(arguments.get("n_simulations", 10_000)),
            min_weight=float(arguments.get("min_weight", 0.0)),
            max_weight=float(arguments.get("max_weight", 1.0)),
            cov_method=arguments.get("cov_method", "ledoit_wolf"),
            agent_views=arguments.get("agent_views"),
            view_confidence=float(arguments.get("view_confidence", 0.30)),
            frontier_points=int(arguments.get("frontier_points", 50)),
            seed=int(arguments.get("seed", 42)),
            enforce_risk_sentry=bool(arguments.get("enforce_risk_sentry", True)),
        )
    elif tool_name == "run_ma_crossover_backtest":
        return handle_run_ma_crossover_backtest(
            ticker=arguments.get("ticker", "SPY"),
            period=arguments.get("period", "3y"),
            prices=arguments.get("prices"),
            fast_window=int(arguments.get("fast_window", 50)),
            slow_window=int(arguments.get("slow_window", 200)),
            initial_capital=float(arguments.get("initial_capital", 100_000.0)),
            slippage_bps=float(arguments.get("slippage_bps", 5.0)),
            commission_bps=float(arguments.get("commission_bps", 1.0)),
            risk_free_rate=float(arguments.get("risk_free_rate", 0.04)),
            cash_earns_rf=bool(arguments.get("cash_earns_rf", False)),
        )
    elif tool_name == "meridian_get_desk_risk_state":
        return handle_meridian_get_desk_risk_state(
            portfolio_file=arguments.get("portfolio_file"),
            watchlist_file=arguments.get("watchlist_file"),
        )
    elif tool_name == "meridian_get_market_bars":
        return handle_meridian_get_market_bars(
            symbol=str(arguments.get("symbol", "")),
            timeframe=str(arguments.get("timeframe", "1D")),
            limit=int(arguments.get("limit", 60)),
            sim=bool(arguments.get("sim", False)),
        )
    elif tool_name == "meridian_get_sec_financials":
        return handle_meridian_get_sec_financials(
            symbol=str(arguments.get("symbol", "")),
            period=str(arguments.get("period", "annual")),
            periods=int(arguments.get("periods", 4)),
        )
    elif tool_name == "meridian_get_macro_snapshot":
        return handle_meridian_get_macro_snapshot(
            days=int(arguments.get("days", 90)),
        )
    elif tool_name == "meridian_get_research_signal":
        return handle_meridian_get_research_signal(
            symbol=str(arguments.get("symbol", "")),
            history_limit=int(arguments.get("history_limit", 10)),
            db_path=arguments.get("db_path"),
        )
    elif tool_name == "meridian_get_promotion_scorecard":
        return handle_meridian_get_promotion_scorecard(
            journal_dir=arguments.get("journal_dir"),
            reports_dir=arguments.get("reports_dir"),
        )
    elif tool_name == "kite_doctor_status":
        return handle_kite_doctor_status(
            no_live=bool(arguments.get("no_live", False)),
        )
    elif tool_name == "india_market_quote":
        return handle_india_market_quote(
            symbol=str(arguments.get("symbol", "")),
        )
    elif tool_name == "kite_search_instruments":
        return handle_kite_search_instruments(
            query=str(arguments.get("query", "")),
            exchange=arguments.get("exchange", "NSE"),
            limit=int(arguments.get("limit", 20)),
        )
    elif tool_name == "kite_portfolio_snapshot":
        return handle_kite_portfolio_snapshot(
            include_mtf_only=bool(arguments.get("include_mtf_only", False)),
            include_mf=bool(arguments.get("include_mf", True)),
        )
    elif tool_name == "kite_option_chain":
        return handle_kite_option_chain(
            underlying=str(arguments.get("underlying", "NIFTY")),
            expiry=arguments.get("expiry"),
            strikes=int(arguments.get("strikes", 10)),
        )
    elif tool_name == "kite_order_dry_run":
        return handle_kite_order_dry_run(
            exchange=str(arguments.get("exchange", "NSE")),
            tradingsymbol=str(arguments.get("tradingsymbol", "")),
            transaction_type=str(arguments.get("transaction_type", "BUY")),
            order_type=str(arguments.get("order_type", "LIMIT")),
            quantity=int(arguments.get("quantity", 1)),
            product=str(arguments.get("product", "CNC")),
            price=float(arguments["price"]) if arguments.get("price") is not None else None,
            trigger_price=float(arguments["trigger_price"]) if arguments.get("trigger_price") is not None else None,
            validity=str(arguments.get("validity", "DAY")),
            variety=str(arguments.get("variety", "regular")),
            tag=arguments.get("tag"),
            confirm=bool(arguments.get("confirm", False)),
        )
    elif tool_name == "nyse_imbalance_snapshot":
        return handle_nyse_imbalance_snapshot(
            auction_type=str(arguments.get("auction_type", "CLOSE")),
            symbols=arguments.get("symbols"),
            sim=bool(arguments.get("sim", False)),
            limit=int(arguments.get("limit", 25)),
            db_path=arguments.get("db_path"),
        )
    elif tool_name == "nyse_imbalance_symbol":
        return handle_nyse_imbalance_symbol(
            symbol=str(arguments.get("symbol", "")),
            auction_type=str(arguments.get("auction_type", "CLOSE")),
            sim=bool(arguments.get("sim", False)),
            limit=int(arguments.get("limit", 40)),
            db_path=arguments.get("db_path"),
        )
    elif tool_name == "nyse_clearing_price_calc":
        return handle_nyse_clearing_price_calc(
            reference_price=float(arguments["reference_price"]),
            orders=arguments["orders"],
            lower_collar=float(arguments["lower_collar"]) if arguments.get("lower_collar") is not None else None,
            upper_collar=float(arguments["upper_collar"]) if arguments.get("upper_collar") is not None else None,
        )
    elif tool_name == "related_companies_network":
        return handle_related_companies_network(
            symbol=str(arguments.get("symbol", "")),
            depth=int(arguments.get("depth", 1)),
            max_peers=int(arguments.get("max_peers", 10)),
            enrich=bool(arguments.get("enrich", False)),
            check_mutual=bool(arguments.get("check_mutual", True)),
        )
    else:
        raise ValueError(f"Unknown tool '{tool_name}'")


# =============================================================================
# JSON-RPC 2.0 / MCP PROTOCOL ENGINE OVER STDIO
# =============================================================================

def send_json_response(payload: Dict[str, Any]) -> None:
    """Send single-line JSON message on stdout followed by newline."""
    json_str = json.dumps(payload)
    sys.stdout.write(json_str + "\n")
    sys.stdout.flush()


def log_debug(msg: str) -> None:
    """Log strictly to stderr so stdout JSON-RPC framing is never contaminated."""
    sys.stderr.write(f"[MCP Server] {msg}\n")
    sys.stderr.flush()


def process_message(
    request: Dict[str, Any],
    ledger: Optional[ProvenanceLedger] = None,
    current_step: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Process incoming JSON-RPC 2.0 MCP message."""
    method = request.get("method")
    req_id = request.get("id")
    params = request.get("params", {})

    log_debug(f"Handling method: {method} (id: {req_id})")

    # 1. MCP Handshake / Initialization
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {}
                },
                "serverInfo": {
                    "name": "meridian-finance-workstation",
                    "version": "1.0.0"
                }
            }
        }

    # 2. Initialized Notification (no response needed per JSON-RPC)
    elif method == "notifications/initialized":
        log_debug("Client initialized.")
        return None

    # 3. Ping
    elif method == "ping":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {}
        }

    # 4. List Tools
    elif method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": MCP_TOOLS
            }
        }

    # 5. Call Tool
    elif method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        try:
            result_data = dispatch_tool(tool_name, arguments, ledger=ledger, current_step=current_step)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result_data, indent=2)
                        }
                    ],
                    "isError": False
                }
            }
        except Exception as e:
            err_msg = f"Error executing tool '{tool_name}': {str(e)}\n{traceback.format_exc()}"
            log_debug(err_msg)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({
                                "error": str(e),
                                "tool": tool_name,
                                "traceback": traceback.format_exc()
                            }, indent=2)
                        }
                    ],
                    "isError": True
                }
            }

    # 6. Resources List (Standard MCP fallback)
    elif method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"resources": []}
        }

    # 7. Prompts List (Standard MCP fallback)
    elif method == "prompts/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"prompts": []}
        }

    # Unknown method
    else:
        if req_id is not None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Method '{method}' not found"
                }
            }
        return None


def run_mcp_server() -> None:
    """Run JSON-RPC MCP server reading line-by-line from stdin."""
    log_debug("Meridian Finance MCP Server started. Listening on stdin...")

    while True:
        try:
            line = sys.stdin.readline()
            if not line:
                break

            line_clean = line.strip()
            if not line_clean:
                continue

            # Support Content-Length header framing if client sends HTTP-like headers
            if line_clean.lower().startswith("content-length:"):
                try:
                    content_length = int(line_clean.split(":")[1].strip())
                    # Consume following blank lines
                    while True:
                        hdr = sys.stdin.readline().strip()
                        if not hdr:
                            break
                    body = sys.stdin.read(content_length)
                    request = json.loads(body)
                except Exception as e:
                    log_debug(f"Error parsing content-length body: {e}")
                    continue
            else:
                # Standard line-delimited JSON
                try:
                    request = json.loads(line_clean)
                except json.JSONDecodeError as e:
                    log_debug(f"JSON decode error: {e} for line: {line_clean}")
                    continue

            response = process_message(request)
            if response is not None:
                send_json_response(response)

        except KeyboardInterrupt:
            log_debug("Server terminated by user.")
            break
        except Exception as e:
            log_debug(f"Unexpected loop exception: {e}\n{traceback.format_exc()}")


if __name__ == "__main__":
    run_mcp_server()
