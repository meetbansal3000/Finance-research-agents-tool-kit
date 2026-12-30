# AGENTS.md - Autonomous & OpenAI Codex Shared Directives

This document defines the architecture, data integrity standards, execution guidelines, agent roles, and tool protocols for both **Autonomous Research Agents** and **OpenAI Codex CLI** operating within the `Finance Research Agents Tool-Kit` repository.

---

## 1. Project Mission & Core Rules
This codebase is an institutional-grade autonomous equity research system designed for fundamental security analysis, financial statement extraction, mathematical optimization, and valuation monitoring.

### ⚠️ Cardinal Rule: Zero Fabrication & Non-Negotiable Provenance
1. **Never fabricate or estimate financial figures.** All balance sheet, income statement, and cash flow numbers must be sourced directly from:
   - Primary SEC EDGAR 10-K / 10-Q filings (for US filers)
   - SEC Form 20-F filings under `ifrs-full` taxonomy (for foreign private issuers like TSM, BABA, ASML)
   - Audited exchange press releases / ESEF reports (for international filers like TCS.NS)
2. **Period Integrity:** Every metric registered must carry its explicit `period_end` (e.g. `2025-09-27`), `fiscal_year` (e.g. `FY2025`), and accession number. Prior-period figures cannot be silently substituted for current periods.
3. **Immutable Provenance Ledger:** Every extracted figure, calculation, and model output must be registered in [`tools/ledger.py`](tools/ledger.py) generating a deterministic `[LEDGER_XXXX]` ID with an HMAC-SHA256 signature.
4. **Security & Credentials:** Never commit API keys (NVIDIA, OpenAI, SEC, Finnhub) to git. All credentials reside strictly in untracked local `.env`.

---

## 2. Multi-Agent Topology & Committee Structure
The system operates as an autonomous committee of specialized agents:
- **AnalystAgent (`agents/analyst.py`, `agents/analyst.md`):** Extracts primary filing facts, compiles financial statements, computes analytical DCF, reverse DCF, and capital return yields.
- **IndependentVerifier (`agents/verifier.py`, `agents/verifier.md`):** Independently re-fetches numbers through a distinct code path / document view. Reconciles facts against stated periods within 0.5 unit tolerance. Enforces 4-tier classification (`PASSED`, `IMPRECISION`, `FACTUAL_ERROR`, `UNVERIFIED`).
- **SkepticAgent (`agents/skeptic.py`, `agents/skeptic.md`):** Red-team auditor. Checks customer concentration risk, working capital divergence, cash-flow quality, inventory buildup, and WACC sensitivity.
- **NoteExtractorAgent (`agents/note_extractor.py`, `agents/note_extractor.md`):** Parses unstructured HTML footnotes (e.g. Note 19 Customer Concentration >10% revenue) using regex and textual normalization.
- **NvidiaResearchAgent (`agents/nvidia_agent.py`, `agents/nvidia_agent.md`):** High-throughput reasoning agent using NVIDIA NIM LLMs (Nemotron 550B, Llama 3.3, Mistral Large, DeepSeek R1) with multi-key pooling and offline deterministic fallbacks.
- **ResearchCommittee (`agents/committee.py`):** Orchestrator coordinating the complete committee workflow from ingestion to final audited memorandum.
- **AlertMonitor (`tools/alert_monitor.py`):** Real-time watchlist monitor for price breakout ($\pm 5\%$), SEC 8-K/10-Q disclosures, and margin shocks.
- **WeeklyBriefing (`tools/weekly_briefing.py`):** Compiles weekly institutional digests across watchlist assets and earnings updates.
- **DecisionJournal (`tools/decision_journal.py`):** Records investment committee decisions with cryptographic HMAC hash and review dates.
- **BacktestSandbox (`tools/backtest.py`):** Multi-factor screening and quantitative backtesting engine featuring cuOpt QP portfolio variance minimization vs SPY.
- **GoogleNewsScraper (`tools/google_news_scraper.py`, `.agents/skills/google-news-scraper/SKILL.md`):** Oxylabs Google News topic scraper with automatic Google News RSS fallback, ticker/catalyst extraction, VADER sentiment scoring, and AI Committee due diligence integration (news never overrides quantitative/technical gates).
- **CodexBridge (`tools/codex_bridge.py`):** Connects Autonomous Agents and OpenAI Codex CLI for cross-agent code reviews, dual verification, and automated audits.
- **RStudioBridge (`tools/r_bridge.py`, `r_studio/agent_bridge.R`):** Connects Python agents to native R 4.6.1 for Monte Carlo DCF simulations, portfolio QP, and CVRP supply chain logistics.

