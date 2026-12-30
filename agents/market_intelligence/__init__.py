"""
agents/market_intelligence - 23-Agent Hierarchical Market Intelligence System
(1 Chief -> 5 Division Leads -> 17 Specialists).
"""

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:
    pass

from agents.market_intelligence.chief import ChiefMarketIntelligenceOfficer
from agents.market_intelligence.equity_division import (
    EquityResearchLead,
    FinancialForensicsAnalyst,
    FundamentalResearchAnalyst,
    PreEarningsIntelligenceAnalyst,
)
from agents.market_intelligence.industry_geopolitics_division import (
    GeopoliticalRiskAnalyst,
    HeadOfIndustryGeopoliticalResearch,
    IndustryResearchAnalyst,
)
from agents.market_intelligence.market_activity_division import (
    FundHoldingsResearchAnalyst,
    HeadOfMarketActivityOwnershipResearch,
    InsiderActivityAnalyst,
    MarketVolumeIntelligenceAnalyst,
    ShortSellerResearchAnalyst,
)
from agents.market_intelligence.news_division import (
    MarketImpactAnalyst,
    MarketNewsResearchLead,
    NewsCredibilityAnalyst,
    NewsResearchAnalyst,
    SentimentAnalyst,
    StockMovementAnalyst,
)
from agents.market_intelligence.review_division import (
    BearCaseAnalyst,
    BullCaseAnalyst,
    IndependentResearchReviewLead,
    ResearchValidationAnalyst,
)
from agents.market_intelligence.schemas import (
    AGENT_REGISTRY,
    CHIEF_ID,
    CHIEF_NAME,
    AgentSpec,
    AgentTier,
    ChiefIntelligenceReport,
    DivisionDossier,
    FindingStatus,
    ReviewVerdict,
    SignalDirection,
    SpecialistFinding,
    ValidationVerdict,
    get_agent_registry,
    get_org_chart_tree,
    signal_to_score,
    verify_disjoint_scopes,
)
from agents.market_intelligence.sources import MarketIntelligenceSourceHub

__all__ = [
    # Root Orchestrator
    "ChiefMarketIntelligenceOfficer",
    # Division 1: Market News
    "MarketNewsResearchLead",
    "NewsResearchAnalyst",
    "SentimentAnalyst",
    "StockMovementAnalyst",
    "NewsCredibilityAnalyst",
    "MarketImpactAnalyst",
    # Division 2: Equity Research
    "EquityResearchLead",
    "FundamentalResearchAnalyst",
    "FinancialForensicsAnalyst",
    "PreEarningsIntelligenceAnalyst",
    # Division 3: Industry & Geopolitics
    "HeadOfIndustryGeopoliticalResearch",
    "IndustryResearchAnalyst",
    "GeopoliticalRiskAnalyst",
    # Division 4: Market Activity & Ownership
    "HeadOfMarketActivityOwnershipResearch",
    "MarketVolumeIntelligenceAnalyst",
    "InsiderActivityAnalyst",
    "FundHoldingsResearchAnalyst",
    "ShortSellerResearchAnalyst",
    # Division 5: Independent Research Review
    "IndependentResearchReviewLead",
    "BullCaseAnalyst",
    "BearCaseAnalyst",
    "ResearchValidationAnalyst",
    # Shared Source Hub
    "MarketIntelligenceSourceHub",
    # Schemas & Registry
    "AGENT_REGISTRY",
    "CHIEF_ID",
    "CHIEF_NAME",
    "AgentSpec",
    "AgentTier",
    "ChiefIntelligenceReport",
    "DivisionDossier",
    "FindingStatus",
    "ReviewVerdict",
    "SignalDirection",
    "SpecialistFinding",
    "ValidationVerdict",
    "get_agent_registry",
    "get_org_chart_tree",
    "signal_to_score",
    "verify_disjoint_scopes",
]
