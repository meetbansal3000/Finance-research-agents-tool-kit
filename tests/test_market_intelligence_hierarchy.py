"""
tests/test_market_intelligence_hierarchy.py - Deterministic test suite for the
23-agent Market Intelligence hierarchy (1 Chief -> 5 Leads -> 17 Specialists).

Zero live network calls: all external feeds are injected via `overrides` or run
with `offline=True`.
"""

from __future__ import annotations

import datetime
import importlib
import inspect
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

import agents.market_intelligence as mi
from agents.market_intelligence import (
    AGENT_REGISTRY,
    CHIEF_ID,
    ChiefMarketIntelligenceOfficer,
    DivisionDossier,
    IndependentResearchReviewLead,
    MarketIntelligenceSourceHub,
    SpecialistFinding,
    get_org_chart_tree,
    verify_disjoint_scopes,
)
from tools.ledger import ProvenanceLedger


# ---------------------------------------------------------------------------
# Deterministic synthetic fixtures (zero live network calls)
# ---------------------------------------------------------------------------

def _make_ohlcv_df(days: int = 260, start_price: float = 100.0, daily_drift: float = 0.0012, base_volume: float = 45_000_000.0) -> pd.DataFrame:
    dates = pd.date_range(end=datetime.date(2026, 12, 29), periods=days, freq="B")
    rows = []
    px = start_price
    for i in range(days):
        px = px * (1.0 + daily_drift + (0.003 if i % 5 == 0 else -0.001))
        vol = base_volume * (1.25 if i == days - 1 else (0.9 + (i % 7) * 0.03))
        rows.append(
            {
                "Open": round(px * 0.995, 2),
                "High": round(px * 1.012, 2),
                "Low": round(px * 0.988, 2),
                "Close": round(px, 2),
                "Volume": float(vol),
            }
        )
    return pd.DataFrame(rows, index=dates)


