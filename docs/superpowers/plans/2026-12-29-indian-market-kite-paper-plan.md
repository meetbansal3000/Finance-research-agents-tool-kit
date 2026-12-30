# Meridian Indian Market, Kite CLI & Paper Trading Integration Plan

**Branch:** `feat/indian-market-kite-paper` (isolated from `main`; do not merge or push until user review)
**Date:** 2026-12-29

## Phase 1 — Kite CLI Bridge & NSE/BSE Market Calendar
1. Create `tools/kite_client.py`:
   - Auto-resolve `kite` binary (`PATH`, `%LOCALAPPDATA%\Programs\kite\kite.exe`, `KITE_CLI_PATH`).
   - Implement safe read-only JSON wrappers (`doctor`, `profile`, `margins`, `holdings`, `positions`, `portfolio_summary`, `orders`, `get_ltp`, `get_ohlc`, `get_quotes`, `search_instruments`, `resolve_instrument`, `get_historical_candles`, `get_option_chain`).
   - Implement symbol mapping (`RELIANCE.NS` <-> `NSE:RELIANCE`, `TCS.BO` <-> `BSE:TCS`, `^NSEI` <-> `NSE:NIFTY 50`, `^NSEBANK` <-> `NSE:NIFTY BANK`).
   - Enforce strict safety: never call `kite auth login`, never read/print credentials/tokens, never execute `orders place --confirm` in paper mode (`preview_order` dry-run only).
2. Extend `tools/market_calendar.py` & `tools/fill_model.py`:
   - Add `IST_TZ = ZoneInfo("Asia/Kolkata")`, NSE holiday calendar, `is_nse_trading_day`, `is_nse_market_open` (`09:15–15:30 IST`), `next_nse_trading_day`, and `compute_indian_market_session_info`.
   - Teach `RealisticFillModel.check_market_hours` to detect `market_region="IN"` / `.NS` / `.BO` / `NSE:` / `BSE:` symbols and validate NSE IST hours.

## Phase 2 — Indian Market Paper Trading (`INR`), Indian TCA & Risk Rules
1. Extend `tools/broker_client.py` & `tools/tca_model.py`:
   - Add Indian statutory & Zerodha equity fee schedule (`Equities_IN`: ₹0 CNC brokerage / min(₹20, 0.03%) MIS, STT, NSE transaction charge, SEBI fee, Stamp duty, 18% GST).
   - Auto-detect Indian symbols (`.NS`, `.BO`, `NSE:`, `BSE:`) or `market_region="IN"` in `ExecutionCostModel` and `TCAModelV2`.
2. Extend `tools/paper_trading.py`:
   - Support `market_region="IN"` with isolated `journal/paper_portfolio_in.json`, `currency="INR"`, `currency_symbol="₹"`, default `₹10,00,000` starting capital (`IN_STARTING_CAPITAL`).
   - Update `get_paper_trading_engine(market_region="US"|"IN")` to maintain separate per-region singletons so US USD and Indian INR books never mix.
   - Use `KiteClient` live LTP when authenticated, with automatic live `yfinance` `.NS`/`.BO` fallback.
3. Extend `tools/risk_budget.py`:
   - Add Nifty 50 / liquid NSE stocks & ETFs to `GICS_SECTOR_MAP` and `_ROLLING_BETA_CACHE`.
   - Add `market_region` support to `RiskBudgetEngine.evaluate_entry` and `is_eod_entry_cutoff_active` (IST cutoff `15:10 IST`, Indian macro benchmark `NIFTYBEES.NS` / `^NSEI`).

## Phase 3 — Indian Financial News Channels & Scrapers
1. Extend `tools/google_news_scraper.py`:
   - Add `GOOGLE_NEWS_IN_TOPICS` and `hl=en-IN&gl=IN&ceid=IN:en` edition URLs.
   - Add direct Indian financial RSS channel scrapers (`INDIAN_RSS_CHANNELS`): Economic Times Markets & Stocks, Moneycontrol Market Reports / Buzzing Stocks, LiveMint Markets, Business Standard Markets.
   - Add `INDIAN_COMPANY_TO_TICKER` (~50 major NSE companies & indices -> `.NS` tickers) and NSE/BSE cashtag extraction + Indian catalyst patterns (`RBI_POLICY`, `SEBI_REGULATORY`, `FII_DII_FLOWS`, `INDIAN_EARNINGS`) + Indian lexicon boosts.
   - Add `region="US"|"IN"` to `get_cached_market_news_intel` (writing `journal/google_news_cache_in.json` for India) and `fetch_ticker_due_diligence_news`.
