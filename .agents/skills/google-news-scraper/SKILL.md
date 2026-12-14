---
name: google-news-scraper
description: Scrape Google News topics and ticker-specific headlines using the integrated Oxylabs Google News Scraper (with automatic RSS fallback), extract trending tickers, score VADER sentiment/catalysts, and run AI Committee due diligence before any investment decision.
---

# Google News Scraper & Due Diligence Skill

## Purpose
Integrates `oxylabs/google-news-scraper` into [`tools/google_news_scraper.py`](../../../tools/google_news_scraper.py) so the AI Portfolio Manager and Research Committee can discover trending market catalysts and perform news-aware due diligence.

> **Cardinal Rule:** Never invest based on news headlines alone. Every news-discovered candidate MUST pass quantitative due diligence (Monte Carlo win probability, positive expected PnL, RSI/trend/momentum checks) and AI Committee verification (`tools/ai_portfolio_committee.py`) before execution.

## Quick Usage (Python)

### 1. Scrape Google News Topics (Discovery)
```python
from tools.google_news_scraper import GoogleNewsScraper, get_cached_market_news_intel

# Direct topic scrape (Oxylabs HTML -> automatic Google News RSS fallback)
scraper = GoogleNewsScraper()
articles = scraper.scrape_topic("BUSINESS", max_articles=25)

# Cached market intelligence across Business & Technology topics
intel = get_cached_market_news_intel(topics=("BUSINESS", "TECHNOLOGY"), ttl_seconds=900.0)
print("Discovered tickers:", intel["discovered_tickers"])
print("Ticker signals:", intel["ticker_signals"])
```

### 2. Per-Ticker Due Diligence
```python
from tools.google_news_scraper import fetch_ticker_due_diligence_news

dd = fetch_ticker_due_diligence_news("NVDA", max_articles=5)
print(dd["news_sentiment"], dd["news_bias"], dd["catalysts"], dd["headlines"])
```

### 3. Antigravity Agent Tools
Agents can call these registered tools directly from `tools/antigravity_tools.py`:
- `scrape_google_news_topics(topics=["BUSINESS", "TECHNOLOGY"], max_articles_per_topic=15)`
- `get_google_news_due_diligence(symbol="NVDA", max_articles=5)`

## Supported Topic Presets
- `BUSINESS` (`CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx6TVdZU0FtVnVHZ0pWVXlnQVAB`)
- `TECHNOLOGY` (`CAAqJggKIiBDQkFTRWdvSUwyMHZNRGRqTVhZU0FtVnVHZ0pWVXlnQVAB`)
- `WORLD` (`CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx1YlY4U0FtVnVHZ0pWVXlnQVAB`)
- `US` (`CAAqIggKIhxDQkFTRHdvSkwyMHZNRGxqTjNjd0VnSmxiaWdBUAE`)

## How Auto-Pilot & AI Committee Use It
1. **Discovery (`AutoPilotConfig.enable_news_discovery`)**: `AutoPortfolioManager.get_active_candidate_universe()` pulls trending US-tradable tickers from `get_cached_market_news_intel()`.
2. **Due Diligence Gate (`AutoPilotConfig.enable_news_due_diligence`)**: `audit_candidate_reasoning()` rejects or flags `LONG` candidates with severe bearish news (`news_sentiment <= -0.35` or `LITIGATION_RISK`) unless the AI Committee explicitly confirms (`BUY_CONFIRMED`), and never lets positive news bypass weak Monte Carlo or technicals.
3. **AI Committee Review (`AIPortfolioCommittee.run_llm_committee_review`)**: Cross-checks breaking headlines and catalysts against `pop_cf_pct`, `expected_pnl_usd`, `cf_var_99_pct`, `rsi14`, and `trend`, vetoing hype-only or adverse-catalyst setups.
