# Open-Source Stock and Market Research Toolkit

A modular stock, market, and financial research environment powered by **OpenBB Platform**, **yFinance**, **Federal Reserve (FRED)**, **SEC EDGAR**, **Calculation Toolkit**, **Verifier & Provenance Ledger**, and **Model Context Protocol (MCP)** servers.

---

## ◈ Meridian Redesign Workstation

The toolkit features a next-generation **Meridian Redesign Workstation** engineered for high-conviction institutional equity research and risk management:
- **Obsidian Dark Canvas & Frosted Glass**: Built with floating glass navigation, ultra-crisp typography (`-apple-system`, `SF Pro Display`), and luminescent status accents.
- **Unified Workstations**:
  1. **Spotlight & Valuation**: Real-time crosshair price chart, interactive DCF sensitivity corridor, autonomous agent trajectories, and pre-trade thesis gate.
  2. **Financials & SEC Ledger**: Multi-year GAAP balance sheet, cash flows, operating margins, and SHA-256 cryptographic verification hashes.
  3. **Trading Desk & Fill Model**: Realistic paper execution with cubic slippage, borrow cost, exchange fees, partial fills, and live metrics (Sharpe, Max DD, Hit Rate).
  4. **Quantitative Risk & Portfolio**: NVIDIA cuOpt QP quadratic portfolio optimization, efficient frontier, and parametric VaR/CVaR.
- **Live Web Workstation**:
  - **Streamlit Enterprise Server**: Run `.\.venv\Scripts\streamlit.exe run dashboard.py` locally or deploy directly via Docker Compose / Streamlit Cloud to access all interactive modules (including **MODULE 10E: Hybrid Chart Engine & Paper Desk**) powered by real-time market feeds (`yfinance` / Alpaca IEX / multi-source fallback), **SEC EDGAR**, **ChromaDB RAG**, **Multi-Provider AI Router** (NVIDIA NIM, Gemini, OpenRouter, OpenAI), **Calculation Toolkit**, **Supabase PostgreSQL**, and **Verifier & Provenance Ledger**.
  - **Default Safety Posture**: `TRADING_MODE=paper` and `LIVE_TRADING_ENABLED=false` are enforced as the default configuration across the UI, strategy engine, and risk daemon.

---

## 🚀 Quickstart Commands

```powershell
# 1. Launch the Meridian Streamlit Workstation
.\.venv\Scripts\streamlit.exe run dashboard.py

# 2. Launch the Meridian V3 Pure HTML5 Live Terminal (runs alongside Streamlit on port 8080)
.\.venv\Scripts\python.exe -m uvicorn terminal.server:app --host 127.0.0.1 --port 8080

# 3. Run the decoupled Fast Risk & Chart Strategy Daemon (background paper monitor)
.\.venv\Scripts\python.exe scripts/fast_risk_daemon.py

# 4. Run Ruff linter
.\.venv\Scripts\ruff.exe check .

# 5. Run offline test suite (excludes live network tests)
.\.venv\Scripts\python.exe -m pytest -m "not live" --tb=short -ra

# 6. Run UI + Risk Daemon together via Docker Compose
docker compose up --build
```

---

## ⚠️ Scope, Limitations, and Grounding

To be explicit about the true capabilities and operational boundaries of this toolkit:
1. **US SEC Filers Only for Direct XBRL**: Automated XBRL fact extraction and CIK resolution currently support US SEC filers only. Non-US filers (such as Indian BSE/NSE companies like TCS, European or UK filers) cannot use SEC EDGAR XBRL endpoints and require the dedicated audited corporate filing extractor (`tools/filing.py`) or direct document ingestion.
2. **Free Source Rate Limits**: Free external data sources operate under strict rate limits (SEC EDGAR max 10 req/sec; yfinance ~2,000 req/hr; Finnhub 60 req/min; FMP 5 req/min and 250 req/day; Alpha Vantage 5 req/min and 25 req/day). Local disk caching with TTL is active to conserve quotas, but requests are bounded by provider allowances.
3. **Verifier Flaw Detection Scope**: The Verifier catches the specific listed flaw types:
   - Missing ledger citations on quantitative figures under default-deny.
   - Cryptographic HMAC ledger tampering.
   - Values outside stated-precision half-unit tolerance boundaries.
   - Metric type contradictions (e.g., claiming a percentage on a base currency level).
   - Period and quarter mismatches (including planted prior-year figures).
   - Currency / unit labeling mismatches.
   - Adversarial prompt injection attempts aimed at manipulating verification rules.
   The Verifier does *not* catch all possible real-world errors outside these structural checks.
4. **No Silent Replacements**: Fallback data sources never silently replace SEC data; each figure carries an explicit provider source tag in the Provenance Ledger.

---

## 📁 Clean Project Structure

