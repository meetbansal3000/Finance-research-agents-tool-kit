"""
agents/market_intelligence/schemas.py - Typed Pydantic v2 contracts and 23-agent registry
for the hierarchical Market Intelligence architecture (1 Chief -> 5 Leads -> 17 Specialists).
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

AgentTier = Literal["chief", "lead", "specialist"]
FindingStatus = Literal["ok", "partial", "data_unavailable"]
SignalDirection = Literal["bullish", "bearish", "neutral", "caution", "unknown"]
ValidationVerdict = Literal["PASSED", "IMPRECISION", "FACTUAL_ERROR", "UNVERIFIED"]

CHIEF_ID = "chief_market_intelligence_officer"
CHIEF_NAME = "Chief Market Intelligence Officer"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class AgentSpec(BaseModel):
    """Static registry specification describing a single agent in the 23-agent hierarchy."""

    agent_id: str
    name: str
    tier: AgentTier
    division: str
    parent_id: Optional[str] = None
    class_name: str
    module_path: str
    reused_modules: List[str] = Field(default_factory=list)
    owned_inputs: List[str] = Field(default_factory=list)
    excluded_scope: List[str] = Field(default_factory=list)
    responsibility: str


class SpecialistFinding(BaseModel):
    """Standardized output contract returned by every specialist agent."""

    agent_id: str
    agent_name: str
    division: str
    status: FindingStatus
    signal: SignalDirection = "unknown"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    as_of: str = Field(default_factory=_utc_now_iso)
    period_end: Optional[str] = None
    summary: str = ""
    metrics: Dict[str, Any] = Field(default_factory=dict)
    key_points: List[str] = Field(default_factory=list)
    red_flags: List[str] = Field(default_factory=list)
    sources: List[str] = Field(default_factory=list)
    ledger_ids: List[str] = Field(default_factory=list)
    reused_modules: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class DivisionDossier(BaseModel):
    """Synthesized output contract returned by each of Divisions 1-4 leads."""

    division_id: str
    lead_id: str
    lead_name: str
    ticker: str
    status: FindingStatus
    signal: SignalDirection = "unknown"
    score: float = Field(default=50.0, ge=0.0, le=100.0)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    summary: str = ""
    specialist_findings: List[SpecialistFinding] = Field(default_factory=list)
    key_points: List[str] = Field(default_factory=list)
    red_flags: List[str] = Field(default_factory=list)
    ledger_ids: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class ReviewVerdict(BaseModel):
    """Isolated post-research review output produced by Division 5."""

    lead_id: str
    lead_name: str
    validation_status: ValidationVerdict
    approved_for_decision: bool
    bull_finding: SpecialistFinding
    bear_finding: SpecialistFinding
    validation_finding: SpecialistFinding
    bull_probability_pct: int = Field(default=50, ge=0, le=100)
    bear_probability_pct: int = Field(default=50, ge=0, le=100)
    unresolved_red_flags: List[str] = Field(default_factory=list)
    escalation_reasons: List[str] = Field(default_factory=list)
    summary: str = ""


class ChiefIntelligenceReport(BaseModel):
    """Final synthesized intelligence dossier emitted by the Chief Market Intelligence Officer."""

    run_id: str
    ticker: str
    company_name: str
    as_of: str = Field(default_factory=_utc_now_iso)
    chief_id: str = CHIEF_ID
    chief_name: str = CHIEF_NAME
    stance: str = "NEUTRAL"
    conviction_score: int = Field(default=50, ge=0, le=100)
    validation_status: ValidationVerdict = "UNVERIFIED"
    approved_for_decision: bool = False
    executive_summary: List[str] = Field(default_factory=list)
    divisions: Dict[str, DivisionDossier] = Field(default_factory=dict)
    review: ReviewVerdict
    invalidation_triggers: List[str] = Field(default_factory=list)
    all_red_flags: List[str] = Field(default_factory=list)
    active_agent_count: int = 0
    total_registry_agents: int = 23
    ledger_entries_count: int = 0
    ledger_integrity_verified: bool = True
    pit_lessons_applied: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


AGENT_REGISTRY: List[AgentSpec] = [
    # --- Root Orchestrator (1) ---
    AgentSpec(
        agent_id=CHIEF_ID,
        name=CHIEF_NAME,
        tier="chief",
        division="executive",
        parent_id=None,
        class_name="ChiefMarketIntelligenceOfficer",
        module_path="agents.market_intelligence.chief",
        reused_modules=[
            "tools.ledger.ProvenanceLedger",
            "tools.llm_router",
            "agents.meridian_orchestrator.MeridianMultiAssetOrchestrator",
        ],
        owned_inputs=["executive_synthesis_orchestration"],
        excluded_scope=[
            "raw_data_fetching",
            "specialist_metric_computation",
            "bypassing_review_division_gate",
        ],
        responsibility=(
            "Coordinates Divisions 1-4 in parallel, synthesizes cross-division intelligence, "
            "gates final conclusions through Division 5 Independent Research Review, and verifies provenance."
        ),
    ),
    # --- Division 1: Market News Research Lead (1 Lead + 5 Specialists) ---
    AgentSpec(
        agent_id="market_news_research_lead",
        name="Market News Research Lead",
        tier="lead",
        division="market_news",
        parent_id=CHIEF_ID,
        class_name="MarketNewsResearchLead",
        module_path="agents.market_intelligence.news_division",
        reused_modules=[
            "tools.google_news_scraper",
            "data.sentiment_ingest",
            "tools.deep_researcher_client",
        ],
        owned_inputs=["market_news_division_synthesis"],
        excluded_scope=[
            "fundamental_valuation",
            "insider_or_short_ownership",
            "final_validation_gatekeeping",
        ],
        responsibility=(
            "Aggregates Division 1 findings, deduplicates overlapping news events, "
            "and reconciles catalyst, credibility, sentiment, and price-reaction signals."
        ),
    ),
    AgentSpec(
        agent_id="news_research_analyst",
        name="Research Analyst",
        tier="specialist",
        division="market_news",
        parent_id="market_news_research_lead",
        class_name="NewsResearchAnalyst",
        module_path="agents.market_intelligence.news_division",
        reused_modules=[
            "tools.deep_researcher_client.DeepResearcherClient",
            "tools.google_news_scraper.fetch_ticker_due_diligence_news",
            "tools.oxylabs_web_api",
        ],
        owned_inputs=["news_event_timeline"],
        excluded_scope=[
            "dual_lens_sentiment_scoring",
            "price_return_computation",
            "source_credibility_tiering",
            "catalyst_materiality_scoring",
        ],
        responsibility=(
            "Gathers ticker-specific news flow, web research briefings, and recent event developments "
            "with graceful offline degradation."
        ),
    ),
    AgentSpec(
        agent_id="sentiment_analyst",
        name="Sentiment Analyst",
        tier="specialist",
        division="market_news",
        parent_id="market_news_research_lead",
        class_name="SentimentAnalyst",
        module_path="agents.market_intelligence.news_division",
        reused_modules=[
            "data.sentiment_ingest.ingest_ticker_sentiment",
            "agents.conviction_pipeline.score_dual_lens_sentiment",
            "tools.agent_reach_client",
        ],
        owned_inputs=["dual_lens_sentiment"],
        excluded_scope=[
            "news_event_timeline_collection",
            "source_credibility_tiering",
            "fundamental_valuation",
            "short_interest_analysis",
        ],
        responsibility=(
            "Evaluates dual-lens specialist vs. retail sentiment across news wires, Reddit, X, "
            "and Agent Reach qualitative channels."
        ),
    ),
    AgentSpec(
        agent_id="stock_movement_analyst",
        name="Stock Movement Analyst",
        tier="specialist",
        division="market_news",
        parent_id="market_news_research_lead",
        class_name="StockMovementAnalyst",
        module_path="agents.market_intelligence.news_division",
        reused_modules=[
            "tools.data_layer.DataLayer.get_quote",
            "tools.market_data_feed",
            "data.quant_compute.compute_fundamental_snapshot",
        ],
        owned_inputs=["price_return_benchmark"],
        excluded_scope=[
            "volume_liquidity_microstructure",
            "fundamental_valuation_multiples",
            "news_sentiment_scoring",
        ],
        responsibility=(
            "Measures trailing 1M/3M/1Y price reaction, 52-week range positioning, "
            "and relative performance against the SPY benchmark."
        ),
    ),
    AgentSpec(
        agent_id="news_credibility_analyst",
        name="News Credibility Analyst",
        tier="specialist",
        division="market_news",
        parent_id="market_news_research_lead",
        class_name="NewsCredibilityAnalyst",
        module_path="agents.market_intelligence.news_division",
        reused_modules=[
            "data.sentiment_ingest._SPAM_REGEX",
            "data.sentiment_ingest.SourceStatus",
        ],
        owned_inputs=["news_source_credibility"],
        excluded_scope=[
            "dual_lens_sentiment_scoring",
            "catalyst_materiality_scoring",
            "accounting_forensics",
        ],
        responsibility=(
            "Tiers media outlets and domains, screens promotional or spam noise, "
            "and checks headline corroboration against primary sources."
        ),
    ),
    AgentSpec(
        agent_id="market_impact_analyst",
        name="Market Impact Analyst",
        tier="specialist",
        division="market_news",
        parent_id="market_news_research_lead",
        class_name="MarketImpactAnalyst",
        module_path="agents.market_intelligence.news_division",
        reused_modules=[
            "tools.google_news_scraper.classify_catalysts",
            "tools.google_news_scraper.aggregate_ticker_news_signals",
            "agents.conviction_pipeline._extract_catalysts_stage",
        ],
        owned_inputs=["catalyst_materiality"],
        excluded_scope=[
            "news_source_credibility_tiering",
            "price_return_computation",
            "earnings_calendar_modeling",
        ],
        responsibility=(
            "Classifies material corporate catalysts (earnings, guidance, M&A, regulatory, litigation) "
            "and estimates directional headline impact."
        ),
    ),
    # --- Division 2: Equity Research Lead (1 Lead + 3 Specialists) ---
    AgentSpec(
        agent_id="equity_research_lead",
        name="Equity Research Lead",
        tier="lead",
        division="equity_research",
        parent_id=CHIEF_ID,
        class_name="EquityResearchLead",
        module_path="agents.market_intelligence.equity_division",
        reused_modules=[
            "agents.analyst.AnalystAgent",
            "agents.note_extractor.NoteExtractorAgent",
            "agents.options_greek_agent.OptionsGreekStrategist",
        ],
        owned_inputs=["equity_research_division_synthesis"],
        excluded_scope=[
            "news_sentiment_analysis",
            "ownership_and_short_interest",
            "final_validation_gatekeeping",
        ],
        responsibility=(
            "Compiles fundamental valuation, forensic accounting quality, and pre-earnings setup "
            "into a unified equity dossier."
        ),
    ),
    AgentSpec(
        agent_id="fundamental_research_analyst",
        name="Fundamental Research Analyst",
        tier="specialist",
        division="equity_research",
        parent_id="equity_research_lead",
        class_name="FundamentalResearchAnalyst",
        module_path="agents.market_intelligence.equity_division",
        reused_modules=[
            "agents.analyst.AnalystAgent",
            "data.quant_compute.compute_fundamental_snapshot",
            "tools.data_layer.DataLayer",
            "tools.calc",
        ],
        owned_inputs=["financial_statements_valuation"],
        excluded_scope=[
            "accounting_forensics_footnotes",
            "earnings_calendar_implied_move",
            "price_return_benchmarking",
        ],
        responsibility=(
            "Extracts primary filing fundamentals and computes valuation multiples, growth, "
            "profitability, leverage, and capital return metrics."
        ),
    ),
    AgentSpec(
        agent_id="financial_forensics_analyst",
        name="Financial Forensics Analyst",
        tier="specialist",
        division="equity_research",
        parent_id="equity_research_lead",
        class_name="FinancialForensicsAnalyst",
        module_path="agents.market_intelligence.equity_division",
        reused_modules=[
            "agents.note_extractor.NoteExtractorAgent",
            "tools.filing.FilingExtractor",
            "tools.filing_note_parser",
            "agents.skeptic.SkepticAgent",
        ],
        owned_inputs=["accounting_forensics_footnotes"],
        excluded_scope=[
            "financial_valuation_multiples",
            "macro_geopolitical_risk",
            "bull_thesis_synthesis",
        ],
        responsibility=(
            "Audits footnote disclosures, concentration risks, accruals, working-capital divergence, "
            "and operating cash flow to net income quality."
        ),
    ),
    AgentSpec(
        agent_id="pre_earnings_intelligence_analyst",
        name="Pre-Earnings Intelligence Analyst",
        tier="specialist",
        division="equity_research",
        parent_id="equity_research_lead",
        class_name="PreEarningsIntelligenceAnalyst",
        module_path="agents.market_intelligence.equity_division",
        reused_modules=[
            "tools.data_layer.DataLayer",
            "agents.options_greek_agent.OptionsGreekStrategist",
            "yfinance",
        ],
        owned_inputs=["earnings_calendar_implied_move"],
        excluded_scope=[
            "financial_statements_valuation",
            "news_event_timeline",
            "short_interest_analysis",
        ],
        responsibility=(
            "Tracks upcoming earnings dates, historical EPS surprise streaks, "
            "and implied-volatility/skew context heading into prints."
        ),
    ),
    # --- Division 3: Head of Industry & Geopolitical Research (1 Lead + 2 Specialists) ---
    AgentSpec(
        agent_id="industry_geopolitical_lead",
        name="Head of Industry & Geopolitical Research",
        tier="lead",
        division="industry_geopolitics",
        parent_id=CHIEF_ID,
        class_name="HeadOfIndustryGeopoliticalResearch",
        module_path="agents.market_intelligence.industry_geopolitics_division",
        reused_modules=[
            "tools.data_layer.DataLayer",
            "tools.google_news_scraper",
            "agents.fixed_income_macro_agent.FixedIncomeMacroAgent",
        ],
        owned_inputs=["industry_geopolitics_division_synthesis"],
        excluded_scope=[
            "company_accounting_forensics",
            "insider_and_fund_ownership",
            "final_validation_gatekeeping",
        ],
        responsibility=(
            "Synthesizes sector competitiveness, peer valuation context, "
            "and sovereign/macro/geopolitical risk constraints."
        ),
    ),
    AgentSpec(
        agent_id="industry_research_analyst",
        name="Industry Research Analyst",
        tier="specialist",
        division="industry_geopolitics",
        parent_id="industry_geopolitical_lead",
        class_name="IndustryResearchAnalyst",
        module_path="agents.market_intelligence.industry_geopolitics_division",
        reused_modules=[
            "tools.data_layer.DataLayer.get_quotes_batch",
            "tools.calc.supply_chain_opt.SupplyChainLogisticsOptimizer",
            "tools.deep_researcher_client.DeepResearcherClient",
        ],
        owned_inputs=["peer_multiples_supply_chain"],
        excluded_scope=[
            "macro_tariffs_geopolitics",
            "company_financial_statements_valuation",
            "volume_liquidity_flow",
        ],
        responsibility=(
            "Benchmarks sector peers, supply-chain sensitivity, and competitive positioning "
            "across comparable equities."
        ),
    ),
    AgentSpec(
        agent_id="geopolitical_risk_analyst",
        name="Geopolitical Risk Analyst",
        tier="specialist",
        division="industry_geopolitics",
        parent_id="industry_geopolitical_lead",
        class_name="GeopoliticalRiskAnalyst",
        module_path="agents.market_intelligence.industry_geopolitics_division",
        reused_modules=[
            "agents.note_extractor.NoteExtractorAgent",
            "tools.data_layer.DataLayer.get_macro_series",
            "agents.fixed_income_macro_agent.FixedIncomeMacroAgent",
            "agents.futures_commodity_agent.FuturesCommodityAgent",
            "tools.google_news_scraper.get_cached_market_news_intel",
        ],
        owned_inputs=["macro_tariffs_geopolitics"],
        excluded_scope=[
            "peer_multiples_supply_chain",
            "ticker_news_sentiment_scoring",
            "insider_form4_trades",
        ],
        responsibility=(
            "Monitors macro rates, world news headlines, tariff/sanction exposure, "
            "and geographic revenue risks."
        ),
    ),
    # --- Division 4: Head of Market Activity & Ownership Research (1 Lead + 4 Specialists) ---
    AgentSpec(
        agent_id="market_activity_ownership_lead",
        name="Head of Market Activity & Ownership Research",
        tier="lead",
        division="market_activity",
        parent_id=CHIEF_ID,
        class_name="HeadOfMarketActivityOwnershipResearch",
        module_path="agents.market_intelligence.market_activity_division",
        reused_modules=[
            "tools.market_data_feed",
            "tools.sec_cik",
            "tools.trading_analytics",
        ],
        owned_inputs=["market_activity_division_synthesis"],
        excluded_scope=[
            "fundamental_valuation",
            "macro_geopolitical_risk",
            "final_validation_gatekeeping",
        ],
        responsibility=(
            "Reconciles tape volume flow, insider conviction, institutional sponsorship, "
            "and short-seller positioning."
        ),
    ),
    AgentSpec(
        agent_id="market_volume_intelligence_analyst",
        name="Market Volume Intelligence Analyst",
        tier="specialist",
        division="market_activity",
        parent_id="market_activity_ownership_lead",
        class_name="MarketVolumeIntelligenceAnalyst",
        module_path="agents.market_intelligence.market_activity_division",
        reused_modules=[
            "tools.market_data_feed",
            "tools.trading_analytics",
            "tools.tca_model",
        ],
        owned_inputs=["volume_liquidity_flow"],
        excluded_scope=[
            "price_return_benchmarking",
            "insider_form4_trades",
            "institutional_fund_holdings",
        ],
        responsibility=(
            "Analyzes relative volume (RVOL), VWAP proximity, abnormal volume spikes, "
            "and trading liquidity conditions."
        ),
    ),
    AgentSpec(
        agent_id="insider_activity_analyst",
        name="Insider Activity Analyst",
        tier="specialist",
        division="market_activity",
        parent_id="market_activity_ownership_lead",
        class_name="InsiderActivityAnalyst",
        module_path="agents.market_intelligence.market_activity_division",
        reused_modules=[
            "tools.sec_cik.resolve_cik",
            "tools.deep_researcher_client.DeepResearcherClient",
            "yfinance",
        ],
        owned_inputs=["insider_form4_trades"],
        excluded_scope=[
            "institutional_fund_holdings",
            "short_interest_activist_reports",
            "volume_liquidity_flow",
        ],
        responsibility=(
            "Evaluates net insider buying vs. selling patterns, executive transaction clustering, "
            "and SEC CIK/Form 4 linkage."
        ),
    ),
    AgentSpec(
        agent_id="fund_holdings_research_analyst",
        name="Fund Holdings Research Analyst",
        tier="specialist",
        division="market_activity",
        parent_id="market_activity_ownership_lead",
        class_name="FundHoldingsResearchAnalyst",
        module_path="agents.market_intelligence.market_activity_division",
        reused_modules=[
            "tools.sec_cik.resolve_cik",
            "data.sentiment_ingest",
            "yfinance",
        ],
        owned_inputs=["institutional_fund_holdings"],
        excluded_scope=[
            "insider_form4_trades",
            "short_interest_activist_reports",
            "financial_statements_valuation",
        ],
        responsibility=(
            "Assesses institutional and mutual-fund holder concentration, "
            "ownership mix, and top sponsor positioning."
        ),
    ),
    AgentSpec(
        agent_id="short_seller_research_analyst",
        name="Short-Seller Research Analyst",
        tier="specialist",
        division="market_activity",
        parent_id="market_activity_ownership_lead",
        class_name="ShortSellerResearchAnalyst",
        module_path="agents.market_intelligence.market_activity_division",
        reused_modules=[
            "agents.conviction_pipeline",
            "tools.agent_reach_client",
            "yfinance",
        ],
        owned_inputs=["short_interest_activist_reports"],
        excluded_scope=[
            "insider_form4_trades",
            "institutional_fund_holdings",
            "dual_lens_sentiment_scoring",
        ],
        responsibility=(
            "Monitors short interest percent of float, days-to-cover ratio, "
            "short-report narratives, and squeeze risk."
        ),
    ),
    # --- Division 5: Independent Research Review Lead (1 Lead + 3 Specialists) ---
    AgentSpec(
        agent_id="independent_research_review_lead",
        name="Independent Research Review Lead",
        tier="lead",
        division="research_review",
        parent_id=CHIEF_ID,
        class_name="IndependentResearchReviewLead",
        module_path="agents.market_intelligence.review_division",
        reused_modules=[
            "agents.verifier.ReportVerifier",
            "agents.skeptic.SkepticAgent",
            "agents.cross_asset_risk_officer.CrossAssetRiskOfficer",
        ],
        owned_inputs=["research_review_gatekeeping"],
        excluded_scope=[
            "primary_data_fetching",
            "modifying_division_1_to_4_findings",
            "bypassing_provenance_audit",
        ],
        responsibility=(
            "Acts as isolated post-research gatekeeper after Divisions 1-4 complete, "
            "balancing bull/bear evidence and issuing approval or escalation flags."
        ),
    ),
    AgentSpec(
        agent_id="bull_case_analyst",
        name="Bull Case Analyst",
        tier="specialist",
        division="research_review",
        parent_id="independent_research_review_lead",
        class_name="BullCaseAnalyst",
        module_path="agents.market_intelligence.review_division",
        reused_modules=[
            "agents.conviction_pipeline",
            "agents.nvidia_agent.NvidiaResearchAgent",
        ],
        owned_inputs=["bull_thesis_synthesis"],
        excluded_scope=[
            "primary_data_fetching",
            "bear_thesis_stress_test",
            "provenance_validation_audit",
        ],
        responsibility=(
            "Constructs the strongest evidence-backed upside thesis grounded exclusively "
            "in verified division findings and ledger entries."
        ),
    ),
    AgentSpec(
        agent_id="bear_case_analyst",
        name="Bear Case Analyst",
        tier="specialist",
        division="research_review",
        parent_id="independent_research_review_lead",
        class_name="BearCaseAnalyst",
        module_path="agents.market_intelligence.review_division",
        reused_modules=[
            "agents.skeptic.SkepticAgent",
            "agents.conviction_pipeline",
        ],
        owned_inputs=["bear_thesis_stress_test"],
        excluded_scope=[
            "primary_data_fetching",
            "bull_thesis_synthesis",
            "provenance_validation_audit",
        ],
        responsibility=(
            "Constructs the red-team downside thesis, highlighting valuation sensitivities, "
            "accounting flags, macro headwinds, and thesis-invalidation triggers."
        ),
    ),
    AgentSpec(
        agent_id="research_validation_analyst",
        name="Research Validation Analyst",
        tier="specialist",
        division="research_review",
        parent_id="independent_research_review_lead",
        class_name="ResearchValidationAnalyst",
        module_path="agents.market_intelligence.review_division",
        reused_modules=[
            "agents.verifier.ReportVerifier",
            "tools.ledger.ProvenanceLedger",
            "agents.cross_asset_risk_officer.CrossAssetRiskOfficer",
        ],
        owned_inputs=["provenance_validation_audit"],
        excluded_scope=[
            "primary_data_fetching",
            "bull_thesis_synthesis",
            "bear_thesis_stress_test",
        ],
        responsibility=(
            "Performs 4-tier provenance and factual verification audit "
            "(PASSED, IMPRECISION, FACTUAL_ERROR, UNVERIFIED) and enforces zero-fabrication invariants."
        ),
    ),
]


def get_agent_registry() -> List[AgentSpec]:
    """Return a copy of the canonical 23-agent registry."""
    return list(AGENT_REGISTRY)


def get_org_chart_tree() -> Dict[str, Any]:
    """Build a nested org-chart dictionary rooted at the Chief Market Intelligence Officer."""
    nodes: Dict[str, Dict[str, Any]] = {
        spec.agent_id: {
            "agent_id": spec.agent_id,
            "name": spec.name,
            "tier": spec.tier,
            "division": spec.division,
            "class_name": spec.class_name,
            "module_path": spec.module_path,
            "children": [],
        }
        for spec in AGENT_REGISTRY
    }
    root: Optional[Dict[str, Any]] = None
    for spec in AGENT_REGISTRY:
        node = nodes[spec.agent_id]
        if spec.parent_id is None:
            root = node
        elif spec.parent_id in nodes:
            nodes[spec.parent_id]["children"].append(node)
    return root if root is not None else {}


def verify_disjoint_scopes() -> Tuple[bool, List[str]]:
    """
    Verify that all specialist agents have non-empty, pairwise-disjoint `owned_inputs`.
    Returns `(True, [])` when clean, or `(False, errors)` describing any missing or overlapping keys.
    """
    owner_by_key: Dict[str, str] = {}
    errors: List[str] = []
    for spec in AGENT_REGISTRY:
        if spec.tier != "specialist":
            continue
        if not spec.owned_inputs:
            errors.append(f"Specialist '{spec.agent_id}' has empty owned_inputs.")
            continue
        for key in spec.owned_inputs:
            if key in owner_by_key:
                errors.append(
                    f"Overlapping owned_inputs key '{key}' between "
                    f"'{owner_by_key[key]}' and '{spec.agent_id}'."
                )
            else:
                owner_by_key[key] = spec.agent_id
    return (len(errors) == 0, errors)


def signal_to_score(signal: SignalDirection, confidence: float) -> float:
    """
    Map a qualitative signal direction and confidence [0.0, 1.0] to a 0-100 score.

    - neutral / unknown -> 50.0
    - bullish           -> 50.0 + 50.0 * conf
    - bearish           -> 50.0 - 50.0 * conf
    - caution           -> 50.0 - 20.0 * conf
    """
    conf = max(0.0, min(1.0, float(confidence)))
    if signal == "bullish":
        raw = 50.0 + 50.0 * conf
    elif signal == "bearish":
        raw = 50.0 - 50.0 * conf
    elif signal == "caution":
        raw = 50.0 - 20.0 * conf
    else:
        raw = 50.0
    return round(max(0.0, min(100.0, raw)), 2)