def _build_synthetic_overrides(ticker: str = "NVDA") -> Dict[str, Any]:
    nvda_1y = _make_ohlcv_df(days=260, start_price=100.0, daily_drift=0.0018, base_volume=45_000_000.0)
    nvda_3mo = nvda_1y.tail(65).copy()
    spy_1y = _make_ohlcv_df(days=260, start_price=500.0, daily_drift=0.0005, base_volume=70_000_000.0)

    future_earn = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=28)).isoformat()
    past_earn_1 = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=62)).isoformat()
    past_earn_2 = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=152)).isoformat()
    past_earn_3 = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=242)).isoformat()
    past_earn_4 = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=332)).isoformat()

    def _ohlcv_override(sym: str, period: str = "3mo", interval: str = "1d") -> Dict[str, Any]:
        s = sym.upper()
        if s == "SPY":
            bars = spy_1y if period == "1y" else spy_1y.tail(65)
        else:
            bars = nvda_1y if period == "1y" else nvda_3mo
        last_close = float(bars["Close"].iloc[-1])
        last_bar = bars.index[-1].isoformat()
        return {
            "status": "ok",
            "available": True,
            "ticker": s,
            "period": period,
            "interval": interval,
            "source": "synthetic.ohlcv",
            "bars": bars,
            "row_count": int(len(bars)),
            "last_close": last_close,
            "last_bar": last_bar,
        }

    def _quote_override(sym: str) -> Dict[str, Any]:
        s = sym.upper()
        px = float(spy_1y["Close"].iloc[-1]) if s == "SPY" else float(nvda_1y["Close"].iloc[-1])
        return {
            "status": "ok",
            "available": True,
            "ticker": s,
            "price": round(px, 2),
            "change_pct": 1.45 if s == ticker else 0.42,
            "source": "synthetic.quote",
        }

    def _quotes_batch_override(tickers: List[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        peer_map = {
            "SPY": {"price": 575.0, "change_pct": 0.42, "market_cap": None, "forward_pe": 21.5},
            "AMD": {"price": 162.5, "change_pct": 0.85, "market_cap": 265e9, "forward_pe": 31.0},
            "AVGO": {"price": 195.0, "change_pct": 1.10, "market_cap": 910e9, "forward_pe": 33.5},
            "TSM": {"price": 188.0, "change_pct": 0.95, "market_cap": 970e9, "forward_pe": 24.0},
            "INTC": {"price": 24.5, "change_pct": -0.35, "market_cap": 105e9, "forward_pe": 28.0},
            "QCOM": {"price": 170.0, "change_pct": 0.50, "market_cap": 190e9, "forward_pe": 17.5},
            "MU": {"price": 112.0, "change_pct": 0.70, "market_cap": 125e9, "forward_pe": 15.0},
        }
        for raw in tickers:
            s = raw.upper()
            base = peer_map.get(s, {"price": 150.0, "change_pct": 0.3, "market_cap": 200e9, "forward_pe": 25.0})
            out[s] = {"status": "ok", "available": True, "ticker": s, "source": "synthetic.batch", **base}
        return out

    def _macro_override(series_id: str) -> Dict[str, Any]:
        vals = {"DGS10": 4.28, "DGS2": 4.02}
        val = vals.get(series_id.upper(), 4.10)
        return {
            "status": "ok",
            "available": True,
            "series_id": series_id.upper(),
            "value": val,
            "date": "2026-12-28",
            "source": "synthetic.fred",
        }

    return {
        "get_sec_cik": "0001045810",
        "get_fundamental_snapshot": {
            "status": "ok",
            "available": True,
            "ticker": ticker,
            "company_name": "NVIDIA Corporation",
            "sector": "Technology",
            "industry": "Semiconductors",
            "current_price": round(float(nvda_1y["Close"].iloc[-1]), 2),
            "market_cap": 3.3e12,
            "market_cap_fmt": "$3.30T",
            "trailing_pe": 44.2,
            "forward_pe": 29.5,
            "ev_to_ebitda": 32.1,
            "price_to_sales": 21.4,
            "yoy_revenue_growth_pct": 58.4,
            "operating_margin_pct": 61.2,
            "fcf_margin_pct": 51.8,
            "roe_pct": 92.0,
            "debt_to_equity": 16.5,
            "return_1m_pct": 6.2,
            "return_3m_pct": 14.8,
            "return_1y_pct": 52.3,
        },
        "get_quote": _quote_override,
        "get_quotes_batch": _quotes_batch_override,
        "get_ohlcv_history": _ohlcv_override,
        "get_news_articles": {
            "status": "ok",
            "available": True,
            "ticker": ticker,
            "source": "synthetic.google_news",
            "news_count": 4,
            "news_sentiment": 0.42,
            "news_bias": "BULLISH_NEWS",
            "catalysts": ["EARNINGS", "AI_PRODUCT", "GUIDANCE"],
            "headlines": [
                "Reuters: NVIDIA raises data center guidance on strong AI accelerator demand",
                "Bloomberg: NVDA beats quarterly revenue and EPS expectations",
                "WSJ: Cloud providers expand next-gen GPU cluster orders with NVIDIA",
                "CNBC: Analysts raise price targets following NVIDIA product roadmap update",
            ],
            "sources": ["Reuters", "Bloomberg", "Wall Street Journal", "CNBC"],
            "articles": [
                {"title": "NVIDIA raises data center guidance on strong AI accelerator demand", "source": "Reuters", "published_at": "2026-12-27T10:00:00Z", "url": "https://example.com/1"},
                {"title": "NVDA beats quarterly revenue and EPS expectations", "source": "Bloomberg", "published_at": "2026-12-26T14:30:00Z", "url": "https://example.com/2"},
                {"title": "Cloud providers expand next-gen GPU cluster orders with NVIDIA", "source": "WSJ", "published_at": "2026-12-25T09:15:00Z", "url": "https://example.com/3"},
                {"title": "Analysts raise price targets following NVIDIA product roadmap update", "source": "CNBC", "published_at": "2026-12-24T18:00:00Z", "url": "https://example.com/4"},
            ],
        },
        "get_world_news": {
            "status": "ok",
            "available": True,
            "source": "synthetic.world_news",
            "article_count": 3,
            "articles": [
                {"title": "Semiconductor export control update narrows licensing scope", "source": "Reuters", "summary": "New export control rules reviewed by policymakers."},
                {"title": "Global cloud capex accelerates in Q4", "source": "Bloomberg", "summary": "Data center spending remains resilient."},
                {"title": "US Treasury auction draws steady institutional demand", "source": "WSJ", "summary": "Long-end yields ease slightly."},
            ],
        },
        "get_sentiment_bundle": {
            "status": "ok",
            "available": True,
            "ticker": ticker,
            "company_name": "NVIDIA Corporation",
            "fetched_at": "2026-12-29T00:00:00Z",
            "cache_hit": True,
            "current_price": round(float(nvda_1y["Close"].iloc[-1]), 2),
            "posts": [
                {"source": "google_news", "author": "Reuters", "handle_or_outlet": "Reuters", "text": "Strong earnings beat and upbeat guidance drive institutional demand", "is_specialist": True},
                {"source": "x_specialist", "author": "semi_analyst", "handle_or_outlet": "Bloomberg", "text": "Margins expanded nicely with accelerating AI revenue growth", "is_specialist": True},
                {"source": "reddit", "author": "trader_one", "handle_or_outlet": "r/investing", "text": "Solid long term fundamentals and strong cash generation", "is_specialist": False},
                {"source": "yfinance_news", "author": "Yahoo Finance", "handle_or_outlet": "Yahoo Finance", "text": "Analysts remain constructive on data center backlog", "is_specialist": True},
            ],
            "source_statuses": [{"source": "google_news", "ok": True}, {"source": "reddit", "ok": True}],
            "warnings": [],
        },
        "get_deep_research": {
            "status": "ok",
            "available": True,
            "ticker": ticker,
            "source": "synthetic.deep_research",
            "content": "NVIDIA maintains leading accelerator software moat and strong hyperscaler demand visibility heading into FY2027.",
        },
        "get_agent_reach_intel": {
            "status": "ok",
            "available": True,
            "ticker": ticker,
            "source": "synthetic.agent_reach",
            "reach_count": 3,
            "reach_sentiment": 0.35,
            "reach_catalysts": ["AI_PRODUCT"],
            "reach_titles": [
                "Hyperscaler conference highlights GPU demand resilience",
                "Developer ecosystem growth drives recurring software adoption",
                "Foundry capacity expansion supports next-quarter shipments",
            ],
            "reach_sources": ["youtube", "x"],
        },
        "get_ownership_and_short_data": {
            "status": "ok",
            "available": True,
            "source": "synthetic.ownership",
            "ticker": ticker,
            "cik": "0001045810",
            "insider_transactions": [
                {"Insider": "Director A", "Transaction": "Purchase", "Shares": 25000, "Value": 3250000},
                {"Insider": "VP B", "Transaction": "Purchase", "Shares": 15000, "Value": 1950000},
                {"Insider": "Officer C", "Transaction": "Sale", "Shares": 5000, "Value": 650000},
            ],
            "institutional_holders": [
                {"Holder": "Vanguard Group Inc", "pctHeld": 0.088, "Shares": 2150000000},
                {"Holder": "Blackrock Inc", "pctHeld": 0.076, "Shares": 1860000000},
                {"Holder": "State Street Corp", "pctHeld": 0.039, "Shares": 950000000},
            ],
            "mutualfund_holders": [
                {"Holder": "Vanguard Total Stock Market Index", "pctHeld": 0.031, "Shares": 760000000},
                {"Holder": "Vanguard 500 Index Fund", "pctHeld": 0.025, "Shares": 610000000},
            ],
            "major_holders": [
                {"Breakdown": "institutionsPercentHeld", "Value": 0.67},
                {"Breakdown": "institutionsFloatPercentHeld", "Value": 0.70},
                {"Breakdown": "institutionsCount", "Value": 4850},
            ],
            "earnings_dates": [
                {"Earnings Date": future_earn, "EPS Estimate": 0.92, "Reported EPS": None, "Surprise(%)": None},
                {"Earnings Date": past_earn_1, "EPS Estimate": 0.85, "Reported EPS": 0.91, "Surprise(%)": 7.06},
                {"Earnings Date": past_earn_2, "EPS Estimate": 0.78, "Reported EPS": 0.83, "Surprise(%)": 6.41},
                {"Earnings Date": past_earn_3, "EPS Estimate": 0.70, "Reported EPS": 0.76, "Surprise(%)": 8.57},
                {"Earnings Date": past_earn_4, "EPS Estimate": 0.64, "Reported EPS": 0.69, "Surprise(%)": 7.81},
            ],
            "short_interest": {
                "shares_short": 280000000,
                "shares_short_prior_month": 270000000,
                "short_percent_of_float": 0.012,
                "short_ratio": 1.4,
                "float_shares": 23500000000,
                "shares_outstanding": 24500000000,
            },
        },
        "get_macro_series": _macro_override,
    }


def _collect_tree_ids(node: Dict[str, Any]) -> List[str]:
    ids = [node["agent_id"]]
    for child in node.get("children") or []:
        ids.extend(_collect_tree_ids(child))
    return ids


# ---------------------------------------------------------------------------
# 1. Registry, Exports, Org Chart & Resource Link Integrity
# ---------------------------------------------------------------------------

def test_registry_counts_imports_and_org_chart():
    assert len(AGENT_REGISTRY) == 23
    tiers = {"chief": 0, "lead": 0, "specialist": 0}
    for spec in AGENT_REGISTRY:
        tiers[spec.tier] += 1
        module = importlib.import_module(spec.module_path)
        assert hasattr(module, spec.class_name), f"Missing {spec.module_path}.{spec.class_name}"
        assert hasattr(mi, spec.class_name), f"{spec.class_name} not exported from agents.market_intelligence"

        for reused in spec.reused_modules:
            resolved = False
            parts = reused.split(".")
            for i in range(len(parts), 0, -1):
                mod_name = ".".join(parts[:i])
                try:
                    obj = importlib.import_module(mod_name)
                    for attr in parts[i:]:
                        obj = getattr(obj, attr)
                    resolved = True
                    break
                except Exception:
                    continue
            assert resolved, f"Unresolved reused_modules entry '{reused}' on agent '{spec.agent_id}'"

    assert tiers == {"chief": 1, "lead": 5, "specialist": 17}

    tree = get_org_chart_tree()
    assert tree["agent_id"] == CHIEF_ID
    assert tree["tier"] == "chief"
    assert len(tree["children"]) == 5
    for lead in tree["children"]:
        assert lead["tier"] == "lead"
        for sp in lead["children"]:
            assert sp["tier"] == "specialist"
            assert not sp["children"]

    all_tree_ids = _collect_tree_ids(tree)
    assert len(all_tree_ids) == 23
    assert set(all_tree_ids) == {spec.agent_id for spec in AGENT_REGISTRY}


def test_original_14_agent_files_intact():
    agents_dir = Path(__file__).resolve().parent.parent / "agents"
    expected_original = {
        "analyst.py",
        "antigravity_agent.py",
        "conviction_pipeline.py",
        "cross_asset_risk_officer.py",
        "crypto_derivatives_agent.py",
        "fixed_income_macro_agent.py",
        "futures_commodity_agent.py",
        "meridian_orchestrator.py",
        "note_extractor.py",
        "nvidia_agent.py",
        "options_greek_agent.py",
        "skeptic.py",
        "verifier.py",
        "watchlist_screener.py",
    }
    present = {p.name for p in agents_dir.glob("*.py")}
    missing = expected_original - present
    assert not missing, f"Missing original agent files: {sorted(missing)}"


def test_sec_filing_links_helper_zero_network():
    ledger = ProvenanceLedger(run_id="test_sec_links")
    hub = MarketIntelligenceSourceHub(ledger=ledger, offline=True, overrides={"get_sec_cik": "1045810"})
    links = hub.get_sec_filing_links("NVDA")
    assert links["cik"] == "0001045810"
    assert "CIK0001045810.json" in links["companyfacts"]
    assert "CIK0001045810.json" in links["submissions"]
    assert "type=10-K" in links["edgar_browse_10k"]
    assert "type=10-Q" in links["edgar_browse_10q"]
    assert "type=4" in links["edgar_browse_form4"]
    assert "type=13F" in links["edgar_browse_13f"]
    assert hub.get_fetch_stats()["sec_cik::NVDA"] == 1

    # Unknown ticker with no CIK returns empty dict
    hub_empty = MarketIntelligenceSourceHub(ledger=ledger, offline=True, overrides={"get_sec_cik": None})
    assert hub_empty.get_sec_filing_links("ZZZZ") == {}


# ---------------------------------------------------------------------------
# 2. Zero Duplication & Fetch-Once Guarantee
# ---------------------------------------------------------------------------

def test_disjoint_scopes_and_fetch_once_guarantee():
    ok, errors = verify_disjoint_scopes()
    assert ok is True
    assert errors == []

    specialists = [s for s in AGENT_REGISTRY if s.tier == "specialist"]
    assert len(specialists) == 17
    owned_keys = [k for s in specialists for k in s.owned_inputs]
    assert len(owned_keys) == len(set(owned_keys))

    overrides = _build_synthetic_overrides("NVDA")
    chief = ChiefMarketIntelligenceOfficer(offline=True, overrides=overrides)
    report = chief.run_intelligence_brief("NVDA", context={"implied_volatility": 0.42})
    assert report.active_agent_count == 23

    stats = chief.get_fetch_stats()
    assert stats, "Expected non-empty fetch statistics"
    for cache_key, count in stats.items():
        assert count <= 1, f"Duplicate fetch detected for '{cache_key}': count={count}"


# ---------------------------------------------------------------------------
# 3. Hard Firewall on Division 5 (IndependentResearchReviewLead)
# ---------------------------------------------------------------------------

def test_review_division_hard_firewall():
    sig = inspect.signature(IndependentResearchReviewLead.__init__)
    assert "source_hub" not in sig.parameters

    overrides = _build_synthetic_overrides("NVDA")
    chief = ChiefMarketIntelligenceOfficer(offline=True, overrides=overrides)
    dossiers, _ = chief._run_divisions_parallel(
        "NVDA",
        ["market_news", "equity_research", "industry_geopolitics", "market_activity"],
        context={"implied_volatility": 0.42},
    )
    stats_before = chief.get_fetch_stats()
    verdict = chief.review_lead.run("NVDA", {k: v.model_copy(deep=True) for k, v in dossiers.items()})
    stats_after = chief.get_fetch_stats()

    assert stats_after == stats_before
    assert verdict.bull_probability_pct + verdict.bear_probability_pct == 100


# ---------------------------------------------------------------------------
# 4. Full 23-Agent End-to-End (Synthetic Overrides & Offline Mode)
# ---------------------------------------------------------------------------

def test_full_23_agent_end_to_end_with_synthetic_overrides():
    overrides = _build_synthetic_overrides("NVDA")
    chief = ChiefMarketIntelligenceOfficer(offline=True, overrides=overrides)
    report = chief.run_intelligence_brief("NVDA", context={"implied_volatility": 0.42})

    assert report.active_agent_count == 23
    assert report.total_registry_agents == 23
    assert set(report.divisions.keys()) == {
        "market_news",
        "equity_research",
        "industry_geopolitics",
        "market_activity",
    }
    assert report.validation_status == "PASSED"
    assert report.approved_for_decision is True
    assert report.ledger_integrity_verified is True
    assert report.review.bull_probability_pct + report.review.bear_probability_pct == 100

    # Verify official SEC filing URLs are present in all 5 filing-backed specialists
    by_id: Dict[str, SpecialistFinding] = {
        sf.agent_id: sf
        for dossier in report.divisions.values()
        for sf in dossier.specialist_findings
    }
    filing_checks = {
        "fundamental_research_analyst": "companyfacts/CIK0001045810.json",
        "financial_forensics_analyst": "type=10-K",
        "insider_activity_analyst": "type=4",
        "fund_holdings_research_analyst": "type=13F",
        "geopolitical_risk_analyst": "type=10-K",
    }
    for agent_id, expected_substr in filing_checks.items():
        finding = by_id[agent_id]
        assert any(expected_substr in src for src in finding.sources), (
            f"Expected SEC link containing '{expected_substr}' in {agent_id}.sources, got {finding.sources}"
        )

    md = chief.render_markdown(report)
    assert "Executive Verdict" in md
    assert "Market News Research Lead" in md
    assert "Equity Research Lead" in md
    assert "Head of Industry & Geopolitical Research" in md
    assert "Head of Market Activity & Ownership Research" in md
    assert "Independent Research Review" in md
    assert "Bull Case Analyst" in md
    assert "Bear Case Analyst" in md
    assert "Research Validation Analyst" in md


def test_offline_mode_no_fabrication_and_unapproved():
    chief = ChiefMarketIntelligenceOfficer(offline=True)
    report = chief.run_intelligence_brief("NVDA")

    assert report.active_agent_count == 23
    assert report.approved_for_decision is False
    assert report.validation_status == "UNVERIFIED"
    for dossier in report.divisions.values():
        assert dossier.status == "data_unavailable"
        assert dossier.signal == "unknown"


# ---------------------------------------------------------------------------
# 5. Runtime Verification Loop & Tamper Detection
# ---------------------------------------------------------------------------

def test_bounded_verification_loop_reruns_only_flagged_division():
    overrides = _build_synthetic_overrides("NVDA")
    chief = ChiefMarketIntelligenceOfficer(offline=True, overrides=overrides, max_verification_rounds=1)

    call_counts = {div_id: 0 for div_id in chief.division_leads}
    original_runs = {div_id: lead.run for div_id, lead in chief.division_leads.items()}

    def _make_wrapper(div_id: str):
        orig_fn = original_runs[div_id]

        def _wrapped(ticker: str, context=None) -> DivisionDossier:
            call_counts[div_id] += 1
            dossier = orig_fn(ticker, context=context)
            # On initial call for market_news only, drop ledger_ids from one 'ok' specialist
            # to trigger a recoverable UNVERIFIED finding.
            if div_id == "market_news" and call_counts[div_id] == 1:
                mutated = []
                for sf in dossier.specialist_findings:
                    if sf.agent_id == "stock_movement_analyst":
                        mutated.append(sf.model_copy(update={"status": "ok", "ledger_ids": []}))
                    else:
                        mutated.append(sf)
                return dossier.model_copy(update={"specialist_findings": mutated})
            return dossier

        return _wrapped

    for div_id, lead in chief.division_leads.items():
        lead.run = _make_wrapper(div_id)

    report = chief.run_intelligence_brief("NVDA", context={"implied_volatility": 0.42})

    assert call_counts["market_news"] == 2
    assert call_counts["equity_research"] == 1
    assert call_counts["industry_geopolitics"] == 1
    assert call_counts["market_activity"] == 1
    assert report.validation_status == "PASSED"
    assert report.approved_for_decision is True
    assert any("Verification round 1 triggered" in w for w in report.warnings)


def test_tampered_ledger_entry_blocks_approval():
    overrides = _build_synthetic_overrides("NVDA")
    ledger = ProvenanceLedger(run_id="test_tamper")
    chief = ChiefMarketIntelligenceOfficer(ledger=ledger, offline=True, overrides=overrides)

    # First execute divisions cleanly
    dossiers, _ = chief._run_divisions_parallel(
        "NVDA",
        ["market_news", "equity_research", "industry_geopolitics", "market_activity"],
        context={"implied_volatility": 0.42},
    )
    assert len(ledger.entries) > 0
    first_lid = next(iter(ledger.entries.keys()))
    # Tamper signed raw_value payload without updating HMAC integrity signature
    ledger.entries[first_lid]["raw_value"] = {"tampered_metric": 999999.0}

    verdict = chief.review_lead.run("NVDA", {k: v.model_copy(deep=True) for k, v in dossiers.items()})
    assert verdict.validation_status == "FACTUAL_ERROR"
    assert verdict.approved_for_decision is False
    assert first_lid in verdict.validation_finding.metrics["ledger_ids_invalid"]


# ---------------------------------------------------------------------------
# 6. CLI Integration (`run_research.py --mode intelligence --offline`)
# ---------------------------------------------------------------------------

def test_cli_intelligence_mode_offline(monkeypatch, capsys):
    import run_research

    repo_root = Path(__file__).resolve().parent.parent
    tmp_dir = tempfile.mkdtemp(prefix="mi_cli_test_", dir=str(repo_root))
    try:
        rel_out = os.path.relpath(tmp_dir, str(repo_root))
        monkeypatch.setattr(
            "sys.argv",
            ["run_research.py", "NVDA", "--mode", "intelligence", "--offline", "--output-dir", rel_out],
        )
        run_research.main()

        brief_path = Path(tmp_dir) / "market_intelligence_brief.md"
        sidecar_path = Path(tmp_dir) / "market_intelligence_brief.provenance.json"
        assert brief_path.exists()
        assert sidecar_path.exists()

        md_text = brief_path.read_text(encoding="utf-8")
        assert "Market Intelligence Dossier: NVDA" in md_text
        assert "Independent Research Review" in md_text

        sidecar_data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        assert "entries" in sidecar_data
        assert isinstance(sidecar_data["entries"], dict)

        captured = capsys.readouterr()
        assert "Saved Market Intelligence Brief" in captured.out
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 7. Interactive 3D AI Agent Bot Hierarchy
# ---------------------------------------------------------------------------

def test_interactive_3d_workflow_renders_all_23_ai_bots():
    from tools.interactive_workflow_3d import render_interactive_3d_workflow

    html = render_interactive_3d_workflow(height=700)
    assert isinstance(html, str)
    assert html.startswith("<!DOCTYPE html>")
    assert "700px" in html

    # All 23 agent IDs and names must be embedded in the generated HTML topology
    for spec in AGENT_REGISTRY:
        assert spec.agent_id in html, f"Missing agent_id '{spec.agent_id}' in 3D workflow HTML"
        assert spec.name in html, f"Missing agent name '{spec.name}' in 3D workflow HTML"

    # Bot eye and division shape geometry builders must be present
    assert "createBotEyes" in html
    for shape_name in ("octagon", "sphere", "cloud", "squircle", "triangle"):
        assert f'"{shape_name}"' in html

    # Verify balanced <script> tags (zero unescaped </script> injection/breakage)
    assert html.count("<script") == html.count("</script>")
    # Ensure HTML-safe JSON escaping and 4-phase controls exist
    assert "btnFrontView" in html
    assert "btnOrbitView" in html
    assert "btnSimulate" in html
    assert "HARD FIREWALL" in html


# ---------------------------------------------------------------------------
# 8. Adopted TradingAgents v1.0.4 Runtime Upgrades (5/5 Integrations)
# ---------------------------------------------------------------------------

def test_source_hub_turn_scope_semaphore_and_transient_eviction():
    import concurrent.futures
    import threading
    import time

    from tools.turn_scope import TurnScope

    active = 0
    max_active = 0
    lock = threading.Lock()
    attempts = 0

    def slow_quote(sym: str) -> Dict[str, Any]:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.04)
        with lock:
            active -= 1
        return {"status": "ok", "available": True, "ticker": sym, "price": 125.0}

    def flaky_news(sym: str) -> Dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"status": "data_unavailable", "available": False, "ticker": sym, "reason": "transient_503"}
        return {
            "status": "ok",
            "available": True,
            "ticker": sym,
            "news_count": 2,
            "headlines": ["Earnings beat", "Guidance raised"],
            "sources": ["Reuters"],
        }

    ledger = ProvenanceLedger(run_id="test_hub_turn_scope")
    hub = MarketIntelligenceSourceHub(
        ledger=ledger,
        offline=False,
        max_concurrent_data_calls=2,
        overrides={"get_quote": slow_quote, "get_news_articles": flaky_news},
    )

    with TurnScope(turn_id="mi_sem_evict", max_concurrent_data_calls=2) as scope:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            syms = ["AAPL", "MSFT", "NVDA", "META", "AMZN", "GOOGL"]
            out = list(pool.map(scope.bind(hub.get_quote), syms))
        assert len(out) == 6
        assert max_active <= 2

        # First call returns transient data_unavailable -> MUST NOT be stuck in cache
        r1 = hub.get_news_articles("NVDA")
        assert r1["status"] == "data_unavailable"
        # Retry succeeds and gets cached
        r2 = hub.get_news_articles("NVDA")
        assert r2["status"] == "ok"
        r3 = hub.get_news_articles("NVDA")
        assert r3["status"] == "ok"
        stats = scope.stats()

    assert attempts == 2
    assert stats["evicted_failures"] == 1
    assert hub.get_fetch_stats()["news_articles::NVDA"] == 2


def test_chief_division_timeout_graceful_degradation_and_events():
    import time

    from agents.runtime import AgentEvent

    overrides = _build_synthetic_overrides("NVDA")
    events: List[AgentEvent] = []
    chief = ChiefMarketIntelligenceOfficer(
        offline=True,
        overrides=overrides,
        division_timeout_s=0.15,
        wall_time_s=5.0,
        max_verification_rounds=0,
    )

    def _hung_division(ticker: str, context=None) -> DivisionDossier:
        time.sleep(1.5)
        raise AssertionError("Should have timed out before completing")

    chief.division_leads["industry_geopolitics"].run = _hung_division

    start = time.monotonic()
    report = chief.run_intelligence_brief(
        "NVDA",
        context={"implied_volatility": 0.42},
        event_callback=events.append,
    )
    elapsed = time.monotonic() - start

    assert elapsed < 1.2
    geo = report.divisions["industry_geopolitics"]
    assert geo.status in ("partial", "data_unavailable")
    assert any("division_timeout:" in w for w in geo.warnings)
    assert any("division_timeout:" in w for w in report.warnings)
    assert report.divisions["equity_research"].status != "data_unavailable"

    event_types = [e.event_type for e in events]
    assert "agent.started" in event_types
    assert "cap.reached" in event_types
    assert "division.completed" in event_types
    assert "agent.completed" in event_types