2. Extend `terminal/providers/multi_news.py`:
   - Route `.NS`/`.BO` symbols to Google News India (`gl=IN&ceid=IN:en`) and Yahoo Finance India RSS (`region=IN`).

## Phase 4 — Teaching `AutoPortfolioManager` the Indian Market + Value-Add Enhancements
1. Extend `tools/auto_portfolio_manager.py`:
   - Add `market_region: str = "US"` to `AutoPilotConfig` plus factory helpers `get_auto_pilot_paths(market_region)` (`journal/*_in.json` for `"IN"`).
   - Add `DEFAULT_IN_LONG_CANDIDATES`, `DEFAULT_IN_SHORT_CANDIDATES`, `CORE_IN_BENCHMARK_SYMBOLS` (`NIFTYBEES.NS`, `BANKBEES.NS`, `GOLDBEES.NS`, `^NSEI`).
   - Make `is_market_open`, `fetch_fast_spots` (Kite LTP -> yfinance fallback), `discover_live_market_movers`, `get_active_candidate_universe`, `scan_opportunities` (Indian news + `^NSEI` / `NIFTYBEES.NS` / `BANKBEES.NS` macro regime), `_execute_mc_auto_deploy_batch`, `run_fast_tick`, and `run_cycle` fully region-aware (`US` or `IN`).
   - Ensure Indian trades NEVER mirror to Alpaca; instead optionally generate Kite dry-run preview logs.
2. Add Indian Market Intelligence & Presets (`tools/indian_market_intel.py` or helper in `tools/auto_portfolio_manager.py`):
   - Live India Macro & Regime Pulse (`^NSEI`, `^NSEBANK`, `^INDIAVIX` trend + volatility regime).
   - Curated Indian Strategy Presets (Nifty 50 Swing Momentum, NSE Intraday ORB, Defensive India Core).
   - `tools/ticker_search.py`: support Indian company search & NSE symbol normalization.

## Phase 5 — Meridian Streamlit UI Integration
1. Update `views/market_overview_views.py` (`render_my_portfolio`):
   - Add Market Desk Selector (`🇺🇸 US Equities (USD)` / `🇮🇳 India NSE/BSE (INR)`) switching `PaperTradingEngine` & `AutoPortfolioManager` cleanly, displaying IST vs ET market clocks and `₹` vs `$` formatting.
2. Update `views/auto_portfolio_tab.py`:
   - Region-aware Auto-Pilot status banner, currency labels (`₹` vs `$`), Indian News Discovery & Catalyst Feed expander, and **Zerodha Kite CLI Live Desk & Dry-Run Order Ticket** expander (showing `kite doctor`, holdings/positions/margins when logged in, 1-click import of Kite holdings into Paper Book, or clear `kite auth login` guidance when `MissingSession`).
3. Update `views/quant_portfolio_views.py`:
   - Add Nifty 50 / Indian Blue-Chip quick preset basket in Portfolio Construction Lab alongside US presets.

## Phase 6 — Verification Loop & Live Indian Market Testing
1. Add unit & integration tests:
   - `tests/test_kite_client.py`
   - `tests/test_indian_news_scraper.py`
   - `tests/test_indian_market_paper_and_autopilot.py`
2. Live Indian Market Hands-On Verification:
   - Run live verification against actual NSE tickers (`RELIANCE.NS`, `TCS.NS`, `INFY.NS`, `HDFCBANK.NS`, `ICICIBANK.NS`, `SBIN.NS`, `LT.NS`, `HAL.NS`, `BEL.NS`, `NIFTYBEES.NS`, `^NSEI`), live Indian news scrapers, Kite CLI `doctor`, and full `AutoPortfolioManager(market_region="IN").run_cycle(force_after_hours=True)` on a verification portfolio, inspecting executed INR paper trades, TCA breakdown, and MTM P&L.
3. Run the entire pytest suite in a verification loop until 100% of tests pass with zero regressions.
4. Confirm git branch (`feat/indian-market-kite-paper`), unmerged to `main`, and not pushed to remote.