### 🌐 Meridian Multi-Asset Master Orchestrator Ecosystem
- **Meridian Multi-Asset Master Orchestrator (`agents/meridian_orchestrator.py`, `agents/meridian_orchestrator.md`):** Coordinates cross-asset portfolios, synthesizes desk findings, manages capital allocations, and enforces institutional risk gatekeeping.
- **Options Greek Strategist (`agents/options_greek_agent.py`, `agents/options_greek_agent.md`):** Black-Scholes-Merton 1st-order ($\Delta, \nu, \Theta, \rho$) and 2nd-order ($\Gamma, \text{Vanna}, \text{Volga}, \text{Charm}$) Greeks, IV skew, and multi-leg strategies (Straddles, Iron Condors, Collars).
- **Futures & Commodity Desk Agent (`agents/futures_commodity_agent.py`, `agents/futures_commodity_agent.md`):** Cost-of-carry theoretical pricing, contango vs. backwardation term structures, annualized roll yields, and exchange margin/leverage stress testing.
- **Fixed Income Macro Agent (`agents/fixed_income_macro_agent.py`, `agents/fixed_income_macro_agent.md`):** Sovereign yield curve inversion analysis (2Y-10Y, 3M-10Y), Macaulay/Modified duration, analytical Convexity, DV01 ($/bp), and rate shock scenarios.
- **Crypto & 24/7 Derivatives Agent (`agents/crypto_derivatives_agent.py`, `agents/crypto_derivatives_agent.md`):** Perpetual funding rates (8h carry & compound APY), cash-and-carry basis arbitrage, 24/7 liquidation cascade modeling, and margin buffer distance.
- **Cross-Asset Risk Officer (`agents/cross_asset_risk_officer.py`, `agents/cross_asset_risk_officer.md`):** Chief Risk Officer gatekeeper computing Parametric VaR (95%/99%), Expected Shortfall ($CVaR$), black-swan crisis stress simulations (2008 GFC, 2020 Covid, 2022 Fed Rate Spikes), and centralizing the master Red Flags Registry.