def test_zero_copy_ledger_payload_and_input_refs_lineage():
    from tools.ledger import resolve_ledger_refs

    overrides = _build_synthetic_overrides("NVDA")
    ledger = ProvenanceLedger(run_id="test_zero_copy")
    chief = ChiefMarketIntelligenceOfficer(ledger=ledger, offline=True, overrides=overrides)
    report = chief.run_intelligence_brief("NVDA", context={"implied_volatility": 0.42})

    # Verify chief verification_loop entry carries payload + input_refs pointing to division ledger IDs
    chief_entries = [
        (lid, entry)
        for lid, entry in ledger.entries.items()
        if entry.get("tool") == "market_intelligence.chief.verification_loop"
    ]
    assert len(chief_entries) == 1
    chief_lid, chief_entry = chief_entries[0]
    assert chief_entry.get("input_refs")
    assert len(chief_entry["input_refs"]) > 0

    resolved, refs, errs = resolve_ledger_refs(
        {
            "ticker": {"ref": chief_lid, "path": "ticker"},
            "eq_score": {"ref": chief_lid, "path": "division_scores.equity_research.score"},
            "val_status": {"ref": chief_lid, "path": "final_validation_status"},
        },
        ledger,
    )
    assert errs == []
    assert refs == [chief_lid]
    assert resolved["ticker"] == "NVDA"
    assert resolved["eq_score"] == report.divisions["equity_research"].score
    assert resolved["val_status"] == report.validation_status

    # Verify all 4 division synthesis entries have structured payload & input_refs
    div_tools = {
        "market_intelligence.market_news_research_lead",
        "market_intelligence.equity_research_lead",
        "market_intelligence.industry_geopolitical_lead",
        "market_intelligence.market_activity_ownership_lead",
    }
    found_tools = set()
    for lid, entry in ledger.entries.items():
        if entry.get("tool") in div_tools:
            found_tools.add(entry["tool"])
            assert entry.get("input_refs"), f"Missing input_refs on {entry['tool']}"
            res_div, _refs, div_errs = resolve_ledger_refs(
                {"div_signal": {"ref": lid, "path": "signal"}},
                ledger,
            )
            assert div_errs == []
            assert res_div["div_signal"] in ("bullish", "bearish", "neutral", "caution", "unknown")
    assert found_tools == div_tools


def test_pit_safe_lessons_injection_excludes_future_lessons(tmp_path: Path):
    lessons_file = tmp_path / "lessons.jsonl"
    past_lesson = {
        "decision_id": "DEC_PAST",
        "ticker": "NVDA",
        "horizon_sessions": 5,
        "decided_at": "2026-01-02",
        "resolved_date": "2026-01-10",
        "direction": "LONG",
        "benchmark": "SPY",
        "raw_return": 0.06,
        "benchmark_return": 0.01,
        "alpha": 0.05,
        "lesson_text": "PAST_LESSON_VISIBLE: Avoid chasing extended earnings gaps.",
        "provider": "yfinance",
        "created_at_utc": "2026-01-10T22:00:00Z",
    }
    future_lesson = {
        "decision_id": "DEC_FUTURE",
        "ticker": "NVDA",
        "horizon_sessions": 20,
        "decided_at": "2026-02-01",
        "resolved_date": "2026-03-05",
        "direction": "LONG",
        "benchmark": "SPY",
        "raw_return": -0.10,
        "benchmark_return": 0.01,
        "alpha": -0.11,
        "lesson_text": "FUTURE_LESSON_LEAK: Must never appear before 2026-03-05.",
        "provider": "yfinance",
        "created_at_utc": "2026-03-05T22:00:00Z",
    }
    lessons_file.write_text(
        json.dumps(past_lesson) + "\n" + json.dumps(future_lesson) + "\n",
        encoding="utf-8",
    )

    overrides = _build_synthetic_overrides("NVDA")
    chief = ChiefMarketIntelligenceOfficer(offline=True, overrides=overrides)
    report = chief.run_intelligence_brief(
        "NVDA",
        context={"implied_volatility": 0.42},
        as_of_date="2026-01-15",
        lessons_path=str(lessons_file),
    )

    assert len(report.pit_lessons_applied) == 1
    assert "PAST_LESSON_VISIBLE" in report.pit_lessons_applied[0]
    assert all("FUTURE_LESSON_LEAK" not in item for item in report.pit_lessons_applied)

    md = chief.render_markdown(report)
    assert "PIT-Safe Lessons Applied" in md
    assert "PAST_LESSON_VISIBLE" in md
    assert "FUTURE_LESSON_LEAK" not in md


