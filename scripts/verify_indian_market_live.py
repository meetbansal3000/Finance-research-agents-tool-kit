"""
scripts/verify_indian_market_live.py
Hands-on live Indian Market, Kite CLI, Indian News Scraper & INR Paper Trading verification loop.

Runs against live NSE/BSE feeds (without polluting journal/paper_portfolio_in.json unless --live-journal is passed):
1. Kite CLI `doctor` check + dry-run order preview (`kite orders place --dry-run`)
2. Live India Macro & VIX Regime Pulse (`^NSEI`, `^NSEBANK`, `^INDIAVIX`, `GOLDBEES.NS`)
3. Live Indian Financial News Channels scrape (ET, Moneycontrol, LiveMint, Business Standard, Google News IN)
4. Live NSE AutoPortfolioManager scan + INR paper execution + MTM + Fast Tick stop/trail check
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.fill_model import RealisticFillModel
from tools.google_news_scraper import get_cached_market_news_intel
from tools.indian_market_intel import get_india_macro_pulse
from tools.kite_client import KiteClient
from tools.paper_trading import PaperTradingEngine

IST_TZ = ZoneInfo("Asia/Kolkata")


def run_live_indian_verification() -> dict:
    report: dict = {"ok": True, "checks": {}}

    # 1. Kite CLI Check
    kc = KiteClient()
    doc = kc.get_doctor(force_refresh=True)
    dry_run = kc.preview_order(symbol="RELIANCE.NS", side="BUY", quantity=2, order_type="MARKET", product="CNC")
    report["checks"]["kite_cli"] = {
        "installed": doc.get("installed"),
        "version": doc.get("version"),
        "authenticated": doc.get("authenticated"),
        "needs_login": doc.get("needs_login"),
        "dry_run_ok": dry_run.get("cli_ok"),
        "dry_run_exchange": dry_run.get("exchange"),
        "dry_run_symbol": dry_run.get("tradingsymbol"),
    }

    # 2. NSE Market Session & Live India Macro Pulse
    sess = RealisticFillModel.compute_indian_market_session_info()
    pulse = get_india_macro_pulse(kite_client=kc)
    report["checks"]["india_macro"] = {
        "session": sess,
        "regime": pulse.get("regime"),
        "metrics": pulse.get("metrics"),
    }

    # 3. Live Indian Financial News Channels & Scrapers
    with tempfile.TemporaryDirectory() as tmpdir:
        news_cache = os.path.join(tmpdir, "news_in.json")
        intel = get_cached_market_news_intel(
            topics=("BUSINESS",),
            known_universe={"RELIANCE.NS", "TCS.NS", "INFY.NS", "HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "LT.NS", "HAL.NS", "BEL.NS"},
            cache_path=news_cache,
            force_refresh=True,
            region="IN",
        )
        report["checks"]["indian_news"] = {
            "article_count": intel.get("article_count", 0),
            "discovered_tickers": intel.get("discovered_tickers", [])[:15],
            "sample_headlines": [
                {
                    "title": a.get("title"),
                    "source": a.get("source"),
                    "sentiment": a.get("sentiment_score"),
                    "tickers": a.get("tickers"),
                    "catalysts": a.get("catalysts"),
                }
                for a in (intel.get("articles") or [])[:5]
            ],
        }

        # 4. Live NSE AutoPortfolioManager + INR Paper Trading Cycle
        pf_path = os.path.join(tmpdir, "paper_portfolio_in.json")
        cfg_path = os.path.join(tmpdir, "auto_pilot_config_in.json")
        st_path = os.path.join(tmpdir, "auto_pilot_state_in.json")
        log_path = os.path.join(tmpdir, "auto_pilot_log_in.jsonl")

        pe = PaperTradingEngine(portfolio_file=pf_path, market_region="IN", real_brokerage_mode=True)
        mgr = AutoPortfolioManager(
            engine=pe,
            config_path=cfg_path,
            state_path=st_path,
            log_path=log_path,
            market_region="IN",
        )
        cfg = AutoPilotConfig.default_for_region("IN")
        cfg.enabled = True
        cfg.allow_after_hours_paper = True
        cfg.enable_ai_committee_gate = False
        cfg.mc_min_win_prob_pct = 45.0
        mgr.update_config(cfg)

        live_cands = [
            "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
            "SBIN.NS", "LT.NS", "HAL.NS", "BEL.NS", "NIFTYBEES.NS", "GOLDBEES.NS",
        ]
        res = mgr.run_cycle(
            execute_trades=True,
            force_after_hours=True,
            long_candidates=live_cands,
            short_candidates=[],
        )
        pf_after = pe.load_portfolio()
        fast_res = mgr.run_fast_tick(execute_trades=True, force_after_hours=True)

        report["checks"]["indian_autopilot_live"] = {
            "market_region": res.get("market_region"),
            "currency": res.get("currency"),
            "currency_symbol": res.get("currency_symbol"),
            "latency_ms": res.get("latency_ms"),
            "opportunities_scanned": len(res.get("opportunities") or []),
            "top_opportunities": [
                {
                    "ticker": o.get("ticker"),
                    "spot_price": o.get("spot_price"),
                    "trend": o.get("trend"),
                    "mc_verdict": o.get("mc_verdict"),
                    "mc_win_pct": o.get("mc_prob_profit_pct"),
                }
                for o in (res.get("top_opportunities") or [])[:5]
            ],
            "actions_taken": res.get("actions_taken", []),
            "open_positions_count": len(pf_after.get("positions", [])),
            "open_positions": [
                {
                    "symbol": p.get("symbol"),
                    "qty": p.get("quantity"),
                    "entry_price": p.get("entry_price"),
                    "current_price": p.get("current_price"),
                    "tca_friction_inr": (p.get("tca") or {}).get("total_friction_usd"),
                }
                for p in pf_after.get("positions", [])
            ],
            "total_equity_inr": pf_after.get("total_equity"),
            "cash_balance_inr": pf_after.get("cash_balance"),
            "fast_tick_latency_ms": fast_res.get("latency_ms"),
        }

        if not (res.get("opportunities") and len(res["opportunities"]) >= 5):
            report["ok"] = False
        if intel.get("article_count", 0) <= 0:
            report["ok"] = False

    return report


if __name__ == "__main__":
    out = run_live_indian_verification()
    print(json.dumps(out, indent=2, default=str))
    sys.exit(0 if out.get("ok") else 1)