### 🇮🇳 Zerodha Kite CLI, Hybrid Indian Markets & AutoPortfolioManager Safety Boundaries
- **KiteCLIClient (`tools/kite_cli_client.py`, `.agents/skills/kite/SKILL.md`):** Guarded Python wrapper around Zerodha's official `kite` CLI (`--json` mode, `stdin=DEVNULL`, never calls `auth login` or `tui`, never reads/prints `config.json` or `KITE_ACCESS_TOKEN`). Dry-run by default (`--dry-run`) on every write; live `--confirm` requires kill-switch clear + triple-lock `validate_trading_mode_guard` + `"outcome": "unknown"` non-retry handling + HMAC `ProvenanceLedger` receipts.
- **HybridIndiaMarketService & KiteMarketProvider (`tools/india_market.py`, `terminal/providers/kite_feed.py`):** 24/7 Indian market layer (NSE/BSE/NFO/BFO/MCX/CDS) that uses live Kite depth/option chains when signed in and automatically falls back to `yfinance` (`.NS`/`.BO`) + offline instrument search when the daily ~06:00 IST Kite session is inactive.
- **Meridian UI, Terminal & MCP Extensions (`views/india_kite_tab.py`, `dashboard.py`, `terminal/server.py`, `terminal/static/*`, `connectors/mcp_server.py`):** Dedicated **Indian Markets & Kite** Streamlit tab, 6 read-only/dry-run MCP tools (`kite_doctor_status`, `india_market_quote`, `kite_search_instruments`, `kite_portfolio_snapshot`, `kite_option_chain`, `kite_order_dry_run`), and Meridian Terminal `US / ALPACA` vs `IN / KITE` toggle with `1`–`5` workspace shortcuts, `Ctrl+K`/`/` command palette, 5-level depth ladder, and strictly dry-run `/api/india/order-preview`.
- **US AutoPortfolioManager Isolation & Kite-Derived Safety Upgrades (`tools/auto_portfolio_manager.py`):**
  1. **Strict Market Isolation:** `_is_us_tradable_symbol()` and `_mirror_open_to_alpaca_with_meta()` explicitly reject Indian/Kite symbols (`NSE:*`, `BSE:*`, `NFO:*`, `*.NS`, `*.BO`, `^NSEI`) so US AutoPilot and Alpaca Paper never get confused or stuck on Indian tickers.
  2. **Pre-Flight Local Validation (`validate_order_preflight`):** Validates symbol boundary, positive integer quantity, finite prices, and bracket SL/TP ordering locally before touching any broker API.
  3. **Dry-Run Preview Mode (`AutoPilotConfig.dry_run_mode`):** Runs full screening, risk checks, and pre-flight validation and logs structured `DRY_RUN_PREVIEW` payloads without submitting orders.
  4. **Ambiguous-Outcome Reconciliation (`_is_ambiguous_broker_error`):** If an Alpaca bracket call fails with timeout/connection/5xx, AutoPortfolioManager re-checks `get_positions()` and `get_orders(status="open")` BEFORE falling back to a standalone market order, preventing duplicate live/paper fills.
  5. **Unified Health Check (`AutoPortfolioManager.broker_doctor()`):** Reports US Alpaca Paper health, kill-switch state, US market clock, `dry_run_mode`, and read-only India/Kite status in one redacted payload.

---

## 3. NVIDIA Optimization & Simulation Suite
Two specialized skills provide GPU-grade mathematical and algorithmic modeling:
1. **`cuopt-numerical-optimization-formulation` (`tools/calc/portfolio_opt.py`):**
   - Implements `PortfolioQPOptimizer` for Markowitz mean-variance and Global Minimum Variance portfolio allocation.
   - Enforces $Q \succeq 0$ positive semi-definiteness and extracts dual sensitivity multipliers.
2. **`cuopt-routing-api-python` (`tools/calc/supply_chain_opt.py`):**
   - Implements `SupplyChainLogisticsOptimizer` for Capacitated Vehicle Routing Problems (CVRP).
   - Computes delivery cost per unit, fleet utilization, and gross margin elasticity under fuel shocks (+10%, +20%).

---

## 4. Skill Discovery Scopes
The platform automatically discovers skills and agents across two layers:
1. **Workspace Scope:** Looks for `.agents/skills/` and `AGENTS.md` inside the currently opened workspace directory:
   - Location: `D:\AI-Workspace\finance agents for research\.agents\skills\`
   - To activate workspace scope: Open the workspace directory `D:\AI-Workspace\finance agents for research`.
2. **Global Scope:** Located in the global configuration directory:
   - Location: `C:\Users\HP\.gemini\config\skills\`
   - Both NVIDIA skills (`cuopt-numerical-optimization-formulation`, `cuopt-routing-api-python`) are duplicated here, ensuring global availability regardless of active workspace.

---

## 5. Environment & Verification Guidelines
- **Python Virtual Environment:** `.\.venv\Scripts\python.exe`
- **Testing:** Always run tests via `.\.venv\Scripts\pytest.exe`. All **89 / 89 tests must pass (100%)**.
- **Interactive UI:** Launch Streamlit dashboard via `.\.venv\Scripts\streamlit.exe run dashboard.py`.
- **Master Excel Catalog:** Generated at [`agents_and_skills_catalog.xlsx`](agents_and_skills_catalog.xlsx) via `python scripts/generate_agents_skills_catalog.py`.
- **Git Version Control:** Main branch synced with `origin/main` (Release tag: `v1.4.0`).