def test_geopolitical_analyst_advisory_polymarket_odds():
    from agents.market_intelligence.industry_geopolitics_division import GeopoliticalRiskAnalyst

    overrides = _build_synthetic_overrides("NVDA")
    overrides["get_polymarket_odds"] = {
        "status": "ok",
        "source_tag": "POLYMARKET_PUBLIC",
        "advisory_only": True,
        "markets": [
            {
                "question": "Will US impose new semiconductor tariffs in 2027?",
                "implied_probability": 0.44,
                "liquidity_usd": 45000.0,
                "volume_usd": 120000.0,
            }
        ],
    }

    ledger = ProvenanceLedger(run_id="test_pm_geo")
    hub = MarketIntelligenceSourceHub(ledger=ledger, offline=True, overrides=overrides)
    analyst = GeopoliticalRiskAnalyst(source_hub=hub, ledger=ledger)
    finding = analyst.analyze("NVDA", context={"polymarket_query": "semiconductor tariffs"})

    pm_meta = finding.metrics["polymarket_odds"]
    assert pm_meta["source_tag"] == "POLYMARKET_PUBLIC"
    assert pm_meta["advisory_only"] is True
    assert pm_meta["overrides_risk_gates"] is False
    assert pm_meta["market_count"] == 1
    assert any("Advisory Polymarket odds" in kp for kp in finding.key_points)
    assert any(
        entry.get("source_tag") == "POLYMARKET_PUBLIC"
        for entry in ledger.entries.values()
    )

    # Confirm strictly advisory: does NOT flip data_unavailable when no news/macro data exist
    hub_only_pm = MarketIntelligenceSourceHub(
        ledger=ProvenanceLedger(run_id="test_pm_only"),
        offline=True,
        overrides={"get_polymarket_odds": overrides["get_polymarket_odds"]},
    )
    f_only = GeopoliticalRiskAnalyst(source_hub=hub_only_pm, ledger=hub_only_pm.ledger).analyze("NVDA")
    assert f_only.status == "data_unavailable"
    assert f_only.metrics["polymarket_odds"]["market_count"] == 1


