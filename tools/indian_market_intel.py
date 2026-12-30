"""
tools/indian_market_intel.py
Indian Market (NSE/BSE) Macro Pulse, Strategy Presets, and Zerodha Kite Portfolio Bridge.

Provides:
1. Live India Macro & Risk Regime Pulse (`^NSEI` Nifty 50, `^NSEBANK` Bank Nifty,
   `^INDIAVIX` India VIX, `GOLDBEES.NS` safe-haven flow) via Kite CLI -> yfinance fallback.
2. Curated Indian Auto-Pilot Strategy Presets (`NIFTY50_SWING`, `NSE_INTRADAY_ORB`,
   `INDIA_DEFENSIVE_CORE`) calibrated to INR (`₹10,00,000` baseline) and NSE IST hours.
3. Safe 1-click Kite Holdings -> Indian Paper Portfolio importer (read-only Kite CLI).
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

import yfinance as yf

from tools.kite_client import KiteClient, to_yahoo_indian_symbol
from tools.paper_trading import PaperTradingEngine, get_paper_trading_engine

INDIA_STRATEGY_PRESETS: Dict[str, Dict[str, Any]] = {
    "NIFTY50_SWING": {
        "label": "🇮🇳 Nifty 50 Swing Momentum (Delivery CNC)",
        "description": "15m/1d momentum + Monte Carlo CVaR gate on Nifty 50 blue chips with 10% stop / 25% target.",
        "overrides": {
            "market_region": "IN",
            "chart_interval": "15m",
            "chart_period": "5d",
            "enable_day_trading_mode": False,
            "equity_stop_loss_pct": 10.0,
            "equity_take_profit_pct": 25.0,
            "trailing_activation_pct": 10.0,
            "trailing_drawdown_pct": 4.0,
            "cash_reserve_usd": 100_000.0,
            "min_deploy_buffer_usd": 25_000.0,
            "min_order_usd": 15_000.0,
            "mirror_to_alpaca": False,
            "mirror_to_kite_dry_run": True,
        },
    },
    "NSE_INTRADAY_ORB": {
        "label": "⚡ NSE Intraday 5m ORB (MIS Simulation)",
        "description": "5m intraday Opening Range / momentum scalping with tight 3.5% stop / 8% target and 15:10 IST cutoff.",
        "overrides": {
            "market_region": "IN",
            "chart_interval": "5m",
            "chart_period": "5d",
            "enable_day_trading_mode": True,
            "intraday_stop_loss_pct": 3.5,
            "intraday_take_profit_pct": 8.0,
            "intraday_trailing_activation_pct": 3.5,
            "intraday_trailing_drawdown_pct": 1.2,
            "cash_reserve_usd": 150_000.0,
            "min_deploy_buffer_usd": 25_000.0,
            "min_order_usd": 15_000.0,
            "mirror_to_alpaca": False,
            "mirror_to_kite_dry_run": True,
        },
    },
    "INDIA_DEFENSIVE_CORE": {
        "label": "🛡️ Defensive India Core (Index + Gold Hedge)",
        "description": "Conservative allocation prioritizing NIFTYBEES.NS, GOLDBEES.NS, FMCG, and Pharma leaders.",
        "overrides": {
            "market_region": "IN",
            "chart_interval": "1h",
            "chart_period": "1mo",
            "enable_day_trading_mode": False,
            "equity_stop_loss_pct": 8.0,
            "equity_take_profit_pct": 18.0,
            "trailing_activation_pct": 8.0,
            "trailing_drawdown_pct": 3.0,
            "mc_min_win_prob_pct": 55.0,
            "mc_max_cvar_95_pct": 16.0,
            "cash_reserve_usd": 200_000.0,
            "min_deploy_buffer_usd": 25_000.0,
            "min_order_usd": 20_000.0,
            "mirror_to_alpaca": False,
            "mirror_to_kite_dry_run": True,
        },
    },
}


def get_india_macro_pulse(kite_client: Optional[KiteClient] = None) -> Dict[str, Any]:
    """
    Fetch live India market regime snapshot (`^NSEI`, `^NSEBANK`, `^INDIAVIX`, `GOLDBEES.NS`).
    Prefers Kite CLI quotes when authenticated; falls back cleanly to yfinance.
    """
    symbols = ["^NSEI", "^NSEBANK", "^INDIAVIX", "GOLDBEES.NS"]
    kc = kite_client or KiteClient()
    kite_quotes: Dict[str, Dict[str, Any]] = {}
    if kc.is_authenticated():
        try:
            kite_quotes = kc.get_quotes(symbols)
        except Exception:
            kite_quotes = {}

    metrics: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        kq = kite_quotes.get(sym)
        if kq and float(kq.get("last_price") or 0.0) > 0 and float(kq.get("close") or 0.0) > 0:
            px = float(kq["last_price"])
            prev = float(kq["close"])
            metrics[sym] = {
                "price": round(px, 2),
                "change_pct": round(((px - prev) / prev) * 100.0, 2),
                "source": "kite_cli",
            }
            continue
        try:
            hist = yf.Ticker(sym).history(period="5d", interval="1d")
            if hist is not None and not hist.empty and "Close" in hist.columns:
                closes = hist["Close"].dropna()
                if len(closes) >= 1:
                    px = float(closes.iloc[-1])
                    prev = float(closes.iloc[-2]) if len(closes) >= 2 else px
                    chg = ((px - prev) / prev) * 100.0 if prev > 0 else 0.0
                    metrics[sym] = {
                        "price": round(px, 2),
                        "change_pct": round(chg, 2),
                        "source": "yfinance",
                    }
        except Exception:
            continue

    nifty = metrics.get("^NSEI") or {}
    vix = metrics.get("^INDIAVIX") or {}
    vix_val = float(vix.get("price") or 14.0)
    nifty_chg = float(nifty.get("change_pct") or 0.0)

    if vix_val >= 22.0 or nifty_chg <= -1.25:
        regime = "RISK_OFF_VOLATILE"
    elif vix_val <= 15.0 and nifty_chg >= 0.35:
        regime = "RISK_ON_TRENDING"
    else:
        regime = "BALANCED_ROTATION"

    return {
        "regime": regime,
        "metrics": metrics,
        "as_of_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def sync_kite_holdings_to_indian_paper(
    *,
    engine: Optional[PaperTradingEngine] = None,
    kite_client: Optional[KiteClient] = None,
) -> Dict[str, Any]:
    """
    Mirror live Zerodha Kite CNC holdings into the Indian INR paper portfolio
    so Auto-Pilot can monitor technical exits, RSI locks, and Monte Carlo CVaR on them.
    """
    kc = kite_client or KiteClient()
    if not kc.is_authenticated():
        return {"ok": False, "imported": 0, "message": "Kite CLI not logged in. Run `kite auth login` first."}

    ok, holdings, err = kc.get_holdings()
    if not ok:
        return {"ok": False, "imported": 0, "message": err}
    if not holdings:
        return {"ok": True, "imported": 0, "message": "No holdings found in Kite account."}

    pe = engine or get_paper_trading_engine(market_region="IN")
    state = pe.load_portfolio()
    existing_syms = {str(p.get("symbol") or "").upper() for p in state.get("positions", [])}

    imported: List[str] = []
    skipped: List[str] = []
    for h in holdings:
        exch = str(h.get("exchange") or "NSE").strip().upper()
        ts = str(h.get("tradingsymbol") or "").strip().upper()
        qty = float(h.get("quantity") or 0.0) + float(h.get("t1_quantity") or 0.0)
        px = float(h.get("last_price") or h.get("average_price") or 0.0)
        if not ts or qty <= 0 or px <= 0:
            continue
        yf_sym = to_yahoo_indian_symbol(f"{exch}:{ts}")
        if yf_sym in existing_syms:
            skipped.append(yf_sym)
            continue
        ok_t, msg_t, _ = pe.execute_trade(
            symbol=yf_sym,
            asset_class="Equities",
            side="BUY",
            quantity=qty,
            price=px,
            strategy_type="Kite Holdings Shadow Sync",
            routing_venue=exch,
            thesis=f"Mirrored live Zerodha Kite holding {exch}:{ts} into INR Paper Desk for automated risk monitoring.",
            invalidation_condition="Stop-loss -10% or Auto-Pilot trailing profit lock.",
            review_date=(datetime.date.today() + datetime.timedelta(days=30)).isoformat(),
            enforce_market_hours=False,
            queue_if_closed=False,
            enforce_journal_gate=False,
        )
        if ok_t:
            imported.append(yf_sym)
            existing_syms.add(yf_sym)
        else:
            skipped.append(f"{yf_sym} ({msg_t})")

    return {
        "ok": True,
        "imported": len(imported),
        "imported_symbols": imported,
        "skipped": skipped,
        "message": f"Synced {len(imported)} Kite holdings into Indian INR Paper Desk.",
    }