```
D:\AI-Workspace\finance agents for research\
├── .agents\
│   ├── rules\
│   │   └── research_rules.md  # Standing research rules & calculation enforcement
│   └── mcp_config.json        # Workspace-level MCP configuration
├── .env                       # Environment variables (SEC User Agent, UTF-8) - NOT committed
├── .env.example               # Template environment configuration
├── .gitignore                 # Git ignore file
├── docker-compose.yml         # Multi-container UI + fast_risk_daemon stack
├── Dockerfile                 # Container image definition
├── pytest.ini                 # Pytest configuration
├── requirements.txt           # Pinned Python dependency lockfile
├── research_playbook_v2.md    # Master research workflows and standing rules
├── watchlist.txt              # Active research coverage watchlist
├── dashboard.py               # Meridian Streamlit Enterprise Workstation & Financial Copilot
├── agents_and_skills_catalog.xlsx # Master catalog of agents, skills, tools, and integrations
├── config\
│   └── chart_desk_config.json # Hybrid Chart Desk timeframes, presets, and Auto-Paper toggles
├── data\
│   └── storage.py             # Unified Supabase PostgreSQL + local SQLite fallback backend
├── supabase\
│   └── schema.sql             # 7-table multi-tenant PostgreSQL schema + RLS + service_role grants
├── agents\
│   ├── analyst.md             # Analyst agent specification & playbook workflow rules
│   ├── analyst.py             # Analyst agent execution & error correction engine
│   ├── verifier.md            # Verifier agent specification & audit rules
│   ├── verifier.py            # Automated verification & re-fetch engine
│   ├── skeptic.md             # Skeptic agent specification & thesis destruction rules
│   ├── skeptic.py             # Skeptic agent stress-testing engine
│   ├── cross_asset_risk_officer.py # Cross-asset VaR & committee risk officer
│   ├── runtime.py             # Bounded agent caps, graceful wrap-up & DATA_NOT_INSTRUCTIONS
│   └── market_intelligence\   # 23-agent hierarchy (1 Chief -> 5 Leads -> 17 Specialists)
│       ├── schemas.py         # Pydantic v2 contracts & AGENT_REGISTRY (disjoint scopes)
│       ├── sources.py         # Fetch-once memoized SourceHub + SEC links + Polymarket
│       ├── chief.py           # ChiefMarketIntelligenceOfficer & verification loop
│       ├── news_division.py   # Div 1: Market News Research (1 Lead + 5 Specialists)
│       ├── equity_division.py # Div 2: Equity Research (1 Lead + 3 Specialists)
│       ├── industry_geopolitics_division.py # Div 3: Industry & Geo (1 Lead + 2 Specialists)
│       ├── market_activity_division.py      # Div 4: Activity & Ownership (1 Lead + 4 Specialists)
│       └── review_division.py # Div 5: Hard-Firewall Review (1 Lead + 3 Specialists)
├── connectors\
│   └── mcp_server.py          # JSON-RPC 2.0 / MCP Server exposing 12 research & quant tools
├── library\                   # Document store directory
│   ├── filings\               # Ingested regulatory filings (10-K, 10-Q, 20-F)
│   ├── transcripts\           # Earnings call transcripts
│   └── notes\                 # Analyst and research notes
├── alerts\                    # Automated event and filing alert monitor files
├── journal\                   # Investment decision journal and review files
├── backtests\                 # Quantitative screening and backtesting sandbox
├── reports\                   # Saved verified research reports & sidecar audits
│   └── TICKER_YYYY-MM-DD\     # Automated pipeline dossier outputs
├── run_research.py            # Upgrade 4: End-to-end autonomous research orchestrator
├── scripts\                   # Utility, daemon, and catalog generation scripts
│   ├── fast_risk_daemon.py    # Background Auto-Pilot & risk monitoring daemon
│   ├── generate_agents_skills_catalog.py # Generates agents_and_skills_catalog.xlsx
│   └── test_queries.py
├── tools\
│   ├── ledger.py              # Immutable Provenance Ledger system with SHA-256 integrity
│   ├── filing.py              # Audited filing extractor (SEC 10-K, NSE/BSE)
│   ├── knowledge.py           # Upgrade 5: Chroma-powered local knowledge base engine
│   ├── data_layer.py          # Upgrade 6: Multi-source fallback data layer & disk cache
│   ├── quant_ai_builder.py    # AI-driven portfolio construction & conviction view builder
│   ├── quant_lab_ui.py        # Modular Streamlit UI for Quant Lab
│   ├── auto_portfolio_manager.py # Low-latency Auto-Pilot & live chart signal monitor
│   ├── alpaca_committee_investor.py # 6-gate committee-gated Alpaca Paper investor
│   ├── chart_engine.py        # MODULE 10E: Programmatic TA, p10-p90 cones & Vision-LLM review
│   ├── chart_strategy_engine.py # Regime-adaptive strategies & paper risk guardrails
│   ├── llm_router.py          # Multi-provider AI failover router (NIM/Gemini/OpenRouter/OpenAI)
│   ├── market_data_feed.py    # US equity/ETF bars & 3-min RTH data-freshness gate
│   ├── day_trader_skill.py    # Zero-modification bridge to day-trader-skill
│   ├── risk_sentry.py         # Continuous autonomous Portfolio Risk Sentry
│   ├── turn_scope.py          # Turn-scoped single-flight dedup & data-call Semaphore
│   ├── decision_settlement.py # T+5/T+20 SPY settlement & PIT-safe lesson memory
│   ├── interactive_workflow_3d.py # Three.js 3D AI Agent Bot org chart (23 bots)
│   └── calc\                  # Tested deterministic financial calculation toolkit
│       ├── __init__.py
│       ├── metrics.py         # YoY, CAGR, Margins, ROIC, ROE, FCF, Net Debt/EBITDA, EV
│       ├── dcf.py             # Customizable DCF & Reverse DCF (implied growth)
│       ├── fx.py              # Timestamped multi-currency conversion with quote dates
│       ├── markowitz_opt.py   # Markowitz Efficient Frontier & Ledoit-Wolf shrinkage engine
│       └── ma_crossover.py    # Strict no-lookahead 50/200 MA Crossover backtest engine
├── views\                     # Modular Streamlit workstation tabs
│   ├── auto_portfolio_tab.py  # Integrated Live Auto-Pilot & Invested Chart Monitor tab
│   └── chart_desk_tab.py      # MODULE 10E: TradingView Lightweight Charts v5 + Plotly Desk
└── tests\
    ├── test_calc.py           # Unit test suite for calculation tools
    ├── test_verifier.py       # Unit test suite for Verifier agent & ledger
    ├── test_verifier_comprehensive.py # Re-fetch, SHA-256 tamper, rounding, and 8+ flawed sentences
    ├── test_skeptic.py        # Unit test suite for Skeptic agent stress testing
    ├── test_pipeline.py       # Integration tests for run_research.py & correction round
    ├── test_knowledge.py      # Test suite for local knowledge base & evaluation queries
    ├── test_data_layer.py     # Test suite for multi-source fallback & disk caching
    ├── test_quant_lab.py      # Unit test suite for Markowitz, MA Crossover & AI Builder
    ├── test_auto_portfolio_manager.py # Unit test suite for Auto-Pilot manager
    ├── test_alpaca_committee_investor.py # Unit test suite for 6-gate Alpaca Committee
    ├── test_day_trader_skill.py # Unit test suite for Day Trader Skill bridge
    └── test_risk_sentry.py    # Unit test suite for Portfolio Risk Sentry
```

---

## 🔍 Verifier Agent & Provenance Ledger (`/agents/verifier.py`)

Every financial figure and calculation is tracked in an immutable **Provenance Ledger** (`.provenance.json`) secured with true HMAC-SHA256 integrity signatures:

1. **Cryptographic HMAC Ledger Integrity**: Tool wrappers sign every ledger record with HMAC-SHA256 using `LEDGER_HMAC_KEY` from `.env`. **Plainly stated: this HMAC signature catches accidental or sloppy edits; the live re-fetch check is the real protection.**
2. **Independent Re-Fetch**: The verifier independently re-fetches primary SEC XBRL filings (filtering by form type `10-K` and exact period end date, e.g., `2025-09-27`) or yFinance quotes. Discrepancies between the live source and the ledger fail immediately as `SOURCE_REFETCH_DISCREPANCY`.
3. **Stated-Precision Half-Unit Rounding Tolerance**:
   - Tolerance dynamically depends on the number of decimal digits shown: $\Delta = 0.5 \times 10^{-d} \times \text{Scale}$.
   - `$416.2B` ($d=1, \text{scale}=10^9$) allows $\pm \$0.05\text{B}$ ($\pm \$50\text{M}$).
   - `46.91%` ($d=2, \text{scale}=1.0$) allows $\pm 0.005\%$ ($\pm 0.5\text{ bps}$).
   - Integer `12,715` ($d=0, \text{scale}=1.0$) allows $\pm 0.5$.
4. **Default-Deny Claim Detection**: Every sentence and table row must carry:
   - A valid ledger citation `[LEDGER_XXXX]`, OR
   - An `[ANALYSIS]` tag (deductive reasoning from verified data), OR
   - An `[UNVERIFIED: model memory]` tag (qualitative historical memory).
   - Any untagged figure, untracked cell, spelled-out word number (`six percent`, `93.7 billion dollars`), or malformed citation (`[ledger_0001]`) fails.
5. **Audit Reports**: Produces a companion audit file (`<REPORT>.audit.md`) with:
   - `### ✅ 1. Confirmed Claims`
   - `### ❌ 2. Wrong / Discrepant Figures`
   - `### ⚠️ 3. Unverifiable / Failed Claims`

---

## 🥊 Skeptic Agent (`/agents/skeptic.py`)

The **Skeptic Agent** acts as an adversarial red-team auditor designed to stress-test investment theses against DCF sensitivity models and empirical SEC filing evidence:

1. **Dynamic Thesis Extraction**: Automatically extracts stated growth rates, operating margins, and discount rates from thesis reports.
2. **Adversarial Stress Testing**:
   - Implied 5-year FCF CAGR via Reverse DCF.
   - `-200 bps` structural operating margin compression haircut.
   - `+100 bps` increase in discount rate / cost of capital (WACC).
3. **Empirical Filing Evidence**:
   - Working Capital Divergence: Receivables YoY vs Revenue YoY ($\Delta > 5.0\text{ pp}$ flags collection friction / DSO expansion) and Inventory YoY vs Revenue YoY.
   - Customer Concentration: Flags if single customer accounts for $> 10\%$ revenue.
   - Refinancing Risk: Short-term debt due in 12 months vs Cash & Equivalents ($> 50\%$ flags rollover risk).
4. **Quantitative Definition of "No Strong Counter-Evidence Found"**:
   A thesis qualifies for `"No strong counter-evidence found."` if and only if ALL criteria pass:
   - Implied 5Y FCF CAGR $\le \text{Historical 3Y FCF CAGR} + 2.0\text{ percentage points}$.
   - Valuation drop under $-200\text{ bps}$ margin shock is $\le 15\%$.
   - Valuation drop under $+100\text{ bps}$ WACC shock is $\le 15\%$.
   - Working capital divergence $\le 5.0\text{ pp}$.
   - Short-term debt due within 12 months $\le 50\%$ of liquid cash.
   - Max customer concentration $\le 10\%$.
   - Zero unaddressed empirical filing headwinds.

---

## ⚡ Pipeline Orchestrator (`run_research.py`)

Upgrade 4 introduces the end-to-end autonomous research orchestrator that coordinates four stages:
$$\text{Analyst Agent} \longrightarrow \text{Verifier Agent (Audit \& Live Re-Fetch)} \longrightarrow [\text{Correction Round 1}] \longrightarrow \text{Skeptic Agent} \longrightarrow \text{Synthesized Dossier}$$

### How to Run:
```powershell
# Run Workflow 1 for US stock (Apple):
.\.venv\Scripts\python.exe run_research.py AAPL 1

# Run Workflow 1 for Non-US stock (Tata Consultancy Services, India):
.\.venv\Scripts\python.exe run_research.py TCS.NS 1
```

### Pipeline Execution Lifecycle:
1. **Analyst Agent (`agents/analyst.py`)**:
   - Executes the requested playbook workflow (e.g. Workflow 1: Single-stock deep dive).
   - Ingests audited regulatory filings (`tools/filing.py`, SEC EDGAR XBRL facts, NSE/BSE press releases) and live market quotes.
   - Computes all margins, growth rates, cash conversion, DCF, and reverse DCF implied growth via `tools/calc/`.
   - Records every metric and calculation into the cryptographic HMAC-signed `ProvenanceLedger`.
   - Tags qualitative claims with `[UNVERIFIED: model memory]` and analytical deductions with `[ANALYSIS]`.
2. **Verifier Agent & Correction Round (`agents/verifier.py`)**:
   - Audits the analyst draft under strict default-deny parsing.
   - Cross-checks figures against the ledger, tolerance limits, and independent live source re-fetch.
   - **Automated Correction Round**: If `total_wrong > 0`, the orchestrator immediately routes the discrepancy list back to the Analyst Agent for **one correction round**, repairing the figures before re-auditing.
3. **Skeptic Agent (`agents/skeptic.py`)**:
   - Executes adversarial stress-testing (Reverse DCF hurdle, -200 bps margin shock, +100 bps WACC shock, working capital divergence, liquidity buffer).
   - Generates the $3 \times 3$ valuation sensitivity matrix (Growth $\times$ WACC) and adversarial checklist.
4. **Final Synthesized Dossier (`/reports/TICKER_YYYY-MM-DD/final_report.md`)**:
   - **Top Section**: Verification results (Status, Confirmed figures, Wrong figures, Unverified flags, what could not be checked, headline reconciliations).
   - **Middle Section**: Analyst research report (Business overview, audited financial statements table with ledger citations, quality and valuation metrics).
   - **End Section**: Skeptic adversarial review (Thesis verdict, assumptions stress tests, sensitivity grid, bear case).

---

## 🧠 23-Agent Market Intelligence Hierarchy (`agents/market_intelligence/`)

Alongside all **14 preserved core & Meridian agent modules** in `agents/`, the repository now includes a unified **23-agent Market Intelligence hierarchy** (`1 Chief -> 5 Division Leads -> 17 Specialists`) coordinated by `ChiefMarketIntelligenceOfficer`, plus a live **Interactive 3D Pipeline Map** tab (`tools/interactive_workflow_3d.py`, `views/quant_portfolio_views.py`) rendering all 23 agents as color-coded Three.js 3D AI Agent Bots.

### Organization & Disjoint Scopes
Every specialist owns a pairwise-disjoint `owned_inputs` data slice (enforced by `verify_disjoint_scopes()` in `agents/market_intelligence/schemas.py`) so no two agents read or analyze the same data twice:

- **Tier 1 — Executive Orchestrator (1):**
  - **Chief Market Intelligence Officer** (`ChiefMarketIntelligenceOfficer`, `chief.py`) — dispatches Divisions 1–4 in parallel, freezes dossiers, gates verdicts through Division 5, runs a **bounded verification loop** (`max_verification_rounds=1`) re-running only flagged divisions, and verifies HMAC-SHA256 ledger integrity.
- **Division 1 — Market News Research Lead** (`news_division.py`, 1 Lead + 5 Specialists):
  - Research Analyst (`news_event_timeline`), Sentiment Analyst (`dual_lens_sentiment`), Stock Movement Analyst (`price_return_benchmark`), News Credibility Analyst (`news_source_credibility`), Market Impact Analyst (`catalyst_materiality`).
- **Division 2 — Equity Research Lead** (`equity_division.py`, 1 Lead + 3 Specialists):
  - Fundamental Research Analyst (`financial_statements_valuation`), Financial Forensics Analyst (`accounting_forensics_footnotes`), Pre-Earnings Intelligence Analyst (`earnings_calendar_implied_move`).
- **Division 3 — Head of Industry & Geopolitical Research** (`industry_geopolitics_division.py`, 1 Lead + 2 Specialists):
  - Industry Research Analyst (`peer_multiples_supply_chain`), Geopolitical Risk Analyst (`macro_tariffs_geopolitics`, including advisory Polymarket event odds).
- **Division 4 — Head of Market Activity & Ownership Research** (`market_activity_division.py`, 1 Lead + 4 Specialists):
  - Market Volume Intelligence Analyst (`volume_liquidity_flow`), Insider Activity Analyst (`insider_form4_trades`), Fund Holdings Research Analyst (`institutional_fund_holdings`), Short-Seller Research Analyst (`short_interest_activist_reports`).
- **Division 5 — Independent Research Review Lead** (`review_division.py`, 1 Lead + 3 Specialists — **Read-Only Hard Firewall**):
  - Bull Case Analyst (`bull_thesis_synthesis`), Bear Case Analyst (`bear_thesis_stress_test` via `SkepticAgent`), Research Validation Analyst (`provenance_validation_audit` via `ReportVerifier` + `ProvenanceLedger`). Division 5 accepts **only** `ledger: ProvenanceLedger` and never accesses `MarketIntelligenceSourceHub`.

### Fetch-Once Source Hub & Official SEC Links
- `MarketIntelligenceSourceHub` (`agents/market_intelligence/sources.py`) memoizes upstream feeds per run with `get_fetch_stats()` deduplication telemetry, transient-failure eviction on retries, and zero-network CIK-anchored SEC EDGAR filing links (`get_sec_filing_links()` for `10-K`, `10-Q`, `Form 4`, `13F`, `companyfacts`, and `submissions`).

### 5 TradingAgents Runtime Upgrades (Adopted Across New & Existing Agents)
1. **`TurnScope` & Bounded Agent Runtime (`tools/turn_scope.py`, `agents/runtime.py`)**: Single-flight in-flight request coalescing (`once_per_turn`), shared data-call `Semaphore`, per-division & turn wall-clock timeouts with graceful wrap-up, and `DATA_NOT_INSTRUCTIONS` prompt-injection isolation.
2. **Zero-Copy Ledger Reference Bus (`tools/ledger.py`, `connectors/mcp_server.py`)**: Stores optional structured `payload` + `input_refs` lineage and supports `resolve_ledger_refs({"ref": "LEDGER_XXXX", "path": "..."})` without altering HMAC `compute_entry_hash()` signatures.
3. **Closed-Loop T+5/T+20 Settlement & PIT-Safe Lessons (`tools/decision_settlement.py`, `tools/journal.py`)**: Automated T+5/T+20 settlement vs. `SPY` with strict `resolved_date <= as_of_date` filtering injected read-only into `ChiefMarketIntelligenceOfficer`.
4. **Read-Only Polymarket Advisory Odds (`terminal/providers/polymarket_provider.py`, `agents/fixed_income_macro_agent.py`)**: Zero-key public macro/event probabilities anchored with `source_tag="POLYMARKET_PUBLIC"` (strictly advisory; never overrides quantitative or risk-veto gates).
5. **Approve-Before-Run `--plan` & Typed `--json` `AgentEvent` Stream (`run_research.py`)**: Lazy-loaded dry-run planning and NDJSON event streaming for both legacy and 23-agent intelligence modes.

### Intelligence Mode CLI Examples
```powershell
# Run the full 23-agent Market Intelligence brief
.\.venv\Scripts\python.exe run_research.py NVDA --mode intelligence

# Dry-run execution plan (lists all 23 agents, disjoint slices & budgets; zero network/LLM calls)
.\.venv\Scripts\python.exe run_research.py NVDA --mode intelligence --plan

# Offline run emitting typed AgentEvent NDJSON stream
.\.venv\Scripts\python.exe run_research.py NVDA --mode intelligence --offline --json
```

### Interactive 3D Pipeline Map Tab
Open the **Interactive 3D Pipeline Map** tab in `dashboard.py` (`views/quant_portfolio_views.py`) to inspect all **23 AI agent bots** dynamically built from `AGENT_REGISTRY` (platinum octagon Chief, crimson/blue spheres, orange cloud blobs, emerald squircles, and silver wedges behind a dashed `HARD FIREWALL`), complete with Front Org / 3D Orbit views, 4-phase live flow simulation, click-to-inspect contracts, and responsive viewport framing.

---

## 📚 Local Knowledge Base (`tools/knowledge.py`)

Upgrade 5 provides a local, free, persistent vector knowledge base powered by **ChromaDB** (`library/chroma_db/`).
It allows research agents to search primary corporate filings, earnings call transcripts, and analyst notes with full metadata preservation and citation tracing.

### Ingestion Commands:
```powershell
# Ingest all files dropped into /library/filings/, /library/transcripts/, and /library/notes/:
.\.venv\Scripts\python.exe tools/knowledge.py ingest-all

# Ingest a specific 10-K or filing:
.\.venv\Scripts\python.exe tools/knowledge.py ingest library/filings/AAPL_10K_FY2025.htm --type filing --ticker AAPL

# Check knowledge base status:
.\.venv\Scripts\python.exe tools/knowledge.py status
```

### Citation-Backed Search:
```powershell
# Search for specific queries with ticker filtering:
.\.venv\Scripts\python.exe tools/knowledge.py search "net sales breakdown Products and Services" --ticker AAPL --top-k 3
```

All results return formatted citations:
`[Citation: <ticker> | <document_type> | <filename> | <page_or_section> | Date: <date> | Source: <source_url>]`

### Standing Rule 12 (Knowledge Base Priority):
> **Rule 12**: Always check the local knowledge base (`/tools/knowledge.py`) before searching the web. Prefer ingested primary filings, transcripts, and verified notes.

---

## 🌐 Multi-Source Data Layer with Fallback & Caching (`tools/data_layer.py`)

Upgrade 6 provides an abstracted data access layer with multi-tier cascading fallback and disk caching:
$$\text{Local Cache (TTL)} \longrightarrow \text{Primary (SEC EDGAR / yfinance)} \longrightarrow \text{Backup 1 (Finnhub)} \longrightarrow \text{Backup 2 (FMP)} \longrightarrow \text{Backup 3 (Alpha Vantage)}$$

### Usage Commands:
```powershell
# Fetch quote with automatic fallback & provenance recording:
.\.venv\Scripts\python.exe tools/data_layer.py quote AAPL

# Fetch macroeconomic series with fallback (FRED / Treasury Yield proxies):
.\.venv\Scripts\python.exe tools/data_layer.py macro DGS10

# Display live free-tier limits:
.\.venv\Scripts\python.exe tools/data_layer.py limits

# Display regional market coverage and data gaps:
.\.venv\Scripts\python.exe tools/data_layer.py coverage
```

### Free-Tier API Limits & Strategy:
- **FRED**: 120 req/min, unlimited daily (Macro benchmark).
- **FMP**: 5 req/min, 250 req/day (5-year financials).
- **Finnhub**: 60 req/min (Real-time quotes & metrics).
- **Alpha Vantage**: 5 req/min, 25 req/day (Strict limit; caching mandatory).
- **yfinance**: ~2,000 req/hour (Primary zero-key global quotes).
- **SEC EDGAR**: 10 req/sec, unlimited daily (Primary audited US facts).

---

## 🧮 Calculation Toolkit (`/tools/calc/`)

Agents never perform mental or rough arithmetic. All metrics are computed using deterministic functions:

| Function | Module | Description | Formula / Output |
| :--- | :--- | :--- | :--- |
| `yoy_growth` | `tools.calc.metrics` | Year-over-Year Growth | `((curr - prior) / abs(prior)) * 100` |
| `cagr` | `tools.calc.metrics` | Compound Annual Growth Rate | `((end / start) ** (1/n) - 1) * 100` |
| `margin` | `tools.calc.metrics` | Gross, Operating, Net Margins | `(numerator / revenue) * 100` |
| `roic` | `tools.calc.metrics` | Return on Invested Capital | `(NOPAT / Invested Capital) * 100` |
| `roe` | `tools.calc.metrics` | Return on Equity | `(Net Income / Equity) * 100` |
| `free_cash_flow` | `tools.calc.metrics` | Free Cash Flow | `CFO - CapEx` |
| `fcf_yield` | `tools.calc.metrics` | FCF Yield | `(FCF / Market Cap) * 100` |
| `net_debt_to_ebitda`| `tools.calc.metrics` | Leverage Ratio | `(Total Debt - Cash) / EBITDA` |
| `interest_coverage`| `tools.calc.metrics` | Interest Coverage | `EBIT / abs(Interest Expense)` |
| `cash_conversion` | `tools.calc.metrics` | Cash Conversion | `(CFO / Net Income) * 100` |
| `enterprise_value` | `tools.calc.metrics` | Enterprise Value | `Market Cap + Debt - Cash` |
| `ev_multiples` | `tools.calc.metrics` | EV/EBITDA, EV/Sales, EV/EBIT| `EV / Financial Metric` |
| `dcf` | `tools.calc.dcf` | Discounted Cash Flow Valuation| Full explicit + terminal value model |
| `reverse_dcf` | `tools.calc.dcf` | Implied Growth Rate Solver | Bisection solver for implied FCF CAGR|
| `convert_currency` | `tools.calc.fx` | FX Rate Conversion with Date | Spot / Historical rates via Yahoo Finance |

### Running Unit Tests:
```powershell
.\.venv\Scripts\pytest.exe tests/ -v
```

---

## 🚨 Regulatory Filing & Market Event Alerts Monitor (`/tools/alerts.py`)

Upgrade 7 monitors covered securities in `watchlist.txt` for:
- New SEC EDGAR filings (Forms 10-K, 10-Q, 8-K, Form 4) with accession tracking.
- Market price shocks exceeding $\pm 3\%$ daily move.
- Persists state in `/alerts/alerts_state.json` and emits markdown digests in `/alerts/alerts_YYYY-MM-DD.md`.

```powershell
.\.venv\Scripts\python.exe tools/alerts.py
```

---

## 📅 Scheduled Weekly Watchlist Briefing (`/tools/briefing.py`)

Upgrade 8 implements **Workflow 10** from `research_playbook_v2.md`:
- Multi-timeframe performance (1W, 1M, YTD) in local currency across US, UK, and Indian listings.
- Macroeconomic barometer (10Y US Treasury Yield, Brent Crude Oil, USD/INR FX).
- Automated thesis contradiction checks against `watchlist.txt`.
- Emits markdown dossiers in `/reports/briefing_YYYY-MM-DD.md`.

```powershell
.\.venv\Scripts\python.exe tools/briefing.py
```

---

## 📓 Investment Decision Journal & Portfolio Review (`/tools/journal.py`)

Upgrade 9 enforces institutional investment discipline:
- Tracks entry prices, target prices, downside stop-losses, core thesis, and invalidation catalysts in `/journal/journal.csv`.
- Generates individual decision post-mortems in `/journal/entries/`.
- Renders comprehensive portfolio decision review summaries in `/journal/portfolio_review.md`.

```powershell
.\.venv\Scripts\python.exe tools/journal.py
```

---

## 🧪 Quantitative Screening & Backtesting Sandbox (`/tools/backtest.py`)

Upgrade 10 implements **Workflow 9** (Fundamental Screener) and historical portfolio simulation:
- Multi-factor fundamental filter: Operating Margin $\ge 20\%$, Net Debt/Equity $\le 1.5$, FCF Yield $\ge 2.0\%$.
- Equal-weighted portfolio backtesting vs benchmark (SPY).
- Computes Sharpe ratio, Annualized Volatility, Maximum Drawdown, and Alpha.
- Emits simulation reports in `/backtests/backtest_YYYY-MM-DD.md`.

```powershell
.\.venv\Scripts\python.exe tools/backtest.py
```

---

## 📈 Quant Lab (`/tools/calc/` & `/tools/quant_lab_ui.py`)

The **Quant Lab** provides deterministic portfolio optimization, systematic trend-following backtesting, and AI-assisted portfolio construction both in the Streamlit workstation (`tools/quant_lab_ui.py`) and via programmatic/MCP interfaces:

1. **Markowitz Efficient Frontier (`tools/calc/markowitz_opt.py`)**:
   - Implements `ledoit_wolf_covariance` (Ledoit & Wolf 2004 analytical shrinkage toward a scaled identity target) alongside sample covariance estimation.
   - `run_markowitz_optimization` computes bounded-simplex vectorized Monte Carlo simulations, analytical SLSQP efficient frontier points, minimum-volatility and maximum-Sharpe portfolios, and optional Black-Litterman-style agent conviction view blending.
2. **50/200 MA Crossover Backtest (`tools/calc/ma_crossover.py`)**:
   - `run_ma_crossover_backtest` enforces strict `t-1 -> t` signal execution (zero look-ahead bias), post-warmup trimming, warmup-aligned Buy-and-Hold benchmarking, and exact multiplicative transaction costs (`cost_bps_per_side`).
   - Computes institutional telemetry: Total Return, CAGR, Annualized Volatility, Sharpe, Sortino, Calmar, Max Drawdown & Duration, Win Rate, Profit Factor, and Market Exposure.
3. **AI Portfolio Builder (`tools/quant_ai_builder.py`)**:
   - `generate_ai_conviction_views` blends annualized drift, 50/200 MA crossover regime signals (Golden Cross / Death Cross), and 60-day momentum tilts.
   - `ai_construct_portfolio` bridges Markowitz optimization, `PortfolioRiskSentry` pre-trade auditing, and optional `PaperTradingEngine` order execution across curated baskets (`SUGGESTED_BASKETS`) and `POPULAR_COMPANIES`.
4. **Modular Quant Lab UI (`tools/quant_lab_ui.py`)**:
   - `render_quant_lab` delivers a two-tab Streamlit interface (**Markowitz Efficient Frontier & AI Builder** and **50/200 MA Crossover Backtest**) with interactive Plotly visualizations.

---

## 🤖 Financial Copilot, Auto-Pilot, Alpaca Committee & Risk Sentry

### 1. Financial Copilot (`dashboard.py`)
- Interactive conversational research module inside `dashboard.py` backed by **NVIDIA NIM** and **Vercel Gateway** models with zero-hallucination tool execution (live quotes, financial metrics, Markowitz portfolio construction, and MA crossover backtesting).

### 2. Auto-Pilot & Live Chart Monitor (`tools/auto_portfolio_manager.py`, `views/auto_portfolio_tab.py`)
- Low-latency automated portfolio manager and background daemon (`scripts/fast_risk_daemon.py`):
  - Batched multi-ticker OHLCV fetching with short TTL memory caching.
  - Technical chart monitoring per invested position (EMA 9/21, Bollinger Bands, RSI-14, MACD, ATR, VWAP, Support/Resistance, and High-Water Mark trailing stops).
  - Potential gain/loss evaluation (Hard Stop, Trailing Profit Lock, Overbought Exit, Take-Profit Target, Options Theta Cliff, and Chart Breakdown Alerts) plus batched `AlgoOpportunityScanner` deployment.

### 3. Alpaca Committee Investor (`tools/alpaca_committee_investor.py`)
- Institutional **6-gate** workflow before dispatching integer-share bracket orders (TP/SL) to Alpaca Paper (`https://paper-api.alpaca.markets`):
  1. **Audited Research Dossier Gate**: Verifies `PASS` / `PASS WITH FLAGS` status, positive DCF, Margin of Safety, and Skeptic verdict.
  2. **ConvictionPipeline / WatchlistScreener Gate**: Enforces minimum conviction score and constructive stance.
  3. **cuOpt `PortfolioQPOptimizer`**: Computes PSD-validated Markowitz / GMV weights with concentration caps and cash reserve.
  4. **`CrossAssetRiskOfficer` Gate**: Requires 1-Day 99% Parametric VaR `< 4.0%` and zero `CRITICAL` risk flags.
  5. **`ProvenanceLedger` Receipt**: Records deterministic `[LEDGER_XXXX]` HMAC-SHA256 audit trails across every gate and order.
  6. **`AlpacaBrokerClient` Bracket Orders**: Cancels un-audited/rejected open orders and submits TP/SL bracket orders.

### 4. Day Trader Skill (`tools/day_trader_skill.py`)
- `DayTraderSkillBridge` provides a zero-modification integration bridge to `day-trader-skill` (`trader-entry/entry.py`, `trader-budget/size.py`, `trader-risk/check.py`, and its 11-module `SKILL.md` discipline), feeding intraday ORB/level entry timing, risk-per-trade share sizing, and hard `PASS/BLOCK` risk gates into Auto-Pilot and Alpaca Committee.

### 5. Portfolio Risk Sentry (`tools/risk_sentry.py`)
- `PortfolioRiskSentry` performs continuous autonomous risk surveillance over the live paper portfolio:
  - Marks open positions to market using live quotes and audits `PaperTradingEngine` & `ProvenanceLedger` state.
  - Computes empirical moments (Drift, Volatility, Skewness, Kurtosis), 95% & 99% Cornish-Fisher VaR, and tail asymmetry, flagging downside panic regimes (`Skewness < -0.60`, `Excess Kurtosis > 3.0`).
  - Dispatches structured alerts (`CRITICAL`, `WARNING`, `ADVISORY`) to `alerts/risk_alerts.jsonl` with HMAC-SHA256 provenance logging.

---

## 🔌 Model Context Protocol (MCP) Server (`connectors/mcp_server.py`)

`connectors/mcp_server.py` exposes a JSON-RPC 2.0 / MCP stdio server connecting the research workstation, quantitative engines, and `$1,000,000` paper trading portfolio to external AI clients. It registers **12 MCP tools** (10 core market/options/paper-trading/committee tools plus 2 Quant Lab tools):

| Tool Name | Capability |
| :--- | :--- |
| `resolve_ticker` | Resolves company names or symbols to official tickers, live quotes, ATM strikes, and IV |
| `get_live_quote` | Fetches real-time quote data for equities, ETFs, crypto, and commodities/futures |
| `get_options_chain` | Retrieves live options expirations, strikes, bid/ask, OI, volume, PCR, and IV |
| `calculate_options_greeks` | Computes Black-Scholes fair value and first/second-order Greeks |
| `analyze_options_strategy` | Evaluates multi-leg options strategies (payoff curve, max profit/loss, breakevens) |
| `simulate_econometric_probability` | Runs log-normal PDF/CDF cones, barrier hitting-time, POP, and Cornish-Fisher VaR/CVaR |
| `execute_paper_trade` | Executes paper orders across Equities, Options, Futures, Crypto, and Fixed Income with HMAC receipt |
| `get_paper_portfolio` | Retrieves real-time paper portfolio equity, cash, open positions, and realized/unrealized P&L |
| `close_paper_position` | Closes an open paper position at specified or live market price and realizes P&L |
| `run_multi_asset_committee` | Convenes the 5-Desk Multi-Asset Investment Committee for stress tests and CRO signoff |
| `run_markowitz_optimization` | Runs Markowitz optimization with Ledoit-Wolf shrinkage, SLSQP frontier, AI views, and RiskSentry audit |
| `run_ma_crossover_backtest` | Runs strict no-lookahead MA Crossover backtest with transaction costs and benchmark metrics |

---

## 📋 Agents & Skills Catalog (`agents_and_skills_catalog.xlsx`)

The master workbook `agents_and_skills_catalog.xlsx` (generated and updated via `scripts/generate_agents_skills_catalog.py`; gitignored locally while the generator script is versioned) provides a structured inventory of the **23-agent Market Intelligence hierarchy** (generated dynamically from `AGENT_REGISTRY`), core & Meridian autonomous agents, new runtime modules (`runtime.py`, `turn_scope.py`, `decision_settlement.py`, `polymarket_provider.py`), NVIDIA GPU & acceleration components, skills, tool bridges, and market coverage.

---

## 📊 MODULE 10E: Hybrid Chart Engine & Paper Desk (`tools/chart_engine.py`, `views/chart_desk_tab.py`)

MODULE 10E combines deterministic quantitative technical analysis with probabilistic forecasting, Vision-LLM chart review, and a dual-charting paper-trading desk:

- **Programmatic Technical & Structure Analyzer (`tools/chart_engine.py`)**:
  - Computes EMAs (`9`, `21`, `50`, `200`), intraday VWAP, ATR(14), RSI(14), MACD, and Bollinger/Keltner volatility squeezes.
  - Detects swing highs/lows, clustered Support & Resistance zones (price bands + touch counts), linear trendlines, chart/candlestick patterns, and classifies market regimes (`TRENDING_UP`, `TRENDING_DOWN`, `RANGING`, `HIGH_VOL_EXPANSION`).
- **Probabilistic Forecast Cones**:
  - Generates multi-horizon cones (`5`, `10`, `20` bars ahead) using drift-adjusted ATR + bootstrapped returns, outputting `p10 <= p25 <= p50 <= p75 <= p90` quantile bands, directional probabilities, and invalidation levels.
- **Vision-LLM Chart Review**:
  - Renders a headless pure-Python chart PNG (`mplfinance` / `matplotlib` `Agg` backend) and routes it alongside structured programmatic levels through `tools/llm_router.py`. Vision-LLM commentary is strictly advisory and can never override data-freshness or paper-safety/risk rules.
- **Dual-Charting UI & Customizable Timeframes (`views/chart_desk_tab.py`, `config/chart_desk_config.json`)**:
  - **Live Paper-Trading Desk**: Interactive **TradingView Lightweight Charts v5** (with Plotly fallback) displaying candlesticks, EMAs, S/R zones, Entry/SL/TP levels, Semi-Auto Pending Trade Tickets (Approve/Reject), per-ticker Auto-Paper toggles, and a live Risk & Freshness Banner.
  - **Forecast & Diagnostics Panel**: Interactive Plotly `p10–p90` forecast cone, detected patterns, Vision-LLM critique + rendered PNG preview, and historical accuracy queried from `chart_analyses`.
  - **Customizable Presets**: Persists `intraday_scalp`, `swing_trend`, `position_macro`, `intraday_momentum`, and per-ticker overrides in `config/chart_desk_config.json`.

---

## 🔀 Multi-Provider AI Failover Router (`tools/llm_router.py`)

`tools/llm_router.py` provides unified text reasoning and Vision-LLM routing with automatic quota and error failover:
- **Supported Providers**: **NVIDIA NIM**, **Google Gemini**, **OpenRouter**, **OpenAI**, and **Custom OpenAI-compatible** endpoints (configured via `.env` and `config/chart_desk_config.json` `provider_priority`).
- **Automatic Cooldowns & Failover**: Detects quota/rate-limit exhaustion (HTTP `429`, HTTP `402`, `ResourceExhausted`, `insufficient_quota`, `rate_limit_exceeded`, `context_length_exceeded`) and places the provider in a **15-minute cooldown** (or **2-minute cooldown** for transient 5xx/timeouts) before failing over to the next configured provider.
- **Deterministic Fallback**: If all providers are exhausted or unconfigured, returns a structured `quant_only_fallback` response so the workstation and daemons remain operational.

---

## 🛡️ Regime-Adaptive Strategy & Paper Risk Guardrails (`tools/chart_strategy_engine.py`, `scripts/fast_risk_daemon.py`)

`tools/chart_strategy_engine.py` maps detected market regimes to three vetted US Equities & ETFs strategies (`ema_pullback_continuation`, `sr_volatility_breakout`, `vwap_sr_mean_reversion`) while enforcing non-negotiable paper-only safety defaults (`TRADING_MODE=paper`, `LIVE_TRADING_ENABLED=false`):
- **1% Max Equity Risk Per Trade**: Position size is computed from `|entry_price - stop_loss|` capped at `1%` of paper equity (`MAX_RISK_PER_TRADE_PCT = 0.01`).
- **2% Daily Drawdown Kill Switch**: Reaching `-2%` daily drawdown (`MAX_DAILY_DRAWDOWN_PCT = 0.02`) trips `TRADING_KILL_SWITCH` and writes `alerts/KILL_SWITCH`, halting new entries.
- **Concurrency & Bracket Discipline**: Enforces max `5` concurrent open positions (`MAX_CONCURRENT_POSITIONS = 5`), mandatory Stop-Loss + Take-Profit brackets, and minimum Risk-Reward ratio `>= 1.5` (`MIN_RISK_REWARD_RATIO = 1.5`).
- **3-Minute RTH Data-Freshness Gate**: During Regular Trading Hours, bars older than `180` seconds (`rth_max_age_seconds: 180` in `config/chart_desk_config.json`) are flagged `STALE_DATA` by `check_bar_freshness()` and blocked from execution.
- **Semi-Auto vs. Auto-Paper**: Defaults to Semi-Auto (`PENDING_APPROVAL` tickets in `pending_trade_setups`), with optional per-ticker Auto-Paper toggles in `config/chart_desk_config.json`.
- **Fail-Closed Cloud Guard**: Execution paths require `get_storage(strict_cloud=True)` to succeed, blocking trades if cloud persistence is unreachable when strict mode is active.

---

## 🗄️ Supabase Cloud Storage (`supabase/schema.sql`, `data/storage.py`)

`data/storage.py` centralizes persistence with **Supabase PostgreSQL** as primary cloud storage and **local SQLite** (`data/sentiment_cache.db`) as automatic fallback when `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` are unset (unless `strict_cloud=True`).

### Setup Instructions
1. Open your Supabase project's **SQL Editor**.
2. Paste and execute the full contents of `supabase/schema.sql`. This creates all **7 multi-tenant RLS-protected tables** (`sentiment_cache`, `sentiment_snapshots`, `signal_ledger`, `trade_ledger`, `portfolio_snapshots`, `chart_analyses`, `pending_trade_setups`), enables Row Level Security (`tenant_id = auth.uid()::text`), and grants backend `service_role` privileges on all tables and sequences.
3. Add `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` to your local `.env` file (never commit `.env`).

---

## 🔧 Meridian V2 Hardening & Execution Safety (`feat/meridian-v2-hardening`)

- **Storage Schema Parity & Fail-Closed Ledger (`supabase/schema.sql`, `data/storage.py`, `tools/ledger.py`)**: Enforces matching `UNIQUE` constraints and `"positions"` JSONB schema parity between SQLite and Supabase PostgreSQL, idempotent upserts on `chart_analyses` and `pending_trade_setups`, configurable `MERIDIAN_SIDECAR_LOG_PATH`, and fail-closed `ENV=production` `LEDGER_HMAC_KEY` enforcement.
- **Exception-Safe Working Orders & Bracket Mirroring (`tools/paper_trading.py`, `tools/auto_portfolio_manager.py`)**: `execute_trade(..., exclude_order_id=...)` prevents triggered working orders from self-blocking on duplicate-symbol or `reserved_cash` checks; `_process_working_orders_and_brackets` wraps order execution in `try/finally` with 3-attempt deferral and atomic deduplicated restoration; `mark_to_market()` exposes `last_lifecycle_events` so `BRACKET_EXIT` closures automatically mirror to Alpaca Paper in both `run_fast_tick` and `run_cycle`.
- **Long & Short Cash-vs-Realized-PnL Parity (`tools/paper_trading.py`)**: Aligns Options multiplier TCA scaling and benchmark notional cash settlement so `initial_cash + total_realized_pnl == final_cash` holds within `$0.02` across LONG and SHORT Equities/Options round-trips with `apply_tca=True`.
- **Order Idempotency & Daemon Configurability (`tools/broker_client.py`, `scripts/fast_risk_daemon.py`)**: Generates collision-resistant `YYYYMMDD-<hex8>` default `run_id` values in `generate_client_order_id`, inherits `DEFAULT_STARTING_CAPITAL` in `fast_risk_daemon.py`, and gates strict cloud storage via `STRICT_CLOUD` (default `false`).
- **Stage 3 Hot-Path Speedups (`tools/paper_trading.py`, `tools/auto_portfolio_manager.py`, `tools/desk_config.py`, `tools/broker_client.py`, `scripts/bench_hot_path.py`)**: Passes loaded portfolio dicts through `mark_to_market()` -> `_process_working_orders_and_brackets()` / `_reconcile_real_world_lifecycle()` (cutting explicit-quote MTM disk reads from 7 to 1 while preserving atomic JSON + `FileLock`), removes the redundant second `mark_to_market()` inside `run_fast_tick`'s `_DEPLOY_LOCK` (reloading with `load_portfolio()` instead), caches `load_desk_v2_config()` in memory keyed by `(path, mtime_ns, size)` with mutation-safe deep copies and invalidation on save, pools Alpaca REST requests over a persistent `httpx.Client(http2=True, timeout=12.0)` with `close()` (preserving `urllib.request.urlopen` monkeypatch compatibility), and adds the offline benchmark harness `scripts/bench_hot_path.py`.
- **Stage 4 Walk-Forward Hardening & Single-Source Parquet Lake (`tools/calc/walk_forward_backtest.py`, `tools/auto_portfolio_manager.py`, `tools/backtest.py`, `tools/meridian_desk_ui.py`, `tools/promotion_scorecard.py`, `scripts/build_research_lake.py`)**: Enforces `avg_is >= 0.25` for valid bounded `wfe_ratio` (`[-2.0, 2.0]`, `wfe_status = "VALID"` vs `None` / `"INSUFFICIENT_IS_EDGE"`) plus `sharpe_decay` and `oos_positive_folds_pct` across all 4 walk-forward engines; eliminates same-bar lookahead in `run_autopilot_walk_forward` by slicing history strictly `[:d_idx]`, executing entries/exits at `d_idx` `Open`, and marking-to-market at `d_idx` `Close`; forwards `long_candidates=valid_tickers, short_candidates=[]` directly into `AutoPortfolioManager.scan_opportunities` (fixing falsy `[]` fallback); adds optional `rf_series` support in `calculate_institutional_metrics`; labels `benchmark_is_sharpe` vs `is_sharpe`; handles `wfe_ratio=None` safely in report/UI/scorecard callers; and builds the single-source $0 Parquet research lake (`data/lake/etf_daily.parquet` from Alpaca Basic Free REST SIP daily bars, `data/lake/macro_daily.parquet` from FRED `DGS3MO` & `VIXCLS`, `data/lake/ff_factors_daily.parquet` from Kenneth French daily 4-factor CSVs) with `--verify` integrity checks.
- **Stage 5 Hybrid Validation Engine & Baseline Scorecard (`tools/calc/cpcv.py`, `scripts/run_baseline_scorecard.py`, `tests/test_cpcv.py`)**: Adds `generate_cpcv_splits` (purged & embargoed CPCV boolean train/test masks), `compute_deflated_sharpe_ratio` (Bailey & Lopez de Prado 2014 multiple-testing and non-normality adjustment), `compute_pbo` (CSCV/CPCV Probability of Backtest Overfitting), `compute_factor_alpha` (Carhart 4-factor OLS regression of `r_strat - RF` on `Mkt-RF, SMB, HML, Mom` with OLS and Newey-West HAC diagnostics), and `stationary_block_bootstrap` (Politis & Romano 1994 95% CIs for Max Drawdown and Sharpe); benchmarks existing `AutoPortfolioManager` rules on strictly locked `2016-01-01`–`2024-12-31` lake data (2025–2026 excluded) at `1.0x` and `1.5x` `TCAModelV2` friction and writes `reports/baseline_scorecard_2016_2024.md`.
- **Stage 6 Zero-Lookahead Local Alpha Model, Remediation & Holdout Gate (`tools/calc/local_alpha_model.py`, `scripts/run_local_alpha_stage6.py`, `scripts/build_research_lake.py`, `tools/journal_gate.py`, `tests/test_local_alpha_model.py`, `tests/test_journal_gate.py`)**: Adds FRED `T10Y2Y` (10Y-2Y yield spread) to `data/lake/macro_daily.parquet` alongside `DGS3MO` and `VIXCLS`; implements 8 strictly lagged (`t-1`) features (`xs_mom_20d`, `xs_mom_60d`, `xs_mom_120d`, `vol_adj_ret_20d`, `atr_pct_14d`, `rvol_20d`, `dist_50dma`, `macro_vix_term_regime`) with structural `+1`-bar input shifting before rolling/cross-sectional ops; aligns `evaluate_candidates_cpcv` with `simulate_portfolio_from_panels` (daily MTM, `1.5x TCAModelV2` friction, `dist_50dma > 0` trend gate, `1/atr_pct_14d` sizing, contiguous split evaluation); appends every trial immutably to `data/lake/experiment_trials.jsonl` (`44` cumulative trials after Stage 6 remediation); exports the SHA-256-verified Cold Path snapshot `config/local_alpha_weights.json`; and enforces pre-registered 2016–2024 holdout gates (`PBO < 0.20`, net-positive at `1.5x` TCA, positive Carhart 4-factor alpha), keeping `2025–2026` strictly **LOCKED** in `reports/holdout_scorecard_2025_2026.md` (`Ridge alpha=250`: `PBO=0.5778`, `1.5x` Carhart alpha `-0.49%`, documented in `reports/stage6_cpcv_diagnostic.md`, `reports/stage6_postmortem.md`, and `reports/meridian_v2_remediation_audit_report.md`).

---

## 🖥️ Meridian V3 Part 1 — $0 Data Hub & Pure HTML5 Live Terminal (`terminal/`)

An independent, zero-Streamlit browser terminal add-on (`terminal/server.py`) that runs alongside `dashboard.py` without touching the execution hot path or mutating `journal/paper_portfolio.json`:

- **Core Hub & Cache (`terminal/config.py`, `terminal/cache.py`)**: Env-driven config (`MERIDIAN_MARKET_FEED=iex`, `SEC_EDGAR_IDENTITY`, `MERIDIAN_TERMINAL_SIM`) with a WAL-mode `SQLiteTTLCache` (`data/terminal_cache.db`) and `AsyncTokenBucket` rate limiters.
- **$0 Data Providers (`terminal/providers/`)**:
  - `alpaca_feed.py`: Alpaca REST bars (`1m`/`5m`/`15m`/`1h`/`1D`) + News (`/v1beta1/news`) + single-upstream `AlpacaStreamClient` WebSockets for US Equities (IEX) and 24/7 Crypto (`BTC/USD`, `ETH/USD`).
  - `finnhub_feed.py`: Optional `$0` Finnhub news, insider transactions, 4Q EPS surprises, and analyst recommendation trends (gracefully degrades when `FINNHUB_API_KEY` is unset).
  - `edgar_provider.py`: Cached `edgartools` SEC XBRL statements (`IS`/`BS`/`CF`), margins, YoY growth, and `10-K`/`10-Q`/`8-K`/`DEF 14A` Item 1A & Item 7 extraction.
  - `fred_provider.py`: Reads `data/lake/macro_daily.parquet` and optionally enriches full US Treasury curves (`DGS1MO`–`DGS30`) and `FEDFUNDS` via FRED API.
- **Cold-Path AI & Read-Only Desk Bridges (`terminal/research_bridge.py`, `terminal/desk_bridge.py`)**:
  - `ResearchBridge`: Executes async Cold-Path briefs via `DeepResearcherClient` / `NvidiaNimClient` (with deterministic offline fallback) and logs immutable SHA-256 `ResearchSignal` records to `pit_research_signals` in SQLite.
  - `DeskBridge`: Strictly read-only mirror of `journal/paper_portfolio.json`, watchlists, and Entry/SL/TP chart price overlays.
- **Live Fan-Out & HTML5 Terminal (`terminal/market_hub.py`, `terminal/server.py`, `terminal/static/`)**:
  - `MarketHub` fans out a single upstream Alpaca WebSocket connection to unlimited browser tabs via `WS /ws/market` with in-memory `LiveBarAggregator` stitching and deterministic `SIM` mode (`?sim=1`).
  - Pure HTML5 + CSS Grid + Vanilla JS (`index.html`, `terminal.css`, `app.js`) using **TradingView Lightweight Charts v5** (`CandlestickSeries`, `HistogramSeries`, `LineSeries`), a `<GO>` command bar (`<TICKER> GP|FA|FILINGS|NEWS|AI`, `MACRO`, `DESK`), and a live watchlist tape.