def test_cli_intelligence_plan_and_json_ndjson():
    import subprocess
    import sys

    from agents.runtime import AgentEvent

    # --mode intelligence --plan --json
    plan_proc = subprocess.run(
        [sys.executable, "run_research.py", "NVDA", "--mode", "intelligence", "--plan", "--json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    plan_lines = [ln for ln in plan_proc.stdout.splitlines() if ln.strip()]
    assert len(plan_lines) == 1
    plan_ev = AgentEvent.model_validate_json(plan_lines[0])
    assert plan_ev.event_type == "plan.updated"
    assert plan_ev.payload["pipeline_mode"] == "intelligence"
    assert plan_ev.payload["total_agents"] == 23
    assert plan_ev.payload["tier_counts"] == {"chief": 1, "lead": 5, "specialist": 17}
    assert plan_ev.payload["disjoint_scopes_verified"] is True
    assert plan_ev.payload["network_calls_made"] == 0
    assert plan_ev.payload["llm_calls_made"] == 0

    # --mode intelligence --offline --json
    repo_root = Path(__file__).resolve().parent.parent
    tmp_dir = tempfile.mkdtemp(prefix="mi_ndjson_test_", dir=str(repo_root))
    try:
        rel_out = os.path.relpath(tmp_dir, str(repo_root))
        run_proc = subprocess.run(
            [
                sys.executable,
                "run_research.py",
                "NVDA",
                "--mode",
                "intelligence",
                "--offline",
                "--json",
                "--output-dir",
                rel_out,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        run_lines = [ln for ln in run_proc.stdout.splitlines() if ln.strip()]
        assert len(run_lines) >= 2
        parsed_events = [AgentEvent.model_validate_json(ln) for ln in run_lines]
        types = [ev.event_type for ev in parsed_events]
        assert types[0] == "agent.started"
        assert "division.completed" in types
        assert types[-1] == "agent.completed"
        assert (Path(tmp_dir) / "market_intelligence_brief.md").exists()
        assert (Path(tmp_dir) / "market_intelligence_brief.provenance.json").exists()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
