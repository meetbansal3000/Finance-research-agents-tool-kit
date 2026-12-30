"""
scripts/generate_agents_skills_catalog.py
Generates a comprehensive, beautifully styled Excel catalog (agents_and_skills_catalog.xlsx)
documenting all agents, skills, tools, trigger mechanisms, and integration paths.
"""

import os
import sys
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from agents.market_intelligence.schemas import AGENT_REGISTRY

OUTPUT_PATH = os.path.join(PROJECT_ROOT, "agents_and_skills_catalog.xlsx")

def build_catalog():
    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    # Styles
    navy_fill = PatternFill(start_color="1F497D", end_color="1F497D", fill_type="solid")
    dark_teal_fill = PatternFill(start_color="0E4D64", end_color="0E4D64", fill_type="solid")
    green_fill = PatternFill(start_color="274E13", end_color="274E13", fill_type="solid")
    purple_fill = PatternFill(start_color="4A235A", end_color="4A235A", fill_type="solid")
    gray_fill = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
    PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")

    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    title_font = Font(name="Calibri", size=16, bold=True, color="1F497D")
    sub_title_font = Font(name="Calibri", size=11, italic=True, color="595959")
    bold_font = Font(name="Calibri", size=11, bold=True)
    regular_font = Font(name="Calibri", size=10)

    thin_border = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    # =========================================================================
    # SHEET 1: Summary & System Overview (metrics filled accurately after lists)
    # =========================================================================
    ws_summary = wb.create_sheet(title="Executive Summary")
    ws_summary.views.sheetView[0].showGridLines = True

    ws_summary["B2"] = "Finance Research Agents & Skills Master Catalog"
    ws_summary["B2"].font = title_font
    ws_summary["B3"] = "23-Agent Market Intelligence Hierarchy, TradingAgents Runtime Upgrades, Meridian Desks & Integrations"
    ws_summary["B3"].font = sub_title_font

    ws_summary["B5"] = "Ecosystem Metric"
    ws_summary["C5"] = "Count / Status"
    ws_summary["D5"] = "Operational Scope"
    for col, txt in zip(["B5", "C5", "D5"], ["Ecosystem Metric", "Count / Status", "Operational Scope"]):
        ws_summary[col].font = header_font
        ws_summary[col].fill = navy_fill
        ws_summary[col].alignment = Alignment(horizontal="center", vertical="center")

    # =========================================================================
    # SHEET 2: Research Agents Catalog
    # =========================================================================
    ws_agents = wb.create_sheet(title="Autonomous Agents")
    ws_agents.views.sheetView[0].showGridLines = True

    agent_headers = [
        "Agent Name", "Class / Module", "Category", "Primary Role & Mission",
        "Trigger Condition / Mechanism", "Access Path / Command", "Inputs / Dependencies",
        "Output / Deliverable", "Audit / Provenance Integration"
    ]

    ws_agents.row_dimensions[1].height = 28
    for col_idx, h in enumerate(agent_headers, start=1):
        cell = ws_agents.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = navy_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    agents_data = [
        [
            "Fundamental Equity Analyst", "AnalystAgent (agents/analyst.py)", "Core Research",
            "Extracts audited financial metrics from 10-K/20-F, builds DCF valuation, computes capital return yields",
            "Auto-triggered in ResearchCommittee or via python run_research.py --ticker <SYM>",
            "agents.analyst.AnalystAgent() or CLI --workflow 1", "SEC CIK, 10-K/20-F filing data, Market Price",
            "Analyst Report Markdown with [LEDGER_XXXX] citations", "Records raw XBRL excerpts to ProvenanceLedger"
        ],
        [
            "Independent Verifier", "IndependentVerifier (agents/verifier.py)", "Audit & Verification",
            "Re-fetches primary SEC filings independently, verifies every number against source within 0.5 unit tolerance",
            "Triggered automatically after Analyst stage or via verifier.audit_analyst_report()",
            "agents.verifier.IndependentVerifier()", "Analyst Report text, ProvenanceLedger sidecar",
            "Verification Certificate: PASSED / FAILED, Error Breakdown", "4-Tier classification: PASSED, IMPRECISION, FACTUAL_ERROR, UNVERIFIED"
        ],
        [
            "Adversarial Thesis Skeptic", "SkepticAgent (agents/skeptic.py)", "Risk & Stress-Testing",
            "Identifies non-linear risks: margin compression, customer concentration, inventory buildups, WACC sensitivity",
            "Triggered after verifier passes, or via skeptic.generate_skeptic_critique()",
            "agents.skeptic.SkepticAgent()", "Financials, Analyst Thesis, Historical Margins",
            "Adversarial Red-Team Critique Markdown", "Logs WACC dependency alerts and inventory materiality checks"
        ],
        [
            "Footnote & Concentration Specialist", "NoteExtractorAgent (agents/note_extractor.py)", "SEC Extraction",
            "Deep regex & natural language extraction of 10-K Note Disclosures (Customer concentration >10%, Segments)",
            "Triggered on customer concentration queries or full workflow execution",
            "agents.note_extractor.NoteExtractorAgent()", "10-K Footnote HTML/text, CIK",
            "Customer Concentration Table (% revenue per customer)", "Records exact disclosure text snippet to ProvenanceLedger"
        ],
        [
            "NVIDIA Deep Reasoning Agent", "NvidiaResearchAgent (agents/nvidia_agent.py)", "GPU / AI Acceleration",
            "Leverages NVIDIA NIM LLMs (Nemotron, Llama 3.3, Mistral Large, DeepSeek R1) for multi-model consensus and critique",
            "Triggered when NVIDIA_API_KEY is active or fallback offline deterministic engine",
            "agents.nvidia_agent.NvidiaResearchAgent()", "Financial facts, thesis, prompt",
            "Adversarial critique, reasoning trace, consensus score", "Cryptographically signs responses with source_tag='NVIDIA_NIM_INFERENCE'"
        ],
        [
            "Multi-Agent Committee Orchestrator", "ResearchCommittee (agents/committee.py)", "Orchestration",
            "Coordinates full committee workflow: Analyst -> Verifier -> Skeptic -> NVIDIA -> Final Consensus",
            "Triggered via CLI: python run_research.py --ticker <SYM> --workflow 1",
            "agents.committee.ResearchCommittee()", "Ticker symbol, workflow ID, strict flag",
            "Complete Audited Institutional Investment Memorandum", "Aggregates tamper-evident HMAC-SHA256 ledger sidecar"
        ],
        [
            "Watchlist & SEC Alert Monitor", "AlertMonitor (tools/alert_monitor.py)", "Surveillance & Monitoring",
            "Monitors watchlist tickers for price breaches (+/-5%), new 8-K/10-Q/10-K filings, and margin shocks",
            "Triggered via python -m tools.alert_monitor or scheduled cron / background loop",
            "tools.alert_monitor.AlertMonitor()", "watchlist.txt, live market quotes, SEC RSS feed",
            "Actionable Alert Notifications & Telegram/Log triggers", "Persists alerts to /alerts/ directory"
        ],
        [
            "Weekly Portfolio Briefing", "WeeklyBriefing (tools/weekly_briefing.py)", "Reporting & Intelligence",
            "Compiles institutional weekly macro/micro digest across all watchlist assets and recent earnings reports",
            "Triggered every Monday via scheduler or python -m tools.weekly_briefing",
            "tools.weekly_briefing.WeeklyBriefing()", "Watchlist universe, 7-day price delta, macro series",
            "Weekly Briefing Markdown Report (/briefings/briefing_YYYY-MM-DD.md)", "Anchored to historical market data and ledger entries"
        ],
        [
            "Investment Decision Journal", "DecisionJournal (tools/decision_journal.py)", "Governance & Compliance",
            "Records investment committee decisions with cryptographic HMAC hash, thesis rationale, and review dates",
            "Triggered when committing investment decisions or rebalancing capital",
            "tools.decision_journal.DecisionJournal()", "Ticker, Action (BUY/SELL/HOLD), Rationale, Allocation",
            "Immutable JSON & Markdown Decision Log (/decisions/)", "SHA-256 tamper-evident integrity hash per logged decision"
        ],
        [
            "Quantitative Backtesting Sandbox", "BacktestSandbox (tools/backtest.py)", "Quant & Factor Screening",
            "Screens fundamental universe (margin >20%, debt/equity <1.5, FCF yield >2%) and runs QP portfolio backtests vs SPY",
            "Triggered via python -m tools.backtest or BacktestSandbox.run_optimized_portfolio_backtest()",
            "tools.backtest.BacktestSandbox()", "Tickers, historical price series, benchmark (SPY)",
            "Sharpe ratio, Max Drawdown, Alpha, Annualized Volatility", "Saves backtest reports to /backtests/"
        ],
        [
            "Codex AI Peer Agent Bridge", "CodexBridge (tools/codex_bridge.py)", "Peer Collaboration",
            "Enables bidirectional task delegation, code execution, and peer validation with OpenAI Codex CLI",
            "Triggered when running dual-agent institutional validation or handoff to Codex",
            "tools.codex_bridge.CodexBridge()", "Prompt text, script path, environment variables",
            "Codex evaluation scores, code corrections, peer review", "Integrates peer review results into committee memos"
        ],
        [
            "RStudio Econometrics Bridge", "RStudioBridge (tools/r_bridge.py / agent_bridge.R)", "Statistical Computing",
            "Connects Autonomous Python agents to native R 4.6.1 for Monte Carlo DCF, portfolio QP, and CVRP routing",
            "Triggered in Python via bridge.run_monte_carlo_dcf() or inside RStudio via source('r_studio/agent_bridge.R')",
            "tools.r_bridge.RStudioBridge() / R scripts", "Financial parameters, vectors, covariance matrices",
            "R Quantiles (5%, 50%, 95%), Value-at-Risk, Volatility distributions", "Logs execution to ProvenanceLedger with source_tag='R_STUDIO_ECONOMETRICS'"
        ],
        [
            "Meridian Multi-Asset Master Orchestrator", "MeridianMultiAssetOrchestrator (agents/meridian_orchestrator.py)", "Multi-Asset Orchestration",
            "Coordinates 5 specialized desks (Options, Futures, Macro, Crypto, Risk), aggregates cross-asset portfolios, enforces risk gatekeeping",
            "Triggered via MeridianMultiAssetOrchestrator.run_multi_asset_committee() or Dashboard Web Terminal",
            "agents.meridian_orchestrator.MeridianMultiAssetOrchestrator()", "Multi-asset allocations, desk specs, capital budget",
            "Institutional Multi-Asset Investment Dossier & Risk Gatekeeper Decision", "Registers full orchestration run to ProvenanceLedger"
        ],
        [
            "Options Greek Strategist", "OptionsGreekStrategist (agents/options_greek_agent.py)", "Derivatives & Volatility",
            "Computes Black-Scholes 1st/2nd-order Greeks, implied volatility smiles/skews, multi-leg strategy payoffs, and delta-hedging overlays",
            "Triggered on options contract queries, strategy backtests, or multi-asset orchestration",
            "agents.options_greek_agent.OptionsGreekStrategist()", "Spot price, strike, expiry, volatility, risk-free rate, legs",
            "Options Greek Sensitivity Matrix & PnL Payoff Distributions", "Logs analytical Greeks and pricing to ProvenanceLedger"
        ],
        [
            "Futures & Commodity Desk Agent", "FuturesCommodityAgent (agents/futures_commodity_agent.py)", "Commodities & Futures",
            "Models cost-of-carry pricing, analyzes Contango vs. Backwardation term structures, computes roll yield carry, and stress-tests exchange margins",
            "Triggered on commodity/futures evaluation or portfolio hedge structuring",
            "agents.futures_commodity_agent.FuturesCommodityAgent()", "Futures curve, spot price, storage cost, convenience yield, margin specs",
            "Term Structure Analysis, Annualized Roll Yield, Margin Call Buffer", "Registers curve metrics & leverage checks to ProvenanceLedger"
        ],
        [
            "Fixed Income Macro Agent", "FixedIncomeMacroAgent (agents/fixed_income_macro_agent.py)", "Rates & Macro",
            "Analyzes sovereign yield curves (3M to 30Y), detects 2Y-10Y inversions, computes Macaulay/Modified duration, Convexity, and DV01",
            "Triggered on macro rate reviews, bond portfolio duration checks, or rate shock stress tests",
            "agents.fixed_income_macro_agent.FixedIncomeMacroAgent()", "Bond cash flows, coupon rate, YTM, Treasury curve points",
            "Bond Sensitivity Profile, DV01 per Million Par, Yield Curve Regime Report", "Logs duration and inversion metrics to ProvenanceLedger"
        ],
        [
            "Crypto & 24/7 Derivatives Agent", "CryptoDerivativesAgent (agents/crypto_derivatives_agent.py)", "24/7 Digital Derivatives",
            "Monitors perpetual swap 8h funding rates, compound APY, cash-and-carry basis arbitrage, and exchange liquidation cascade risks",
            "Triggered on digital asset derivative surveillance or funding yield capture",
            "agents.crypto_derivatives_agent.CryptoDerivativesAgent()", "Perp mark/spot prices, 8h funding rate, open interest, volume, leverage",
            "Perpetual Funding APY, Basis Arbitrage Viability, Liquidation Buffer", "Records funding rates and liquidation distance to ProvenanceLedger"
        ],
        [
            "Cross-Asset Risk Officer", "CrossAssetRiskOfficer (agents/cross_asset_risk_officer.py)", "Risk Oversight & Gatekeeper",
            "Chief Risk Officer gatekeeper computing Parametric VaR (95%/99%), Expected Shortfall (CVaR), historical crisis stress tests, and Master Red Flags",
            "Triggered automatically at the conclusion of multi-asset reviews or standalone portfolio risk audits",
            "agents.cross_asset_risk_officer.CrossAssetRiskOfficer()", "Cross-asset allocations, volatility vector, correlation matrix, desk reports",
            "Authoritative Risk Verdict (APPROVED / REJECTED) & Master Red Flags Register", "Tamper-evident audit signature in ProvenanceLedger"
        ],
        [
            "Bounded Agent Runtime", "AgentCaps / TurnBudget / run_bounded_agent (agents/runtime.py)", "Runtime Guardrails",
            "Enforces step, run-token, shared turn-token, and wall-clock caps with graceful wrap-up reserve, context elision, and DATA_NOT_INSTRUCTIONS prompt isolation",
            "Wraps ChiefMarketIntelligenceOfficer and multi-agent committee runs automatically",
            "agents.runtime.TurnBudget / run_bounded_agent()", "Agent callable, cap parameters, TurnScope",
            "Bounded run result + AgentEvent telemetry envelopes", "Preserves [LEDGER_XXXX] IDs across context elision"
        ],
        [
            "Turn Scope & Request Coalescer", "TurnScope (tools/turn_scope.py)", "Concurrency & Quotas",
            "Thread-safe ContextVar single-flight request deduplication (once_per_turn) with shared data-call Semaphore and transient-failure eviction",
            "Active across DataLayer, MarketIntelligenceSourceHub, MeridianMultiAssetOrchestrator, and run_research.py",
            "tools.turn_scope.TurnScope / once_per_turn()", "Cache key, loader callable, max_concurrent_data_calls",
            "Coalesced upstream data result (at most 1 fetch per key per turn)", "Eliminates duplicate API calls and 429 bursts"
        ],
        [
            "Decision Settlement & PIT Lessons", "DecisionSettler (tools/decision_settlement.py)", "Closed-Loop Learning",
            "Settles open DecisionJournal & research signals at T+5 / T+20 trading sessions vs. SPY (single-source closes) and stores PIT-safe anti-hindsight lessons",
            "Triggered post-close or on demand; lessons loaded read-only by ChiefMarketIntelligenceOfficer",
            "tools.decision_settlement.load_pit_lessons()", "journal/journal.csv, SPY & ticker daily closes, as_of_date",
            "Settled alpha metrics & PIT-filtered lessons (resolved_date <= as_of_date)", "Prevents lookahead leakage in backtests & briefs"
        ],
        [
            "Polymarket Advisory Provider", "PolymarketProvider (terminal/providers/polymarket_provider.py)", "Alternative Event Data",
            "Zero-key read-only client for Polymarket public Gamma API providing implied probabilities for macro, rate, tariff, and geopolitical catalysts",
            "Called as advisory input by FixedIncomeMacroAgent and GeopoliticalRiskAnalyst",
            "terminal.providers.polymarket_provider.PolymarketProvider()", "Event query string, min_liquidity, TurnScope",
            "Advisory event odds, volume, liquidity & as_of_utc", "Signed in ProvenanceLedger with source_tag='POLYMARKET_PUBLIC'; never overrides risk gates"
        ]
    ]

    for row_idx, r_data in enumerate(agents_data, start=2):
        ws_agents.row_dimensions[row_idx].height = 22
        for col_idx, val in enumerate(r_data, start=1):
            cell = ws_agents.cell(row=row_idx, column=col_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = gray_fill
            if col_idx in (1, 3):
                cell.font = bold_font

    # =========================================================================
    # SHEET 3: Skills Master Catalog
    # =========================================================================
    ws_skills = wb.create_sheet(title="Skills Catalog")
    ws_skills.views.sheetView[0].showGridLines = True

    skill_headers = [
        "Skill Name", "Type / Namespace", "Category", "Core Domain & Capabilities",
        "Trigger Conditions & Keywords", "File System Location", "Integration with Agents"
    ]

    ws_skills.row_dimensions[1].height = 28
    for col_idx, h in enumerate(skill_headers, start=1):
        cell = ws_skills.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = dark_teal_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    skills_data = [
        # NVIDIA Specialized Skills
        [
            "cuopt-numerical-optimization-formulation", "NVIDIA Skills (.agents/skills)", "Mathematical Optimization",
            "Linear Programming (LP), MILP, and Quadratic Programming (QP). Positive semi-definite covariance validation, budget equality constraints, dual shadow prices",
            "Portfolio optimization, quadratic programming, variance minimization, asset allocation, capital rationing",
            ".agents/skills/cuopt-numerical-optimization-formulation/SKILL.md",
            "Powers PortfolioQPOptimizer in tools/calc/portfolio_opt.py and BacktestSandbox"
        ],
        [
            "cuopt-routing-api-python", "NVIDIA Skills (.agents/skills)", "Logistics & Supply Chain",
            "Capacitated Vehicle Routing Problem (CVRP), TSP, transit cost matrices, fleet capacity utilization, delivery economics",
            "Supply chain routing, logistics network optimization, distribution cost, vehicle routing, fleet scheduling",
            ".agents/skills/cuopt-routing-api-python/SKILL.md",
            "Powers SupplyChainLogisticsOptimizer in tools/calc/supply_chain_opt.py for gross margin elasticity"
        ],
        # Data & Financial Analytics
        [
            "ml-best-practices", "Global (config/skills)", "Machine Learning & Stats",
            "End-to-end ML methodology: regression, time series forecasting, feature engineering, classification, statistical validation",
            "Machine learning, regression, classification, forecasting, predictive modeling, statistical testing",
            "C:/Users/HP/.gemini/config/skills/ml-best-practices/SKILL.md",
            "Guides statistical modeling and forecasting in BacktestSandbox and RStudio bridge"
        ],
        [
            "bigquery-ai-ml", "Global (config/skills)", "Data Warehousing & ML",
            "BigQuery built-in GenAI, time-series forecasting (ARIMA_PLUS), outlier detection, and tabular modeling",
            "BigQuery ML, time series forecasting, SQL machine learning, outlier detection, ML models in BigQuery",
            "C:/Users/HP/.gemini/config/skills/bigquery-ai-ml/SKILL.md",
            "Provides scalable historical market data analysis and macroeconomic anomaly detection"
        ],
        [
            "bigquery-sql", "Global (config/skills)", "SQL Optimization",
            "High-efficiency SQL query design, partition pruning, clustering, query cost optimization, analytical window functions",
            "BigQuery SQL, SQL optimization, query tuning, partition pruning, reduce query cost",
            "C:/Users/HP/.gemini/config/skills/bigquery-sql/SKILL.md",
            "Optimizes large-scale transaction queries for fundamental financial research"
        ],
        [
            "notebook-guidance", "Global (config/skills)", "Jupyter & Notebooks",
            "Jupyter notebook development standards, %bqsql magics, clean exploratory data analysis, plotting best practices",
            "Jupyter notebook, .ipynb, notebook analysis, exploratory data analysis, notebook visualization",
            "C:/Users/HP/.gemini/config/skills/notebook-guidance/SKILL.md",
            "Used when generating Jupyter research notebooks for equity valuation exploration"
        ],
        [
            "data-autocleaning", "Global (config/skills)", "Data Quality & ETL",
            "Automated data quality checks, schema validation, outlier handling, deduplication, imputation for pipelines",
            "Data cleaning, missing values, data quality, schema validation, deduplication",
            "C:/Users/HP/.gemini/config/skills/data-autocleaning/SKILL.md",
            "Applied to incoming market data feeds and XBRL parsed disclosures"
        ],
        [
            "discovering-gcp-data-assets", "Global (config/skills)", "Data Discovery",
            "Finds and inspects GCP datasets, BigLake catalogs, Spanner instances, and data dictionaries",
            "Discover datasets, search tables, find GCP data, BigQuery metadata, inspect schema",
            "C:/Users/HP/.gemini/config/skills/discovering-gcp-data-assets/SKILL.md",
            "Identifies external financial market repositories and enterprise data stores"
        ],
        [
            "archify", "Global (config/skills)", "Architecture & Workflows",
            "Interactive standalone HTML/SVG architecture diagrams, sequence diagrams, state machines, trace motion, export",
            "Visualize system architecture, workflow diagram, sequence diagram, Mermaid beautification, state machine",
            "C:/Users/HP/.gemini/config/skills/archify/SKILL.md",
            "Generates visual integration charts and data flow maps for the multi-agent committee"
        ],
        [
            "omniroute", "Global (config/skills)", "AI Model Routing",
            "Multi-provider AI routing, automatic fallback chains, load balancing, cost optimization across 320+ providers",
            "Route AI models, fallback provider, model load balancing, optimize token cost, OmniRoute",
            "C:/Users/HP/.gemini/config/skills/omniroute/SKILL.md",
            "Coordinates multi-model consensus across OpenAI, Anthropic, and NVIDIA NIM"
        ],
        [
            "ruflo", "Global (config/skills)", "Agent Swarm Orchestration",
            "AI agent meta-harness for multi-agent coordination, agent memory persistence, SPARC workflows, swarm execution",
            "Swarm orchestration, multi-agent coordination, agent memory, SPARC workflows",
            "C:/Users/HP/.gemini/config/skills/ruflo/SKILL.md",
            "Provides swarm collaboration mechanisms between Autonomous, Codex, and NVIDIA agents"
        ],
        [
            "gemini-api-dev", "Plugin (gemini-api)", "Google Gemini SDK",
            "Text generation, multi-turn chat, multimodal understanding, structured outputs, function calling with google-genai",
            "Gemini API, google-genai, structured output, function calling, multimodal prompts",
            "C:/Users/HP/.gemini/config/plugins/gemini-api/skills/gemini-api-dev/SKILL.md",
            "Direct interface for Gemini 2.5/3.0 flagship models in research committee"
        ],
        [
            "gemini-live-api-dev", "Plugin (gemini-api)", "Real-Time Streaming",
            "Real-time bidirectional WebSocket audio/video/text streaming, voice activity detection, extended reasoning",
            "Gemini Live, bidirectional audio, live streaming, real-time voice, live reasoning",
            "C:/Users/HP/.gemini/config/plugins/gemini-api/skills/gemini-live-api-dev/SKILL.md",
            "Enables audio/voice briefings and live earnings call audio transcript parsing"
        ],
        [
            "google-antigravity-sdk", "Plugin (antigravity)", "Autonomous Agents SDK",
            "Design, configure, and orchestrate Antigravity autonomous AI agents, sidecars, and tool bindings",
            "Antigravity SDK, configure agents, agent lifecycle, sidecars, tool definitions",
            "C:/Users/HP/.gemini/config/plugins/google-antigravity-sdk/skills/google-antigravity-sdk/SKILL.md",
            "Framework powering the primary Antigravity pair programming and committee system"
        ],
        [
            "accidental-data-loss-prevention", "Global (config/skills)", "Safety & Governance",
            "Stop-and-verify guardrails: prompts for explicit consent before irreversible deletions or modifications",
            "DROP TABLE, delete bucket, irreversible deletion, truncate, gcloud projects delete",
            "C:/Users/HP/.gemini/config/skills/accidental-data-loss-prevention/SKILL.md",
            "Protects financial reports, audit ledgers, and raw SEC datasets from accidental deletion"
        ],
        [
            "security-audit", "Global (config/skills)", "Security & Compliance",
            "Security scanning, vulnerability detection, credential exposure audit, access control validation",
            "Security scan, vulnerability check, audit credentials, secret exposure, token security",
            "C:/Users/HP/.gemini/config/skills/security-audit/SKILL.md",
            "Guarantees that no API keys (NVIDIA, OpenAI, SEC) are ever committed to git or exposed"
        ]
    ]

    for row_idx, r_data in enumerate(skills_data, start=2):
        ws_skills.row_dimensions[row_idx].height = 22
        for col_idx, val in enumerate(r_data, start=1):
            cell = ws_skills.cell(row=row_idx, column=col_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = gray_fill
            if col_idx in (1, 3):
                cell.font = bold_font

    # =========================================================================
    # SHEET 4: NVIDIA Hardware & Acceleration Suite
    # =========================================================================
    ws_nvidia = wb.create_sheet(title="NVIDIA Suite")
    ws_nvidia.views.sheetView[0].showGridLines = True

    nv_headers = [
        "Component", "Engine / Model", "Role in Research Toolkit", "Hardware / API Architecture",
        "Key Capabilities", "Access / Call Interface", "Ledger Citation Tag"
    ]
    ws_nvidia.row_dimensions[1].height = 28
    for col_idx, h in enumerate(nv_headers, start=1):
        cell = ws_nvidia.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = green_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    nv_data = [
        [
            "cuOpt Portfolio QP", "PortfolioQPOptimizer", "Variance Minimization & Asset Allocation",
            "cuOpt numerical formulation (LP/QP/MILP)", "PSD covariance validation, long-only simplex projection, dual sensitivity",
            "tools.calc.portfolio_opt.PortfolioQPOptimizer()", "QP_CALC"
        ],
        [
            "cuOpt Supply Chain VRP", "SupplyChainLogisticsOptimizer", "Distribution Logistics & Cost Sensitivity",
            "cuOpt routing formulation (CVRP / TSP)", "Fleet capacity constraints, cost per delivered unit, fuel inflation shocks (+10%, +20%)",
            "tools.calc.supply_chain_opt.SupplyChainLogisticsOptimizer()", "SUPPLY_CHAIN_OPT"
        ],
        [
            "NVIDIA NIM Reasoning LLM", "nvidia/nemotron-3-ultra-550b-a55b", "Ultra-Scale Investment Thesis Stress-Test",
            "NVIDIA API: https://integrate.api.nvidia.com/v1", "16,384 token reasoning budget, adversarial critique generation, deep reasoning",
            "NvidiaResearchAgent.run_adversarial_critique()", "NVIDIA_NIM_INFERENCE"
        ],
        [
            "NVIDIA NIM Fast LLM", "nvidia/nemotron-3.5-lightning-30b-a3b", "High-Throughput Footnote Parsing",
            "NVIDIA API: https://integrate.api.nvidia.com/v1", "Fast inference, customer concentration disclosure extraction, segment parsing",
            "NvidiaResearchAgent.extract_footnote_concentration()", "NVIDIA_NIM_INFERENCE"
        ],
        [
            "NVIDIA Multi-Key Rotation Pool", "NvidiaNimClient (tools/nvidia_client.py)", "Enterprise Quota & Failover Resilience",
            "Local environment key pool (NVIDIA_API_KEYS)", "Automatic round-robin rotation, exponential backoff, deterministic offline fallback",
            "tools.nvidia_client.NvidiaNimClient()", "NVIDIA_NIM_INFERENCE"
        ]
    ]

    for row_idx, r_data in enumerate(nv_data, start=2):
        ws_nvidia.row_dimensions[row_idx].height = 22
        for col_idx, val in enumerate(r_data, start=1):
            cell = ws_nvidia.cell(row=row_idx, column=col_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = gray_fill
            if col_idx in (1, 3):
                cell.font = bold_font

    # =========================================================================
    # SHEET 5: Integration Architecture Chart
    # =========================================================================
    ws_arch = wb.create_sheet(title="Integration Architecture")
    ws_arch.views.sheetView[0].showGridLines = True

    arch_headers = ["Layer", "Module / Component", "Role & Responsibility", "Connected Peers / Interfaces", "Data Flow / Protocol"]
    ws_arch.row_dimensions[1].height = 28
    for col_idx, h in enumerate(arch_headers, start=1):
        cell = ws_arch.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = purple_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    arch_data = [
        ["Layer 1: User / CLI", "Interactive Chat / agy CLI / run_research.py", "Initiates research requests, backtests, or watchlists", "ResearchCommittee, BacktestSandbox", "Terminal CLI flags / natural language prompts"],
        ["Layer 2: Multi-Agent Committee", "ResearchCommittee (committee.py)", "Orchestrates Analyst -> Verifier -> Skeptic pipeline", "Analyst, Verifier, Skeptic, NoteExtractor", "In-memory structured dicts + Markdown reports"],
        ["Layer 3: Primary Intelligence", "AnalystAgent & NoteExtractorAgent", "Extracts facts from SEC EDGAR (10-K, 20-F, XBRL)", "SEC EDGAR, DataLayer, DCF Engine", "HTTPS SEC API, JSON XBRL, TokenBucket rate limiter"],
        ["Layer 4: Independent Verification", "IndependentVerifier", "Re-fetches primary filings independently to audit facts", "SEC EDGAR, ProvenanceLedger", "Cryptographic HMAC check + 0.5 unit tolerance audit"],
        ["Layer 5: Adversarial Stress-Testing", "SkepticAgent & NvidiaResearchAgent", "Stress-tests margin sensitivity, customer concentration, WACC", "NVIDIA NIM API, cuOpt QP Optimizer", "OpenAI client protocol over HTTPS, JSON payloads"],
        ["Layer 6: GPU & Mathematical Optimization", "cuOpt QP, cuOpt Routing, TileGym Autotuning", "Computes optimal portfolios, CVRP logistics, MC paths", "BacktestSandbox, RStudioBridge", "NumPy, SciPy, CuTile tune-once cache pattern"],
        ["Layer 7: Econometric & Peer Bridges", "RStudioBridge & CodexBridge", "Executes native R 4.6.1 analytics and Codex peer reviews", "D:/rstudio, D:/codex, R packages", "system2 IPC pipe, JSON serialization, R scripts"],
        ["Layer 8: Audit & Governance Ledger", "ProvenanceLedger & DecisionJournal", "Immutable ledger of all citations, formulas, and decisions", "All agents and calculation tools", "HMAC-SHA256 tamper-evident .provenance.json sidecars"],
        ["Layer 9: Version Control & Storage", "Git Repository & GitHub Sync", "Branches, releases, version history (v1.0.0 -> v1.4.0)", "meetbansal3000/Finance-research-agents-tool-kit", "Git CLI, feature branches, semantic tags, zero API keys"]
    ]

    for row_idx, r_data in enumerate(arch_data, start=2):
        ws_arch.row_dimensions[row_idx].height = 22
        for col_idx, val in enumerate(r_data, start=1):
            cell = ws_arch.cell(row=row_idx, column=col_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = gray_fill
            if col_idx in (1, 2):
                cell.font = bold_font

    # =========================================================================
    # SHEET 6: Universal Ticker Coverage & Global Markets
    # =========================================================================
    ws_tickers = wb.create_sheet(title="Ticker & Market Coverage")
    ws_tickers.views.sheetView[0].showGridLines = True

    ticker_headers = [
        "Market / Asset Class", "Exchange / Region", "Ticker Suffix & Format",
        "Data Pipeline & SEC Engine", "Supported Capabilities", "Example Tickers You Can Run",
        "How to Access / Run Command"
    ]
    ws_tickers.row_dimensions[1].height = 28
    dark_blue_fill = PatternFill(start_color="1B365D", end_color="1B365D", fill_type="solid")

    for col_idx, h in enumerate(ticker_headers, start=1):
        cell = ws_tickers.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = dark_blue_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    tickers_data = [
        [
            "US Public Equities (Large, Mid, Small Cap)",
            "NYSE, NASDAQ, AMEX (United States)",
            "Bare symbol: <TICKER> (e.g. AAPL, NVDA, TSLA)",
            "SEC EDGAR XBRL (tools/filing.py CIKResolver) + yFinance + DataLayer",
            "Full primary audited 10-K / 10-Q statement extraction, analytical DCF valuation, capital returns yield, footnote concentration (>10%), verifier re-fetch",
            "AAPL, NVDA, MSFT, TSLA, AMZN, GOOGL, META, AMD, LLY, JPM, PLTR, BRK-B, COST, WMT, NFLX, DIS",
            "CLI: python run_research.py TSLA 1\nUI: Type TSLA in Streamlit\nWatchlist: Add TSLA to watchlist.txt"
        ],
        [
            "Foreign Private Issuers (ADRs / US Listed)",
            "NYSE / NASDAQ (International filers with SEC)",
            "US listing symbol: <TICKER> (e.g. TSM, ASML, NVO)",
            "SEC Form 20-F Parser (tools/filing.py) under ifrs-full taxonomy",
            "Audited IFRS balance sheet, income statement, operating cash flows, Capex, analytical DCF in USD, SEC CIK resolution",
            "TSM (Taiwan Semi), ASML (Netherlands), NVO (Novo Nordisk), BABA (Alibaba), SAP (Germany), AZN (AstraZeneca), SONY (Japan)",
            "CLI: python run_research.py TSM 1\nUI: Type TSM in Streamlit\nAPI: dl.get_fundamentals('TSM')"
        ],
        [
            "Indian Equities (National Stock Exchange)",
            "NSE (India)",
            "Ticker with .NS suffix: <SYMBOL>.NS",
            "Multi-source DataLayer + Yahoo Finance India + ESEF / Corporate Filing Engine",
            "Real-time and historical quotes in INR, consolidated P&L, balance sheet, cash flows, DCF valuation with INR currency handling",
            "TCS.NS, INFY.NS, RELIANCE.NS, HDFCBANK.NS, TATAMOTORS.NS, ICICIBANK.NS, BHARTIARTL.NS, WIPRO.NS",
            "CLI: python run_research.py TCS.NS 1\nUI: Type TCS.NS in Streamlit\nR: fetch_sec_financials('TCS.NS')"
        ],
        [
            "Indian Equities (Bombay Stock Exchange)",
            "BSE (India)",
            "Ticker / Scrip code with .BO suffix: <SYMBOL>.BO",
            "Multi-source DataLayer + yFinance + BSE feeds",
            "Quotes in INR, multi-source fallback, historical returns, backtesting and screening",
            "500325.BO (Reliance), 532540.BO (TCS), 500180.BO (HDFC Bank), 500209.BO (Infosys)",
            "CLI: python run_research.py 500325.BO 1\nWatchlist: Add to watchlist.txt"
        ],
        [
            "United Kingdom Equities",
            "London Stock Exchange (LSE, United Kingdom)",
            "Ticker with .L suffix: <SYMBOL>.L",
            "Multi-source DataLayer (yFinance + Finnhub) with GBP currency normalization",
            "Quotes in GBP/GBp, multi-currency conversion via tools/calc/fx.py, historical returns, DCF valuation",
            "SHEL.L (Shell), BP.L (BP), HSBA.L (HSBC), AZN.L (AstraZeneca), ULVR.L (Unilever), RIO.L (Rio Tinto)",
            "CLI: python run_research.py SHEL.L 1\nR: calc_dcf(...) with currency='GBP'"
        ],
        [
            "German & European Equities",
            "XETRA / Frankfurt (Germany)",
            "Ticker with .DE suffix: <SYMBOL>.DE",
            "Multi-source DataLayer with EUR currency normalization",
            "Quotes in EUR, European corporate disclosures, DCF valuation, multi-asset backtesting",
            "BMW.DE (BMW), VOW3.DE (Volkswagen), SIE.DE (Siemens), SAP.DE (SAP), ALV.DE (Allianz)",
            "CLI: python run_research.py BMW.DE 1\nQuant: BacktestSandbox(['BMW.DE', 'SIE.DE'])"
        ],
        [
            "French & Euronext Equities",
            "Euronext Paris (France)",
            "Ticker with .PA suffix: <SYMBOL>.PA",
            "Multi-source DataLayer with EUR currency normalization",
            "Quotes in EUR, luxury/industrial fundamentals, cash flow modeling, alert monitoring",
            "MC.PA (LVMH), OR.PA (L'Oréal), AIR.PA (Airbus), RMS.PA (Hermès), TTE.PA (TotalEnergies)",
            "CLI: python run_research.py MC.PA 1\nUI: Type MC.PA in Streamlit"
        ],
        [
            "Canadian Equities",
            "Toronto Stock Exchange (TSX, Canada)",
            "Ticker with .TO suffix: <SYMBOL>.TO",
            "Multi-source DataLayer with CAD currency normalization",
            "Quotes in CAD, banking & energy fundamentals, DCF valuation, factor screening",
            "SHOP.TO (Shopify), RY.TO (Royal Bank of Canada), TD.TO (Toronto-Dominion), ENB.TO (Enbridge)",
            "CLI: python run_research.py SHOP.TO 1\nWatchlist: Add to watchlist.txt"
        ],
        [
            "Japanese Equities",
            "Tokyo Stock Exchange (TSE, Japan)",
            "Numeric ticker with .T suffix: <NUM>.T",
            "Multi-source DataLayer with JPY currency normalization",
            "Quotes in JPY, historical volatility, DCF valuation, portfolio covariance estimation",
            "7203.T (Toyota), 6758.T (Sony), 9984.T (SoftBank), 6861.T (Keyence), 8035.T (Tokyo Electron)",
            "CLI: python run_research.py 7203.T 1\nQuant: cuOpt QP optimization across .T assets"
        ],
        [
            "Australian Equities",
            "Australian Securities Exchange (ASX, Australia)",
            "Ticker with .AX suffix: <SYMBOL>.AX",
            "Multi-source DataLayer with AUD currency normalization",
            "Quotes in AUD, mining/banking fundamentals, DCF valuation, dividend yield tracking",
            "BHP.AX (BHP Group), CBA.AX (Commonwealth Bank), CSL.AX (CSL Limited), FMG.AX (Fortescue)",
            "CLI: python run_research.py BHP.AX 1\nWatchlist: Add to watchlist.txt"
        ],
        [
            "Exchange Traded Funds (ETFs) & Benchmarks",
            "Global ETF Markets (US, Global)",
            "Bare symbol: SPY, QQQ, SMH, etc.",
            "BacktestSandbox + AlertMonitor + yFinance Historical Engine",
            "Benchmark comparative returns, Alpha calculation, Sharpe ratio, Max Drawdown, cuOpt QP optimal weighting",
            "SPY (S&P 500), QQQ (Nasdaq 100), SMH (Semiconductors), XLK (Tech), IWM (Russell 2000), VTI (Total US), GLD (Gold)",
            "CLI: python -m tools.backtest\nAPI: sandbox.run_optimized_portfolio_backtest(['AAPL', 'NVDA'], benchmark='QQQ')"
        ]
    ]

    for row_idx, r_data in enumerate(tickers_data, start=2):
        ws_tickers.row_dimensions[row_idx].height = 24
        for col_idx, val in enumerate(r_data, start=1):
            cell = ws_tickers.cell(row=row_idx, column=col_idx, value=val)
            cell.font = regular_font
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = gray_fill
            if col_idx in (1, 3):
                cell.font = bold_font

    # =========================================================================
    # SHEET 2B: Market Intelligence Hierarchy (23 Agents from AGENT_REGISTRY)
    # =========================================================================
    ws_mi = wb.create_sheet(title="Market Intelligence (23)")
    ws_mi.views.sheetView[0].showGridLines = True

    mi_headers = [
        "Agent ID", "Agent Name", "Tier", "Division", "Parent ID",
        "Class / Module", "Owned Data Slice (Disjoint)", "Excluded Scope",
        "Reused Modules / Filings", "Responsibility"
    ]
    ws_mi.row_dimensions[1].height = 28
    mi_fill = PatternFill(start_color="0F2C59", end_color="0F2C59", fill_type="solid")
    for col_idx, h in enumerate(mi_headers, start=1):
        cell = ws_mi.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = mi_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for row_idx, spec in enumerate(AGENT_REGISTRY, start=2):
        ws_mi.row_dimensions[row_idx].height = 28
        row_vals = [
            spec.agent_id,
            spec.name,
            spec.tier,
            spec.division,
            spec.parent_id or "(root)",
            f"{spec.class_name} ({spec.module_path})",
            ", ".join(spec.owned_inputs),
            ", ".join(spec.excluded_scope),
            ", ".join(spec.reused_modules),
            spec.responsibility,
        ]
        for col_idx, val in enumerate(row_vals, start=1):
            cell = ws_mi.cell(row=row_idx, column=col_idx, value=val)
            cell.font = bold_font if col_idx in (2, 3) else regular_font
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = gray_fill

    # Populate Executive Summary metrics dynamically from real catalog data
    mi_chief_count = sum(1 for a in AGENT_REGISTRY if a.tier == "chief")
    mi_lead_count = sum(1 for a in AGENT_REGISTRY if a.tier == "lead")
    mi_spec_count = sum(1 for a in AGENT_REGISTRY if a.tier == "specialist")
    metrics = [
        ("Market Intelligence Hierarchy Agents", len(AGENT_REGISTRY), f"{mi_chief_count} Chief, {mi_lead_count} Division Leads, {mi_spec_count} Specialists (disjoint scopes)"),
        ("Autonomous Agents & Runtime Entries", len(agents_data), "Core, Meridian desks, audit/reporting, and 4 TradingAgents runtime modules"),
        ("Cataloged Skills", len(skills_data), "NVIDIA cuOpt, data engineering, architecture, routing, and security skills"),
        ("NVIDIA Suite Components", len(nv_data), "cuOpt QP/CVRP optimizers, NIM reasoning/fast models, multi-key pool"),
        ("Connected Tool Bridges", 3, "RStudio Econometrics, OpenAI Codex CLI, GitHub Toolkit Sync"),
        ("Verification Status", "CI Enforced", "Ruff lint, hardcoded-financials AST gate, offline pytest matrix (Ubuntu & Windows)"),
    ]
    for idx, (m, val, desc) in enumerate(metrics, start=6):
        ws_summary[f"B{idx}"] = m
        ws_summary[f"B{idx}"].font = bold_font
        ws_summary[f"C{idx}"] = val
        ws_summary[f"C{idx}"].font = bold_font
        ws_summary[f"C{idx}"].alignment = Alignment(horizontal="center")
        ws_summary[f"D{idx}"] = desc
        ws_summary[f"D{idx}"].font = regular_font
        for c in ["B", "C", "D"]:
            ws_summary[f"{c}{idx}"].border = thin_border
            if idx % 2 == 0:
                ws_summary[f"{c}{idx}"].fill = gray_fill

    # Auto-adjust column widths across all sheets
    for ws in [ws_summary, ws_agents, ws_mi, ws_skills, ws_nvidia, ws_arch, ws_tickers]:
        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                val = str(cell.value or "")
                # Handle multi-line strings
                lines = val.split("\n")
                line_max = max(len(line) for line in lines) if lines else 0
                if line_max > max_len:
                    max_len = line_max
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 14), 52)

    wb.save(OUTPUT_PATH)
    print(f"Catalog successfully saved to: {OUTPUT_PATH}")

if __name__ == "__main__":
    build_catalog()

