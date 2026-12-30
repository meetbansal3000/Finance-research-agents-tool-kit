"""
agents/market_intelligence/industry_geopolitics_division.py - Division 3:
Industry & Geopolitical Research (1 Lead + 2 Disjoint Specialists).

Specialists:
- IndustryResearchAnalyst (`peer_multiples_supply_chain`):
  Peer relative valuation, sector competitive positioning, and optional CVRP
  supply-chain cost/fuel-shock elasticity via `SupplyChainLogisticsOptimizer`.
- GeopoliticalRiskAnalyst (`macro_tariffs_geopolitics`):
  Global tariff/sanction/export-control headline screening, sovereign yield-curve
  2Y-10Y macro slope via FRED / `DataLayer`, and optional fixed-income/commodity
  desk risk assessments.

Lead:
- HeadOfIndustryGeopoliticalResearch (`industry_geopolitical_lead`,
  `division_id="industry_geopolitics"`): Synthesizes both specialists into a
  typed `DivisionDossier`.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from agents.market_intelligence.schemas import (
    DivisionDossier,
    FindingStatus,
    SignalDirection,
    SpecialistFinding,
    signal_to_score,
)
from agents.market_intelligence.sources import MarketIntelligenceSourceHub
from tools.ledger import ProvenanceLedger


_SECTOR_PEERS: Dict[str, List[str]] = {
    "technology": ["AAPL", "MSFT", "NVDA", "AVGO", "ORCL", "CRM"],
    "semiconductors": ["NVDA", "AMD", "AVGO", "TSM", "INTC", "QCOM", "MU"],
    "communication services": ["GOOGL", "META", "NFLX", "DIS", "TMUS"],
    "consumer cyclical": ["AMZN", "TSLA", "HD", "MCD", "NKE", "BKNG"],
    "consumer defensive": ["PG", "KO", "PEP", "WMT", "COST"],
    "financial services": ["JPM", "BAC", "GS", "MS", "BRK-B", "BLK"],
    "healthcare": ["LLY", "UNH", "JNJ", "ABBV", "MRK", "TMO"],
    "industrials": ["CAT", "GE", "HON", "UNP", "RTX", "DE"],
    "energy": ["XOM", "CVX", "COP", "SLB", "EOG"],
    "basic materials": ["LIN", "APD", "SHW", "FCX", "NEM"],
    "utilities": ["NEE", "DUK", "SO", "AEP", "EXC"],
    "real estate": ["PLD", "AMT", "EQIX", "SPG", "O"],
}

_GEOPOLITICAL_KEYWORDS: Tuple[str, ...] = (
    "tariff",
    "tariffs",
    "sanction",
    "sanctions",
    "export control",
    "export-control",
    "export ban",
    "trade war",
    "trade restriction",
    "embargo",
    "geopolitical",
    "geopolitics",
    "sovereign",
    "chip ban",
    "entity list",
    "retaliatory",
    "customs duty",
    "supply disruption",
    "strait",
    "blockade",
    "conflict",
    "war",
    "ceasefire",
    "nato",
    "opec",
)

_HIGH_SEVERITY_GEO_KEYWORDS: Tuple[str, ...] = (
    "sanction",
    "sanctions",
    "embargo",
    "export ban",
    "chip ban",
    "entity list",
    "trade war",
    "blockade",
)


def _clean_ticker(ticker: str) -> str:
    return str(ticker or "").strip().upper()


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _record_derived(
    ledger: Optional[ProvenanceLedger],
    *,
    tool: str,
    inputs: Dict[str, Any],
    output: Any,
    source: str,
    ticker: str,
    source_tag: str,
    notes: str,
    payload: Optional[Any] = None,
    input_refs: Optional[List[str]] = None,
) -> Optional[str]:
    if ledger is None:
        return None
    try:
        return ledger.record(
            tool=tool,
            inputs=inputs,
            output=output,
            raw_value=output,
            source=source,
            ticker=ticker,
            source_tag=source_tag,
            notes=notes,
            payload=payload if payload is not None else output,
            input_refs=input_refs,
        )
    except Exception:
        return None


def _dedupe_strings(items: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _resolve_peers(
    ticker: str,
    sector: Optional[str],
    industry: Optional[str],
    context: Dict[str, Any],
) -> List[str]:
    explicit = context.get("peers")
    if isinstance(explicit, (list, tuple, set)):
        peers = [_clean_ticker(p) for p in explicit if _clean_ticker(p) and _clean_ticker(p) != ticker]
        if peers:
            return list(dict.fromkeys(peers))[:8]

    ind_key = str(industry or "").strip().lower()
    sec_key = str(sector or "").strip().lower()
    for key in (ind_key, sec_key):
        if key:
            for map_key, candidates in _SECTOR_PEERS.items():
                if map_key in key or key in map_key:
                    return [p for p in candidates if p != ticker][:6]
    return []


def _aggregate_signal(score: float, all_unavailable: bool, has_red_flags: bool) -> SignalDirection:
    if all_unavailable:
        return "unknown"
    if score >= 60.0:
        return "bullish"
    if score <= 35.0:
        return "bearish"
    if score < 48.0 or (has_red_flags and score < 55.0):
        return "caution"
    return "neutral"


class IndustryResearchAnalyst:
    """
    Specialist 3A: Owns `peer_multiples_supply_chain`.
    Compares peer quotes/multiples and evaluates optional supply-chain logistics
    fuel-shock sensitivity using `SupplyChainLogisticsOptimizer`.
    """

    agent_id = "industry_research_analyst"
    agent_name = "Industry Research Analyst"
    division = "industry_geopolitics"
    reused_modules = [
        "tools.data_layer.DataLayer.get_quotes_batch",
        "tools.calc.supply_chain_opt.SupplyChainLogisticsOptimizer",
        "tools.deep_researcher_client.DeepResearcherClient",
    ]
    owned_inputs = ["peer_multiples_supply_chain"]
    excluded_scope = [
        "macro_tariffs_geopolitics",
        "company_financial_statements_valuation",
        "volume_liquidity_flow",
    ]

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger

    def analyze(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        ctx = dict(context or {})
        warnings: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        # 1. Read ONLY peer-comparison metadata & multiples slice from fundamental snapshot
        snap = self.source_hub.get_fundamental_snapshot(sym) or {}
        snap_available = bool(snap.get("available"))
        sector = snap.get("sector") or ctx.get("sector")
        industry = snap.get("industry") or ctx.get("industry")
        target_market_cap = _safe_float(snap.get("market_cap"))
        target_trailing_pe = _safe_float(snap.get("trailing_pe"))
        target_forward_pe = _safe_float(snap.get("forward_pe"))
        target_ev_ebitda = _safe_float(snap.get("ev_to_ebitda"))
        target_price_to_sales = _safe_float(snap.get("price_to_sales"))
        if snap.get("ledger_id"):
            ledger_ids.append(str(snap["ledger_id"]))
        if snap_available:
            sources.append("data.quant_compute.compute_fundamental_snapshot(peer_slice)")
        else:
            warnings.append(
                f"Fundamental peer-context snapshot unavailable for {sym} ({snap.get('reason') or 'missing'})."
            )

        # 2. Fetch peer quotes batch
        peers = _resolve_peers(sym, sector, industry, ctx)
        peer_quotes: Dict[str, Dict[str, Any]] = {}
        valid_peers: List[Dict[str, Any]] = []
        peer_mcaps: List[float] = []
        peer_pes: List[float] = []
        peer_changes: List[float] = []

        if peers:
            raw_quotes = self.source_hub.get_quotes_batch(peers) or {}
            peer_quotes = raw_quotes if isinstance(raw_quotes, dict) else {}
            for p_sym in peers:
                q = peer_quotes.get(p_sym) or {}
                if not isinstance(q, dict):
                    continue
                px = _safe_float(q.get("price"))
                if px is None:
                    continue
                mcap = _safe_float(q.get("market_cap"))
                chg = _safe_float(q.get("change_pct") if q.get("change_pct") is not None else q.get("percent_change"))
                pe = _safe_float(q.get("forward_pe") if q.get("forward_pe") is not None else q.get("trailing_pe") or q.get("pe"))
                if q.get("ledger_id"):
                    ledger_ids.append(str(q["ledger_id"]))
                if mcap is not None and mcap > 0:
                    peer_mcaps.append(mcap)
                if pe is not None and pe > 0:
                    peer_pes.append(pe)
                if chg is not None:
                    peer_changes.append(chg)
                valid_peers.append(
                    {
                        "ticker": p_sym,
                        "price": round(px, 4),
                        "market_cap": mcap,
                        "change_pct": round(chg, 2) if chg is not None else None,
                        "pe": round(pe, 2) if pe is not None else None,
                    }
                )
            if valid_peers:
                sources.append("tools.data_layer.DataLayer.get_quotes_batch")
            else:
                warnings.append(f"Peer quotes unavailable for {sym} peers: {', '.join(peers)}.")
        else:
            warnings.append(f"No peer universe resolved for {sym}; supply context['peers'] or sector metadata.")

        # 3. Optional supply-chain routing cost & fuel-shock elasticity
        supply_chain_metrics: Optional[Dict[str, Any]] = None
        sc_spec = ctx.get("supply_chain_spec")
        if isinstance(sc_spec, dict):
            try:
                from tools.calc.supply_chain_opt import SupplyChainLogisticsOptimizer

                optimizer = SupplyChainLogisticsOptimizer(
                    cost_per_distance_unit=float(sc_spec.get("cost_per_distance_unit", 2.5)),
                    fuel_cost_share=float(sc_spec.get("fuel_cost_share", 0.35)),
                )
                if sc_spec.get("cost_matrix") is not None:
                    cost_matrix = np.asarray(sc_spec["cost_matrix"], dtype=float)
                elif sc_spec.get("coordinates"):
                    cost_matrix = optimizer.build_euclidean_cost_matrix(sc_spec["coordinates"])
                else:
                    cost_matrix = None

                demands = sc_spec.get("demands")
                vehicle_capacity = _safe_float(sc_spec.get("vehicle_capacity"))
                num_vehicles = sc_spec.get("num_vehicles")
                if (
                    cost_matrix is not None
                    and isinstance(demands, (list, tuple))
                    and vehicle_capacity is not None
                    and isinstance(num_vehicles, int)
                ):
                    sc_res = optimizer.solve_capacitated_vrp(
                        cost_matrix=cost_matrix,
                        demands=[float(d) for d in demands],
                        vehicle_capacity=vehicle_capacity,
                        num_vehicles=num_vehicles,
                        depot_index=int(sc_spec.get("depot_index", 0)),
                        ledger=self.ledger,
                    )
                    supply_chain_metrics = {
                        "vehicles_utilized": sc_res.get("vehicles_utilized"),
                        "total_network_distance": sc_res.get("total_network_distance"),
                        "total_transport_cost": sc_res.get("total_transport_cost"),
                        "cost_per_unit_delivered": sc_res.get("cost_per_unit_delivered"),
                        "fleet_capacity_utilization_pct": sc_res.get("fleet_capacity_utilization_pct"),
                        "fuel_plus_10pct_cost": (sc_res.get("sensitivity") or {}).get("fuel_plus_10pct_cost"),
                        "fuel_plus_20pct_cost": (sc_res.get("sensitivity") or {}).get("fuel_plus_20pct_cost"),
                    }
                    if sc_res.get("ledger_id"):
                        ledger_ids.append(str(sc_res["ledger_id"]))
                    sources.append("tools.calc.supply_chain_opt.SupplyChainLogisticsOptimizer")
                else:
                    warnings.append("supply_chain_spec missing required fields (cost_matrix/coordinates, demands, vehicle_capacity, num_vehicles).")
            except Exception as exc:
                warnings.append(f"Supply-chain optimization failed: {str(exc)[:160]}")

        # 4. Optional Deep Research briefing (run when explicitly requested or overridden)
        deep_research_excerpt: Optional[str] = None
        should_run_deep = bool(
            ctx.get("include_deep_research")
            or ctx.get("deep_research_query")
            or "get_deep_research" in getattr(self.source_hub, "overrides", {})
        )
        if should_run_deep:
            query = str(
                ctx.get("deep_research_query")
                or f"{sym} industry competitive positioning peer valuation and supply chain risks"
            )
            dr = self.source_hub.get_deep_research(query, sym) or {}
            if dr.get("available") and dr.get("content"):
                deep_research_excerpt = str(dr["content"])[:500]
                sources.append("tools.deep_researcher_client.DeepResearcherClient")
                if dr.get("ledger_id"):
                    ledger_ids.append(str(dr["ledger_id"]))
            elif dr.get("reason"):
                warnings.append(f"Deep research unavailable ({dr.get('reason')}).")

        # 5. Compute peer relative valuation metrics (no fabrication)
        peer_median_mcap = round(statistics.median(peer_mcaps), 2) if peer_mcaps else None
        peer_median_pe = round(statistics.median(peer_pes), 2) if peer_pes else None
        peer_avg_change_pct = round(sum(peer_changes) / len(peer_changes), 2) if peer_changes else None

        relative_mcap_ratio: Optional[float] = None
        if target_market_cap is not None and peer_median_mcap and peer_median_mcap > 0:
            relative_mcap_ratio = round(target_market_cap / peer_median_mcap, 3)

        target_compare_pe = target_forward_pe if target_forward_pe is not None else target_trailing_pe
        pe_premium_vs_peers_pct: Optional[float] = None
        if target_compare_pe is not None and peer_median_pe and peer_median_pe > 0:
            pe_premium_vs_peers_pct = round(((target_compare_pe - peer_median_pe) / peer_median_pe) * 100.0, 2)

        has_any_data = bool(valid_peers or supply_chain_metrics or deep_research_excerpt or snap_available)
        if not has_any_data:
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No peer quote, sector context, supply-chain spec, or deep-research data available for {sym}.",
                metrics={
                    "sector": sector,
                    "industry": industry,
                    "peer_tickers_requested": peers,
                    "peer_count_valid": 0,
                },
                sources=_dedupe_strings(sources),
                ledger_ids=_dedupe_strings(ledger_ids),
                reused_modules=list(self.reused_modules),
                warnings=_dedupe_strings(warnings),
            )

        # Build qualitative signal & key points strictly from real observations
        signal: SignalDirection = "neutral"
        confidence = 0.25
        if valid_peers:
            confidence += 0.25
            key_points.append(
                f"Benchmarked {sym} against {len(valid_peers)} peer quote(s): {', '.join(p['ticker'] for p in valid_peers)}."
            )
        if sector or industry:
            key_points.append(f"Classification: sector={sector or 'unknown'}, industry={industry or 'unknown'}.")
        if pe_premium_vs_peers_pct is not None:
            confidence += 0.2
            key_points.append(
                f"Forward/trailing P/E ({target_compare_pe:.2f}x) vs. peer median ({peer_median_pe:.2f}x): "
                f"{pe_premium_vs_peers_pct:+.1f}%."
            )
            if pe_premium_vs_peers_pct >= 35.0:
                red_flags.append(
                    f"Peer valuation premium: {sym} trades {pe_premium_vs_peers_pct:.1f}% above peer median P/E."
                )
                signal = "caution"
            elif pe_premium_vs_peers_pct <= -15.0:
                signal = "bullish"
        if relative_mcap_ratio is not None:
            key_points.append(f"Market-cap scale vs. peer median: {relative_mcap_ratio:.2f}x.")
        if peer_avg_change_pct is not None:
            key_points.append(f"Average peer session move: {peer_avg_change_pct:+.2f}%.")
        if supply_chain_metrics is not None:
            confidence += 0.2
            base_cost = _safe_float(supply_chain_metrics.get("total_transport_cost"))
            shock_20 = _safe_float(supply_chain_metrics.get("fuel_plus_20pct_cost"))
            util = _safe_float(supply_chain_metrics.get("fleet_capacity_utilization_pct"))
            key_points.append(
                f"Supply-chain routing: cost/unit=${supply_chain_metrics.get('cost_per_unit_delivered')}, "
                f"fleet utilization={util}%."
            )
            if base_cost and base_cost > 0 and shock_20 is not None:
                delta_pct = round(((shock_20 - base_cost) / base_cost) * 100.0, 2)
                key_points.append(f"Fuel +20% scenario lifts logistics cost by {delta_pct:+.2f}%.")
                if delta_pct >= 10.0:
                    red_flags.append(
                        f"Elevated fuel sensitivity: +20% fuel shock raises modeled transport cost by {delta_pct:.2f}%."
                    )
                    if signal == "neutral":
                        signal = "caution"
        if deep_research_excerpt:
            confidence += 0.1
            key_points.append("Incorporated deep-research competitive positioning notes.")

        confidence = round(min(0.95, confidence), 2)
        status: FindingStatus = "ok" if (snap_available and valid_peers) else "partial"

        metrics: Dict[str, Any] = {
            "sector": sector,
            "industry": industry,
            "peer_tickers_requested": peers,
            "peer_count_valid": len(valid_peers),
            "peers": valid_peers,
            "target_multiples": {
                "trailing_pe": target_trailing_pe,
                "forward_pe": target_forward_pe,
                "ev_to_ebitda": target_ev_ebitda,
                "price_to_sales": target_price_to_sales,
            },
            "peer_median_market_cap": peer_median_mcap,
            "relative_market_cap_vs_peer_median": relative_mcap_ratio,
            "peer_median_pe": peer_median_pe,
            "pe_premium_vs_peer_median_pct": pe_premium_vs_peers_pct,
            "peer_avg_change_pct": peer_avg_change_pct,
            "supply_chain_optimization": supply_chain_metrics,
            "deep_research_excerpt": deep_research_excerpt,
        }

        l_id = _record_derived(
            self.ledger,
            tool="market_intelligence.industry_research_analyst",
            inputs={"ticker": sym, "peers": peers, "has_supply_chain_spec": supply_chain_metrics is not None},
            output={
                "peer_count_valid": len(valid_peers),
                "peer_median_pe": peer_median_pe,
                "pe_premium_vs_peer_median_pct": pe_premium_vs_peers_pct,
                "relative_market_cap_vs_peer_median": relative_mcap_ratio,
            },
            source="Peer Quotes & Supply-Chain Analytics",
            ticker=sym,
            source_tag="INDUSTRY_PEERS",
            notes=f"Peer relative positioning for {sym} ({len(valid_peers)} peers)",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Benchmarked {sym} ({sector or 'sector unknown'}) across {len(valid_peers)} peer quote(s)"
            + (
                f"; P/E premium vs. peer median is {pe_premium_vs_peers_pct:+.1f}%"
                if pe_premium_vs_peers_pct is not None
                else ""
            )
            + (
                f"; modeled supply-chain cost/unit=${supply_chain_metrics.get('cost_per_unit_delivered')}"
                if supply_chain_metrics is not None
                else ""
            )
            + "."
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=_dedupe_strings(red_flags),
            sources=_dedupe_strings(sources),
            ledger_ids=_dedupe_strings(ledger_ids),
            reused_modules=list(self.reused_modules),
            warnings=_dedupe_strings(warnings),
        )


class GeopoliticalRiskAnalyst:
    """
    Specialist 3B: Owns `macro_tariffs_geopolitics`.
    Screens world news for tariff/sanction/export-control/geopolitical exposure,
    computes the sovereign 2Y-10Y Treasury spread from `DataLayer`/FRED, and
    optionally invokes `FixedIncomeMacroAgent` and `FuturesCommodityAgent`.
    """

    agent_id = "geopolitical_risk_analyst"
    agent_name = "Geopolitical Risk Analyst"
    division = "industry_geopolitics"
    reused_modules = [
        "agents.note_extractor.NoteExtractorAgent",
        "tools.data_layer.DataLayer.get_macro_series",
        "agents.fixed_income_macro_agent.FixedIncomeMacroAgent",
        "agents.futures_commodity_agent.FuturesCommodityAgent",
        "tools.google_news_scraper.get_cached_market_news_intel",
    ]
    owned_inputs = ["macro_tariffs_geopolitics"]
    excluded_scope = [
        "peer_multiples_supply_chain",
        "ticker_news_sentiment_scoring",
        "insider_form4_trades",
    ]

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger

    def analyze(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        ctx = dict(context or {})
        warnings: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        cik = self.source_hub.get_sec_cik(sym)
        filing_links = self.source_hub.get_sec_filing_links(sym)
        if filing_links:
            sources.extend(
                [
                    filing_links["edgar_browse_10k"],
                    filing_links["submissions"],
                ]
            )

        # 1. World news geopolitical / tariff / export-control screening
        world_news = self.source_hub.get_world_news() or {}
        news_available = bool(world_news.get("available"))
        raw_articles = world_news.get("articles") or []
        geo_hits: List[Dict[str, Any]] = []
        high_sev_hits = 0

        if news_available and isinstance(raw_articles, list):
            sources.append("tools.google_news_scraper.get_cached_market_news_intel")
            if world_news.get("ledger_id"):
                ledger_ids.append(str(world_news["ledger_id"]))
            for article in raw_articles:
                if isinstance(article, dict):
                    title = str(article.get("title") or article.get("headline") or "")
                    snippet = str(article.get("summary") or article.get("description") or "")
                    source_name = str(article.get("source") or article.get("publisher") or "")
                    url = article.get("link") or article.get("url")
                else:
                    title = str(article)
                    snippet = ""
                    source_name = ""
                    url = None
                haystack = f"{title} {snippet}".lower()
                matched = [kw for kw in _GEOPOLITICAL_KEYWORDS if kw in haystack]
                if matched:
                    is_high = any(kw in haystack for kw in _HIGH_SEVERITY_GEO_KEYWORDS)
                    if is_high:
                        high_sev_hits += 1
                    geo_hits.append(
                        {
                            "title": title[:200],
                            "source": source_name,
                            "keywords": matched[:6],
                            "high_severity": is_high,
                            "url": url,
                        }
                    )
        else:
            warnings.append(f"World news feed unavailable ({world_news.get('reason') or 'missing'}).")

        # 2. Macro sovereign yield curve (DGS10 & DGS2 strictly from hub or explicit context)
        dgs10_res = self.source_hub.get_macro_series("DGS10") or {}
        dgs2_res = self.source_hub.get_macro_series("DGS2") or {}
        dgs10 = _safe_float(dgs10_res.get("value"))
        dgs2 = _safe_float(dgs2_res.get("value"))
        dgs10_date = dgs10_res.get("date")
        dgs2_date = dgs2_res.get("date")

        if dgs10_res.get("ledger_id"):
            ledger_ids.append(str(dgs10_res["ledger_id"]))
        if dgs2_res.get("ledger_id"):
            ledger_ids.append(str(dgs2_res["ledger_id"]))

        if dgs10 is None:
            warnings.append(f"FRED/DataLayer DGS10 unavailable ({dgs10_res.get('reason') or 'missing'}).")
        if dgs2 is None:
            warnings.append(f"FRED/DataLayer DGS2 unavailable ({dgs2_res.get('reason') or 'missing'}).")

        # Merge optional explicit rates_curve only for tenors not fetched
        rates_curve: Dict[str, float] = {}
        ctx_curve = ctx.get("rates_curve")
        if isinstance(ctx_curve, dict):
            for tenor, val in ctx_curve.items():
                fv = _safe_float(val)
                if fv is not None:
                    rates_curve[str(tenor).upper()] = fv
        if dgs10 is not None:
            rates_curve["10Y"] = dgs10
        if dgs2 is not None:
            rates_curve["2Y"] = dgs2

        spread_2y_10y_bps: Optional[float] = None
        is_inverted_2y_10y: Optional[bool] = None
        curve_regime: Optional[str] = None
        macro_desk_output: Optional[Dict[str, Any]] = None

        if "10Y" in rates_curve and "2Y" in rates_curve:
            sources.append("tools.data_layer.DataLayer.get_macro_series(DGS10,DGS2)")
            spread_2y_10y_bps = round((rates_curve["10Y"] - rates_curve["2Y"]) * 100.0, 1)
            is_inverted_2y_10y = spread_2y_10y_bps < 0.0
            try:
                from agents.fixed_income_macro_agent import FixedIncomeMacroAgent

                fi_agent = FixedIncomeMacroAgent(ledger=self.ledger)
                fi_res = fi_agent.evaluate_yield_curve_macro(rates_curve)
                if fi_res.get("provenance_ledger_id"):
                    ledger_ids.append(str(fi_res["provenance_ledger_id"]))
                yca = fi_res.get("yield_curve_analysis") or {}
                # Use explicitly verified 2Y-10Y inversion when 3M wasn't provided (avoid engine default 3M)
                if "3M" in rates_curve:
                    curve_regime = str(yca.get("curve_regime") or "")
                    macro_desk_output = {
                        "curve_regime": curve_regime,
                        "spread_2y_10y_bps": spread_2y_10y_bps,
                        "spread_3m_10y_bps": yca.get("spread_3m_10y_bps"),
                        "is_inverted": bool(yca.get("is_inverted")),
                        "duration_recommendation": fi_res.get("portfolio_duration_recommendation"),
                    }
                    for rf in fi_res.get("red_flags") or []:
                        if isinstance(rf, dict) and rf.get("message"):
                            red_flags.append(str(rf["message"]))
                else:
                    if is_inverted_2y_10y:
                        curve_regime = "INVERTED (2Y-10Y Negative Slope)"
                        red_flags.append(
                            f"2Y-10Y Treasury curve is inverted by {abs(spread_2y_10y_bps):.1f} bps."
                        )
                    elif spread_2y_10y_bps > 150.0:
                        curve_regime = "STEEPENING (Reflation / Expansion Posture)"
                    elif spread_2y_10y_bps < 30.0:
                        curve_regime = "FLAT (Restrictive Policy Slope)"
                    else:
                        curve_regime = "NORMAL (Moderate Upward Slope)"
                    macro_desk_output = {
                        "curve_regime": curve_regime,
                        "spread_2y_10y_bps": spread_2y_10y_bps,
                        "spread_3m_10y_bps": None,
                        "is_inverted": is_inverted_2y_10y,
                        "duration_recommendation": "UNDERWEIGHT_DURATION" if is_inverted_2y_10y else "NEUTRAL_BENCHMARK",
                    }
                sources.append("agents.fixed_income_macro_agent.FixedIncomeMacroAgent")
            except Exception as exc:
                warnings.append(f"FixedIncomeMacroAgent unavailable: {str(exc)[:140]}")
        elif "10Y" in rates_curve or "2Y" in rates_curve:
            sources.append("tools.data_layer.DataLayer.get_macro_series")
            warnings.append("2Y-10Y spread incomplete: requires both DGS10 and DGS2.")

        # 3. Optional commodity futures term-structure risk check
        commodity_summary: Optional[Dict[str, Any]] = None
        comm_spec = ctx.get("commodity_curve")
        if isinstance(comm_spec, dict) and isinstance(comm_spec.get("curve"), list) and len(comm_spec["curve"]) >= 2:
            try:
                from agents.futures_commodity_agent import FuturesCommodityAgent

                fut_agent = FuturesCommodityAgent(ledger=self.ledger)
                c_res = fut_agent.evaluate_term_structure(
                    symbol=str(comm_spec.get("symbol") or "CL"),
                    commodity_name=str(comm_spec.get("commodity_name") or "Commodity"),
                    curve=comm_spec["curve"],
                )
                if c_res.get("provenance_ledger_id"):
                    ledger_ids.append(str(c_res["provenance_ledger_id"]))
                ts = c_res.get("term_structure") or {}
                commodity_summary = {
                    "symbol": c_res.get("symbol"),
                    "commodity_name": c_res.get("commodity_name"),
                    "curve_regime": ts.get("curve_regime"),
                    "is_contango": ts.get("is_contango"),
                    "roll_yield_annual_pct": ts.get("front_to_deferred_roll_yield_annual_pct"),
                    "tactical_bias": c_res.get("tactical_bias"),
                }
                for rf in c_res.get("red_flags") or []:
                    if isinstance(rf, dict) and rf.get("message"):
                        red_flags.append(str(rf["message"]))
                sources.append("agents.futures_commodity_agent.FuturesCommodityAgent")
            except Exception as exc:
                warnings.append(f"FuturesCommodityAgent failed: {str(exc)[:140]}")

        # 3b. Advisory Polymarket event/macro catalyst odds (strictly non-overriding)
        pm_query = str(ctx.get("polymarket_query") or f"{sym} tariff OR recession OR Fed rate").strip()
        pm_res = self.source_hub.get_polymarket_odds(pm_query) or {}
        if pm_res.get("ledger_id"):
            ledger_ids.append(str(pm_res["ledger_id"]))
        pm_markets = [m for m in (pm_res.get("markets") or []) if isinstance(m, dict)]
        polymarket_summary: Dict[str, Any] = {
            "query": pm_query,
            "status": pm_res.get("status"),
            "source_tag": "POLYMARKET_PUBLIC",
            "advisory_only": True,
            "overrides_risk_gates": False,
            "market_count": len(pm_markets),
            "markets": pm_markets[:5],
        }
        if pm_markets:
            sources.append("terminal.providers.polymarket_provider (POLYMARKET_PUBLIC)")

        has_any_data = bool(news_available or dgs10 is not None or dgs2 is not None or macro_desk_output or commodity_summary)
        if not has_any_data:
            if pm_markets:
                top_m = pm_markets[0]
                prob = _safe_float(top_m.get("implied_probability"))
                if prob is not None:
                    key_points.append(
                        f"Advisory Polymarket odds ({pm_query}): '{str(top_m.get('question') or '')[:100]}' implied {prob * 100.0:.1f}% (advisory only)."
                    )
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No world news, Treasury macro series, or commodity curve data available for geopolitical assessment of {sym}.",
                metrics={
                    "cik": cik,
                    "geopolitical_headline_count": 0,
                    "high_severity_headline_count": 0,
                    "dgs10": None,
                    "dgs2": None,
                    "spread_2y_10y_bps": None,
                    "polymarket_odds": polymarket_summary,
                },
                key_points=key_points,
                sources=_dedupe_strings(sources),
                ledger_ids=_dedupe_strings(ledger_ids),
                reused_modules=list(self.reused_modules),
                warnings=_dedupe_strings(warnings),
            )

        # 4. Score macro/geopolitical risk (0=low risk, 100=severe risk)
        risk_points = 0.0
        if len(geo_hits) > 0:
            risk_points += min(40.0, len(geo_hits) * 8.0)
            key_points.append(
                f"Screened {len(raw_articles)} world headline(s): {len(geo_hits)} matched tariff/sanction/geopolitical keywords ({high_sev_hits} high-severity)."
            )
            if high_sev_hits >= 2:
                risk_points += 20.0
                red_flags.append(
                    f"Elevated geopolitical/trade headline cluster: {high_sev_hits} high-severity sanction/ban/trade-war stories detected."
                )
        elif news_available:
            key_points.append(f"Screened {len(raw_articles)} world headline(s): 0 matched tariff/sanction/geopolitical keywords.")

        if spread_2y_10y_bps is not None:
            key_points.append(
                f"US Treasury 2Y-10Y spread: {spread_2y_10y_bps:+.1f} bps (10Y={rates_curve['10Y']:.2f}%, 2Y={rates_curve['2Y']:.2f}%, regime={curve_regime})."
            )
            if spread_2y_10y_bps < -50.0:
                risk_points += 35.0
            elif spread_2y_10y_bps < 0.0:
                risk_points += 20.0
            elif spread_2y_10y_bps < 25.0:
                risk_points += 10.0

        if commodity_summary is not None:
            key_points.append(
                f"Commodity curve ({commodity_summary['symbol']}): {commodity_summary['curve_regime']}, "
                f"annualized roll yield {commodity_summary['roll_yield_annual_pct']}%."
            )

        if pm_markets:
            for top_m in pm_markets[:2]:
                prob = _safe_float(top_m.get("implied_probability"))
                if prob is not None:
                    key_points.append(
                        f"Advisory Polymarket odds ({pm_query}): '{str(top_m.get('question') or '')[:100]}' implied {prob * 100.0:.1f}% (advisory only)."
                    )

        risk_score = round(min(100.0, risk_points), 1)
        if risk_score >= 60.0:
            signal: SignalDirection = "bearish"
        elif risk_score >= 30.0:
            signal = "caution"
        else:
            signal = "neutral"

        confidence = 0.0
        if news_available:
            confidence += 0.35
        if spread_2y_10y_bps is not None:
            confidence += 0.45
        elif dgs10 is not None or dgs2 is not None:
            confidence += 0.15
        if commodity_summary is not None:
            confidence += 0.15
        confidence = round(min(0.95, confidence), 2)

        status: FindingStatus = "ok" if (news_available and spread_2y_10y_bps is not None) else "partial"

        metrics: Dict[str, Any] = {
            "cik": cik,
            "total_world_articles_scanned": len(raw_articles) if news_available else 0,
            "geopolitical_headline_count": len(geo_hits),
            "high_severity_headline_count": high_sev_hits,
            "top_geopolitical_headlines": geo_hits[:8],
            "dgs10": dgs10,
            "dgs10_date": dgs10_date,
            "dgs2": dgs2,
            "dgs2_date": dgs2_date,
            "spread_2y_10y_bps": spread_2y_10y_bps,
            "is_inverted_2y_10y": is_inverted_2y_10y,
            "curve_regime": curve_regime,
            "macro_desk_summary": macro_desk_output,
            "commodity_term_structure": commodity_summary,
            "polymarket_odds": polymarket_summary,
            "geopolitical_macro_risk_score": risk_score,
        }

        l_id = _record_derived(
            self.ledger,
            tool="market_intelligence.geopolitical_risk_analyst",
            inputs={"ticker": sym, "world_articles_scanned": len(raw_articles) if news_available else 0},
            output={
                "geopolitical_headline_count": len(geo_hits),
                "high_severity_headline_count": high_sev_hits,
                "spread_2y_10y_bps": spread_2y_10y_bps,
                "geopolitical_macro_risk_score": risk_score,
                "polymarket_market_count": len(pm_markets),
            },
            source="World News Keyword Screener + FRED/DataLayer Yield Curve",
            ticker=sym,
            source_tag="MACRO_GEOPOLITICS",
            notes=f"Macro/geopolitical risk score {risk_score}/100 for {sym}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"Macro/geopolitical risk score {risk_score:.0f}/100 for {sym}: "
            f"{len(geo_hits)} tariff/sanction/geopolitical headline(s)"
            + (
                f", 2Y-10Y spread {spread_2y_10y_bps:+.1f} bps ({curve_regime})."
                if spread_2y_10y_bps is not None
                else ", 2Y-10Y spread unavailable."
            )
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=_dedupe_strings(red_flags),
            sources=_dedupe_strings(sources),
            ledger_ids=_dedupe_strings(ledger_ids),
            reused_modules=list(self.reused_modules),
            warnings=_dedupe_strings(warnings),
        )


class HeadOfIndustryGeopoliticalResearch:
    """
    Division 3 Lead: Synthesizes `IndustryResearchAnalyst` and `GeopoliticalRiskAnalyst`.
    """

    agent_id = "industry_geopolitical_lead"
    lead_id = "industry_geopolitical_lead"
    lead_name = "Head of Industry & Geopolitical Research"
    division_id = "industry_geopolitics"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger
        self.specialists = [
            IndustryResearchAnalyst(source_hub, ledger=ledger),
            GeopoliticalRiskAnalyst(source_hub, ledger=ledger),
        ]

    def run(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> DivisionDossier:
        sym = _clean_ticker(ticker)
        findings: List[SpecialistFinding] = [sp.analyze(sym, context=context) for sp in self.specialists]

        statuses = [f.status for f in findings]
        available_findings = [f for f in findings if f.status != "data_unavailable"]

        if not available_findings:
            status: FindingStatus = "data_unavailable"
            score = 50.0
            confidence = 0.0
        else:
            status = "ok" if all(s == "ok" for s in statuses) else "partial"
            weighted_sum = 0.0
            weight_total = 0.0
            for f in available_findings:
                w = max(0.1, float(f.confidence))
                weighted_sum += signal_to_score(f.signal, f.confidence) * w
                weight_total += w
            score = round(weighted_sum / weight_total, 2) if weight_total > 0 else 50.0
            confidence = round(sum(f.confidence for f in available_findings) / len(findings), 2)

        red_flags = _dedupe_strings([rf for f in findings for rf in f.red_flags])
        key_points = _dedupe_strings([kp for f in findings for kp in f.key_points])
        ledger_ids = _dedupe_strings([lid for f in findings for lid in f.ledger_ids])
        warnings = _dedupe_strings([w for f in findings for w in f.warnings])
        signal = _aggregate_signal(score, len(available_findings) == 0, bool(red_flags))

        synth_id = _record_derived(
            self.ledger,
            tool="market_intelligence.industry_geopolitical_lead",
            inputs={"ticker": sym},
            output={
                "status": status,
                "signal": signal,
                "score": score,
                "confidence": confidence,
                "available_specialists": len(available_findings),
            },
            source="Division 3 Industry & Geopolitics Synthesis",
            ticker=sym,
            source_tag="MACRO_GEOPOLITICS",
            notes=f"Industry & Geopolitics division synthesis for {sym}",
            payload={
                "division_id": self.division_id,
                "ticker": sym,
                "status": status,
                "signal": signal,
                "score": score,
                "confidence": confidence,
                "specialists": {
                    f.agent_id: {"status": f.status, "signal": f.signal, "metrics": f.metrics}
                    for f in findings
                },
            },
            input_refs=list(ledger_ids) or None,
        )
        if synth_id:
            ledger_ids.append(synth_id)

        summary = (
            f"Division 3 ({self.lead_name}) for {sym}: status={status}, signal={signal}, "
            f"score={score:.1f}/100 across {len(available_findings)}/{len(findings)} active specialist(s)."
        )

        return DivisionDossier(
            division_id=self.division_id,
            lead_id=self.lead_id,
            lead_name=self.lead_name,
            ticker=sym,
            status=status,
            signal=signal,
            score=score,
            confidence=confidence,
            summary=summary,
            specialist_findings=findings,
            key_points=key_points,
            red_flags=red_flags,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )
