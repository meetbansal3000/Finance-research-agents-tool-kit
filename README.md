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
  - **Streamlit Enterprise Server**: Run `streamlit run dashboard.py` locally or deploy directly on **Streamlit Cloud** to access all 12 interactive modules powered by real-time market feeds (`yfinance` / multi-source fallback), **SEC EDGAR**, **ChromaDB RAG**, **NVIDIA NIM**, **Calculation Toolkit**, and **Verifier & Provenance Ledger**.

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
├── pytest.ini                 # Pytest configuration
├── requirements.txt           # Pinned Python dependency lockfile
├── research_playbook_v2.md    # Master research workflows and standing rules
├── watchlist.txt              # Active research coverage watchlist
├── dashboard.py               # Meridian Streamlit Enterprise Workstation & Financial Copilot
├── agents_and_skills_catalog.xlsx # Master catalog of agents, skills, tools, and integrations
├── agents\
│   ├── analyst.md             # Analyst agent specification & playbook workflow rules
│   ├── analyst.py             # Analyst agent execution & error correction engine
│   ├── verifier.md            # Verifier agent specification & audit rules
│   ├── verifier.py            # Automated verification & re-fetch engine
│   ├── skeptic.md             # Skeptic agent specification & thesis destruction rules
│   ├── skeptic.py             # Skeptic agent stress-testing engine
│   └── cross_asset_risk_officer.py # Cross-asset VaR & committee risk officer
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
│   ├── day_trader_skill.py    # Zero-modification bridge to day-trader-skill
│   ├── risk_sentry.py         # Continuous autonomous Portfolio Risk Sentry
│   └── calc\                  # Tested deterministic financial calculation toolkit
│       ├── __init__.py
│       ├── metrics.py         # YoY, CAGR, Margins, ROIC, ROE, FCF, Net Debt/EBITDA, EV
│       ├── dcf.py             # Customizable DCF & Reverse DCF (implied growth)
│       ├── fx.py              # Timestamped multi-currency conversion with quote dates
│       ├── markowitz_opt.py   # Markowitz Efficient Frontier & Ledoit-Wolf shrinkage engine
│       └── ma_crossover.py    # Strict no-lookahead 50/200 MA Crossover backtest engine
├── views\                     # Modular Streamlit workstation tabs
│   └── auto_portfolio_tab.py  # Integrated Live Auto-Pilot & Invested Chart Monitor tab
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

The master workbook `agents_and_skills_catalog.xlsx` (generated and updated via `scripts/generate_agents_skills_catalog.py`) provides a structured inventory of the ecosystem's autonomous research agents, NVIDIA GPU & acceleration skills, global platform/system skills, built-in workflow skills, connected tool bridges, trigger mechanisms, and integration paths.


