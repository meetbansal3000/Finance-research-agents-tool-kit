"""
agents/voice_agent.py
Dedicated Voice Command & Voice Chat Agent ("Meridian") for Meridian Terminal.

Provides sub-millisecond deterministic routing across all 20 dashboard tabs,
ticker synchronization, UI actions (click, scroll, search, Monte Carlo, research),
limit/target bracket execution, automatic pre-trade research gating, and
open-ended conversational diagnostics.
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from tools.auto_portfolio_chat import (
    AutoPortfolioChatAdvisor,
    collect_system_diagnostics,
    execute_voice_trade_command,
    explain_position_thesis,
    format_portfolio_status_summary,
    run_pretrade_research_check,
)
from tools.broker_client import is_kill_switch_active


DEFAULT_NAV_ALIASES: Dict[str, str] = {
    "executive summary": "Executive Summary",
    "summary": "Executive Summary",
    "home": "Executive Summary",
    "executive": "Executive Summary",
    "live terminal v3": "Live Terminal (V3)",
    "live terminal": "Live Terminal (V3)",
    "terminal v3": "Live Terminal (V3)",
    "terminal": "Live Terminal (V3)",
    "my portfolio and positions": "My Portfolio & Positions",
    "my portfolio & positions": "My Portfolio & Positions",
    "portfolio and positions": "My Portfolio & Positions",
    "my portfolio": "My Portfolio & Positions",
    "auto pilot": "My Portfolio & Positions",
    "autopilot": "My Portfolio & Positions",
    "auto portfolio": "My Portfolio & Positions",
    "portfolio": "My Portfolio & Positions",
    "positions": "My Portfolio & Positions",
    "desk risk and attribution": "Desk Risk & Attribution (V2)",
    "desk risk & attribution": "Desk Risk & Attribution (V2)",
    "risk and attribution": "Desk Risk & Attribution (V2)",
    "risk & attribution": "Desk Risk & Attribution (V2)",
    "risk attribution": "Desk Risk & Attribution (V2)",
    "desk risk": "Desk Risk & Attribution (V2)",
    "desk v2": "Desk Risk & Attribution (V2)",
    "risk": "Desk Risk & Attribution (V2)",
    "coverage and screening": "Coverage & Screening",
    "coverage & screening": "Coverage & Screening",
    "coverage screening": "Coverage & Screening",
    "screening coverage": "Coverage & Screening",
    "coverage sector": "Coverage & Screening",
    "screening sector": "Coverage & Screening",
    "scoverage": "Coverage & Screening",
    "coverage": "Coverage & Screening",
    "screening": "Coverage & Screening",
    "market terminal and charts": "Market Terminal & Charts",
    "market terminal & charts": "Market Terminal & Charts",
    "market terminal": "Market Terminal & Charts",
    "charts": "Market Terminal & Charts",
    "chart": "Market Terminal & Charts",
    "chart engine and paper desk": "Chart Engine & Paper Desk",
    "chart engine & paper desk": "Chart Engine & Paper Desk",
    "chart engine": "Chart Engine & Paper Desk",
    "paper desk": "Chart Engine & Paper Desk",
    "intrinsic valuation": "Intrinsic Valuation (DCF)",
    "dcf": "Intrinsic Valuation (DCF)",
    "valuation": "Intrinsic Valuation (DCF)",
    "intrinsic": "Intrinsic Valuation (DCF)",
    "autonomous research studio": "Autonomous Research Studio",
    "research studio": "Autonomous Research Studio",
    "research committee": "Autonomous Research Studio",
    "research tab": "Autonomous Research Studio",
    "do research": "Autonomous Research Studio",
    "do a research": "Autonomous Research Studio",
    "run research": "Autonomous Research Studio",
    "deep dive": "Autonomous Research Studio",
    "research": "Autonomous Research Studio",
    "sentiment and conviction": "Sentiment & Conviction Agent",
    "sentiment & conviction": "Sentiment & Conviction Agent",
    "sentiment": "Sentiment & Conviction Agent",
    "conviction": "Sentiment & Conviction Agent",
    "watchlist screener": "Watchlist Screener",
    "watchlist": "Watchlist Screener",
    "screener": "Watchlist Screener",
    "backtesting and attribution": "Backtesting & Attribution",
    "backtesting & attribution": "Backtesting & Attribution",
    "backtest attribution": "Backtesting & Attribution",
    "backtesting": "Backtesting & Attribution",
    "backtest": "Backtesting & Attribution",
    "financial copilot": "Financial Copilot",
    "copilot": "Financial Copilot",
    "meridian multi-asset desk": "Meridian Multi-Asset Desk",
    "meridian multi asset desk": "Meridian Multi-Asset Desk",
    "multi asset desk": "Meridian Multi-Asset Desk",
    "multi-asset desk": "Meridian Multi-Asset Desk",
    "multi asset": "Meridian Multi-Asset Desk",
    "multi-asset": "Meridian Multi-Asset Desk",
    "meridian desk": "Meridian Multi-Asset Desk",
    "options": "Meridian Multi-Asset Desk",
    "futures": "Meridian Multi-Asset Desk",
    "crypto": "Meridian Multi-Asset Desk",
    "fixed income": "Meridian Multi-Asset Desk",
    "portfolio construction lab": "Portfolio Construction Lab",
    "portfolio construction": "Portfolio Construction Lab",
    "cuopt": "Portfolio Construction Lab",
    "markowitz": "Portfolio Construction Lab",
    "monte carlo": "Quant Lab",
    "quant lab": "Quant Lab",
    "quant": "Quant Lab",
    "supply chain and logistics risk": "Supply Chain & Logistics Risk",
    "supply chain & logistics risk": "Supply Chain & Logistics Risk",
    "supply chain risk": "Supply Chain & Logistics Risk",
    "supply chain": "Supply Chain & Logistics Risk",
    "logistics": "Supply Chain & Logistics Risk",
    "interactive 3d pipeline map": "Interactive 3D Pipeline Map",
    "3d pipeline map": "Interactive 3D Pipeline Map",
    "3d pipeline": "Interactive 3D Pipeline Map",
    "3d map": "Interactive 3D Pipeline Map",
    "pipeline map": "Interactive 3D Pipeline Map",
    "pipeline": "Interactive 3D Pipeline Map",
    "investment decision journal": "Investment Decision Journal",
    "decision journal": "Investment Decision Journal",
    "journal": "Investment Decision Journal",
    "regulatory filings and alerts": "Regulatory Filings & Alerts",
    "regulatory filings & alerts": "Regulatory Filings & Alerts",
    "regulatory filings": "Regulatory Filings & Alerts",
    "filings": "Regulatory Filings & Alerts",
    "sec": "Regulatory Filings & Alerts",
    "10-k": "Regulatory Filings & Alerts",
    "alerts": "Regulatory Filings & Alerts",
}

SECTOR_UNIVERSE_MAP: Dict[str, Dict[str, Any]] = {
    "pharmaceuticals": {"sector_name": "Pharmaceuticals", "primary_ticker": "LLY", "tickers": ["LLY", "JNJ", "PFE", "MRK", "ABBV"]},
    "pharmaceutical": {"sector_name": "Pharmaceuticals", "primary_ticker": "LLY", "tickers": ["LLY", "JNJ", "PFE", "MRK", "ABBV"]},
    "pharma": {"sector_name": "Pharmaceuticals", "primary_ticker": "LLY", "tickers": ["LLY", "JNJ", "PFE", "MRK", "ABBV"]},
    "biotechnology": {"sector_name": "Biotechnology", "primary_ticker": "AMGN", "tickers": ["AMGN", "GILD", "VRTX", "REGN", "BIIB"]},
    "biotech": {"sector_name": "Biotechnology", "primary_ticker": "AMGN", "tickers": ["AMGN", "GILD", "VRTX", "REGN", "BIIB"]},
    "healthcare": {"sector_name": "Healthcare", "primary_ticker": "UNH", "tickers": ["UNH", "LLY", "JNJ", "TMO", "ABT"]},
    "health care": {"sector_name": "Healthcare", "primary_ticker": "UNH", "tickers": ["UNH", "LLY", "JNJ", "TMO", "ABT"]},
    "semiconductors": {"sector_name": "Semiconductors", "primary_ticker": "NVDA", "tickers": ["NVDA", "AVGO", "AMD", "TSM", "ASML"]},
    "semiconductor": {"sector_name": "Semiconductors", "primary_ticker": "NVDA", "tickers": ["NVDA", "AVGO", "AMD", "TSM", "ASML"]},
    "chips": {"sector_name": "Semiconductors", "primary_ticker": "NVDA", "tickers": ["NVDA", "AVGO", "AMD", "TSM", "ASML"]},
    "technology": {"sector_name": "Technology & AI", "primary_ticker": "NVDA", "tickers": ["NVDA", "MSFT", "AAPL", "GOOGL", "META"]},
    "software": {"sector_name": "Technology & AI", "primary_ticker": "MSFT", "tickers": ["MSFT", "ORCL", "CRM", "ADBE", "NOW"]},
    "tech sector": {"sector_name": "Technology & AI", "primary_ticker": "NVDA", "tickers": ["NVDA", "MSFT", "AAPL", "GOOGL", "META"]},
    "financials": {"sector_name": "Financials & Banking", "primary_ticker": "JPM", "tickers": ["JPM", "BAC", "GS", "MS", "V"]},
    "banking": {"sector_name": "Financials & Banking", "primary_ticker": "JPM", "tickers": ["JPM", "BAC", "GS", "MS", "WFC"]},
    "banks": {"sector_name": "Financials & Banking", "primary_ticker": "JPM", "tickers": ["JPM", "BAC", "GS", "MS", "WFC"]},
    "energy": {"sector_name": "Energy", "primary_ticker": "XOM", "tickers": ["XOM", "CVX", "COP", "SLB", "EOG"]},
    "oil": {"sector_name": "Energy", "primary_ticker": "XOM", "tickers": ["XOM", "CVX", "COP", "SLB", "OXY"]},
    "consumer": {"sector_name": "Consumer & Retail", "primary_ticker": "AMZN", "tickers": ["AMZN", "WMT", "COST", "HD", "PG"]},
    "retail": {"sector_name": "Consumer & Retail", "primary_ticker": "WMT", "tickers": ["WMT", "AMZN", "COST", "TGT", "HD"]},
    "industrials": {"sector_name": "Industrials & Defense", "primary_ticker": "CAT", "tickers": ["CAT", "LMT", "RTX", "GE", "HON"]},
    "defense": {"sector_name": "Industrials & Defense", "primary_ticker": "LMT", "tickers": ["LMT", "RTX", "NOC", "GD", "BA"]},
    "aerospace": {"sector_name": "Industrials & Defense", "primary_ticker": "LMT", "tickers": ["LMT", "RTX", "BA", "GE", "HON"]},
}

COMPANY_ALIAS_MAP: Dict[str, str] = {
    "nvidia": "NVDA",
    "apple": "AAPL",
    "microsoft": "MSFT",
    "alphabet": "GOOGL",
    "google": "GOOGL",
    "amazon": "AMZN",
    "meta": "META",
    "facebook": "META",
    "tesla": "TSLA",
    "eli lilly": "LLY",
    "lilly": "LLY",
    "pfizer": "PFE",
    "johnson & johnson": "JNJ",
    "johnson and johnson": "JNJ",
    "merck": "MRK",
    "abbvie": "ABBV",
    "novo nordisk": "NVO",
    "broadcom": "AVGO",
    "tsmc": "TSM",
    "asml": "ASML",
    "jpmorgan": "JPM",
    "jp morgan": "JPM",
    "exxon": "XOM",
    "chevron": "CVX",
    "walmart": "WMT",
    "costco": "COST",
    "reliance": "RELIANCE.NS",
    "tata consultancy": "TCS.NS",
}

_WAKE_RE = re.compile(r"^\s*(?:hey\s+|ok\s+|okay\s+)?meridian\b[,:\s-]*", re.IGNORECASE)
_QTY_RE = re.compile(r"(?:^|[\s,])(-?\d+(?:\.\d+)?)\s*(?:shares?|shs?|units?)\b", re.IGNORECASE)
_INVEST_RE = re.compile(r"\b(?:invest\s+in|buy|long|take\s+(?:this|the|a)\s+trade|place\s+(?:this|the|a)\s+trade|execute\s+(?:this|the|a)\s+trade)\b", re.IGNORECASE)
_SHORT_RE = re.compile(r"\b(?:short|sell\s+short)\b", re.IGNORECASE)
_SKIP_RESEARCH_RE = re.compile(
    r"\b(?:don'?t|do\s+not|no|skip|without)\s+(?:need\s+to\s+do\s+|do\s+)?(?:any\s+)?research\b"
    r"|\bjust\s+(?:buy|short|sell|invest)\b"
    r"|\bdirect(?:ly)?\s+(?:to\s+(?:the\s+)?pipeline|buy|short|order)\b",
    re.IGNORECASE,
)
_BUY_AT_RE = re.compile(
    r"\b(?:buy|invest(?:\s+in)?|long)\b[^.;\n]*?\bat\s+\$?(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_SHORT_AT_RE = re.compile(
    r"\b(?:short|sell\s+short)\b[^.;\n]*?\bat\s+\$?(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_SELL_TARGET_RE = re.compile(
    r"\b(?:sell|exit|target|take\s+profit)\b[^.;\n]*?\bat\s+\$?(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_COVER_TARGET_RE = re.compile(
    r"\b(?:buy(?:\s+back)?|cover|target|take\s+profit)\b[^.;\n]*?\bat\s+\$?(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_CLICK_RE = re.compile(r"\b(?:click|press|tap|select\s+button)\s+(?:on\s+)?(?:the\s+)?([A-Za-z0-9 _./-]{2,40})", re.IGNORECASE)
_SCROLL_TO_RE = re.compile(r"\bscroll\s+(?:to|down\s+to|up\s+to)\s+(?:the\s+)?([A-Za-z0-9 _./-]{2,40})", re.IGNORECASE)
_SEARCH_RE = re.compile(r"\b(?:search|find|lookup|look\s+up)\s+(?:for\s+)?([A-Za-z0-9 ._-]{1,40})", re.IGNORECASE)

_NON_TICKER_WORDS = {
    "THIS", "STOCK", "SHARE", "SHARES", "THE", "MY", "NOW", "SPLIT", "SINGLE",
    "AT", "PRICE", "COMPANY", "RESEARCH", "ANY", "IT", "TAB", "PAGE", "SCREEN",
    "MONTE", "CARLO", "SCENARIO", "DOWN", "UP", "TOP", "BOTTOM", "BUTTON", "ALL",
    "TRADE", "TAKE", "PLACE",
}


def transcribe_voice_audio_bytes(audio_bytes: bytes, mime_type: str = "audio/wav") -> Dict[str, Any]:
    """
    Transcribe recorded microphone audio bytes using Gemini Flash-Lite (`google.genai`)
    so voice commands work locally without Chromium Web Speech `network` errors.
    """
    t0 = time.perf_counter()
    if not audio_bytes:
        return {"ok": False, "text": "", "error": "Empty audio recording", "latency_ms": 0.0}
    import os
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        try:
            from dotenv import dotenv_values
            _proj_root = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))
            if os.path.exists(_proj_root):
                _vals = dotenv_values(_proj_root)
                api_key = (_vals.get("GEMINI_API_KEY") or _vals.get("GOOGLE_API_KEY") or "").strip()
        except Exception:
            pass
    if not api_key:
        return {
            "ok": False,
            "text": "",
            "error": "GEMINI_API_KEY not configured for audio transcription",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                (
                    "Transcribe only the spoken financial dashboard command verbatim "
                    "(preserve stock ticker symbols like NVDA, AAPL, MSFT and exact numbers/prices). "
                    "Return only the transcript text and nothing else."
                ),
                types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
            ],
        )
        txt = (getattr(resp, "text", None) or "").strip()
        return {
            "ok": bool(txt),
            "text": txt,
            "error": "" if txt else "No speech detected in audio",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    except Exception as exc:
        return {
            "ok": False,
            "text": "",
            "error": str(exc),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }


class VoiceDeskAgent:
    """
    Zero-latency conversational & UI control router named "Meridian".
    Handles all 20 dashboard modules, click/scroll/search DOM directives,
    ticker synchronization, limit/target orders, research gates, and chat.
    """

    def __init__(
        self,
        project_dir: Optional[str] = None,
        advisor: Optional[AutoPortfolioChatAdvisor] = None,
        price_resolver: Optional[Callable[[str], float]] = None,
        trade_engine: Optional[Any] = None,
        scorecard_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    ):
        self.project_dir = project_dir
        self.advisor = advisor or AutoPortfolioChatAdvisor(project_dir=project_dir)
        self.price_resolver = price_resolver
        self.trade_engine = trade_engine
        self.scorecard_fn = scorecard_fn

    @staticmethod
    def _strip_wake_word(text: str) -> str:
        return _WAKE_RE.sub("", (text or "").strip()).strip()

    @staticmethod
    def _extract_sector(text: str) -> Optional[Dict[str, Any]]:
        low = (text or "").lower()
        for key in sorted(SECTOR_UNIVERSE_MAP.keys(), key=len, reverse=True):
            if re.search(rf"\b{re.escape(key)}\b", low):
                return dict(SECTOR_UNIVERSE_MAP[key])
        return None

    @staticmethod
    def _extract_ticker(text: str, known_watchlist: Optional[Sequence[str]] = None) -> Optional[str]:
        low = (text or "").lower()
        for cname in sorted(COMPANY_ALIAS_MAP.keys(), key=len, reverse=True):
            if re.search(rf"\b{re.escape(cname)}\b", low):
                return COMPANY_ALIAS_MAP[cname]
        up = (text or "").upper()
        for sym in (known_watchlist or ()):
            s = str(sym or "").strip().upper()
            if s and re.search(rf"(?<![A-Z0-9.]){re.escape(s)}(?![A-Z0-9.])", up):
                return s
        m = re.search(
            r"\b(?:TICKER|FOCUS|SWITCH TO|INVEST IN|BUY|SHORT|SELL SHORT|RESEARCH ON|SCENARIO FOR|FOR)\s+(?:THIS STOCK\s+)?([A-Z]{1,5}(?:\.[A-Z]{1,2})?)\b",
            up,
        )
        if m and m.group(1) not in _NON_TICKER_WORDS:
            return m.group(1)
        if re.fullmatch(r"\s*[A-Z]{1,5}(?:\.[A-Z]{1,2})?\s*", up):
            cand = up.strip()
            if cand not in _NON_TICKER_WORDS and cand not in ("DCF", "SEC", "VAR", "CVAR", "HELP", "CHAT", "BUY", "SELL"):
                return cand
        return None

    @staticmethod
    def _parse_trade_prices(raw: str, side: str) -> Dict[str, Optional[float]]:
        if side == "SELL":
            m_entry = _SHORT_AT_RE.search(raw)
            m_tp = _COVER_TARGET_RE.search(raw)
        else:
            m_entry = _BUY_AT_RE.search(raw)
            m_tp = _SELL_TARGET_RE.search(raw)
        return {
            "limit_price": float(m_entry.group(1)) if m_entry else None,
            "take_profit_price": float(m_tp.group(1)) if m_tp else None,
        }

    @staticmethod
    def _parse_ui_action(raw: str, low: str) -> Optional[Dict[str, str]]:
        m_click = _CLICK_RE.search(raw)
        if m_click:
            target = m_click.group(1).strip(" .,:;")
            if target:
                return {"type": "click", "target": target}

        if "scroll" in low:
            if any(k in low for k in ("scroll down", "page down")):
                return {"type": "scroll", "direction": "down"}
            if any(k in low for k in ("scroll up", "page up")):
                return {"type": "scroll", "direction": "up"}
            if "scroll to top" in low or "scroll top" in low:
                return {"type": "scroll", "direction": "top"}
            if "scroll to bottom" in low or "scroll bottom" in low:
                return {"type": "scroll", "direction": "bottom"}
            m_st = _SCROLL_TO_RE.search(raw)
            if m_st:
                return {"type": "scroll", "direction": "target", "target": m_st.group(1).strip(" .,:;")}

        m_search = _SEARCH_RE.search(raw)
        if m_search:
            q_txt = m_search.group(1).strip(" .,:;")
            if q_txt:
                return {"type": "search", "query": q_txt}

        if "monte carlo" in low:
            return {"type": "click", "target": "Monte Carlo"}

        return None

    @staticmethod
    def _match_nav_target(low: str, nav_choices: Optional[Sequence[str]]) -> Optional[str]:
        # Covered-span longest-match first so full names (e.g. "backtesting & attribution",
        # "supply chain risk") block shorter overlapping aliases ("attribution", "risk")
        # from hijacking the match, while preserving latest clause preference in compounds.
        covered = [False] * len(low)
        best_target: Optional[str] = None
        best_pos = -1
        for alias in sorted(DEFAULT_NAV_ALIASES.keys(), key=len, reverse=True):
            target = DEFAULT_NAV_ALIASES[alias]
            if nav_choices and target not in nav_choices:
                continue
            for m in re.finditer(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", low):
                s, e = m.start(), m.end()
                if any(covered[s:e]):
                    continue
                for i in range(s, e):
                    covered[i] = True
                if s > best_pos:
                    best_pos = s
                    best_target = target
        return best_target

    def handle_utterance(
        self,
        utterance: str,
        *,
        active_ticker: str = "NVDA",
        watchlist: Optional[Sequence[str]] = None,
        nav_choices: Optional[Sequence[str]] = None,
        history: Optional[List[Dict[str, str]]] = None,
        use_llm: bool = True,
    ) -> Dict[str, Any]:
        """
        Interpret a voice/text command addressed to Meridian in <1ms for UI/nav/trade actions,
        or delegate open-ended Q&A to AutoPortfolioChatAdvisor.
        """
        t0 = time.perf_counter()
        raw = self._strip_wake_word(utterance)
        low = raw.lower()

        def _finish(payload: Dict[str, Any]) -> Dict[str, Any]:
            payload["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return payload

        if not raw or low in ("activate", "wake up", "start listening", "listen"):
            return _finish({
                "intent": "ACTIVATE" if raw else "EMPTY",
                "reply": (
                    "Hey Meridian activated and listening. Say any command — for example: 'What is our current position, invested money, cash, and leverage?', "
                    "'Go to coverage screening sector', 'Research Eli Lilly', or 'Buy NVDA at 135 and sell at 160'."
                ),
                "navigate_to": None,
                "set_ticker": None,
                "set_layout": None,
                "refresh_quotes": False,
                "ui_action": None,
                "trade_result": None,
                "research_check": None,
                "advisor_meta": None,
            })

        sector_ctx = self._extract_sector(raw)
        explicit_sym = self._extract_ticker(raw, watchlist)
        if not explicit_sym and sector_ctx:
            explicit_sym = sector_ctx["primary_ticker"]
        elif not explicit_sym and use_llm:
            # Resolve arbitrary company names like "Palantir" or "Eli Lilly" when spoken
            _co_m = re.search(
                r"\b(?:research(?:\s+on)?|analyze|analyse|open|show|add|buy|short|for)\s+([A-Za-z][A-Za-z0-9 &.-]{2,30})$",
                raw.strip(),
                re.IGNORECASE,
            )
            if _co_m:
                _cand_name = _co_m.group(1).strip()
                if _cand_name.upper() not in _NON_TICKER_WORDS and not self._match_nav_target(_cand_name.lower(), nav_choices):
                    try:
                        from tools.ticker_search import lookup_primary_ticker
                        _resolved = lookup_primary_ticker(_cand_name)
                        if _resolved and len(_resolved) <= 12:
                            explicit_sym = _resolved
                    except Exception:
                        pass
        target_sym = explicit_sym or str(active_ticker or "NVDA").strip().upper()
        result: Dict[str, Any] = {
            "intent": "CHAT",
            "reply": "",
            "navigate_to": None,
            "set_ticker": None,
            "set_layout": None,
            "refresh_quotes": False,
            "ui_action": None,
            "trade_result": None,
            "research_check": None,
            "advisor_meta": None,
            "sector_context": sector_ctx,
            "trigger_research": False,
            "add_to_watchlist": None,
            "set_tts": None,
        }

        # 1. Workspace mode toggles
        if any(p in low for p in ("split view", "multi screen", "multi-screen", "two screen", "dual view")):
            result["intent"] = "SET_LAYOUT"
            result["set_layout"] = "Split View"
            result["reply"] = "Meridian switched workspace to Split View."
            return _finish(result)

        if any(p in low for p in ("single screen", "single view", "one screen", "full width")):
            result["intent"] = "SET_LAYOUT"
            result["set_layout"] = "Single Screen"
            result["reply"] = "Meridian switched workspace back to Single Screen."
            return _finish(result)

        if any(p in low for p in ("go back", "previous tab", "previous page", "last page", "navigate back")):
            result["intent"] = "GO_BACK"
            result["go_back"] = True
            result["reply"] = "Meridian returned to the previous page."
            return _finish(result)

        # 2. Refresh live market data
        if any(p in low for p in ("refresh quote", "refresh live", "update price", "refresh market")):
            result["intent"] = "REFRESH_QUOTES"
            result["refresh_quotes"] = True
            result["reply"] = "Meridian cleared quote caches and refreshed live market prices."
            return _finish(result)

        # 3. Direct Thesis & Strategy Explanation
        is_why_invest = (
            ("why" in low or "reason" in low or "strategy" in low)
            and any(k in low for k in ("invest", "bought", "buy", "short", "position", "this stock", "hold"))
        )
        if is_why_invest:
            diag = collect_system_diagnostics(self.project_dir, active_ticker=target_sym)
            result["intent"] = "EXPLAIN_THESIS"
            result["set_ticker"] = target_sym if target_sym != active_ticker else None
            result["reply"] = explain_position_thesis(target_sym, diag)
            return _finish(result)

        # 3b. Direct Portfolio Status (Position, Invested Capital, Cash, Leverage)
        _portfolio_re = re.compile(
            r"\b(?:invested\s+(?:amount|money|capital|value|total)"
            r"|amount\s+invested"
            r"|(?:how\s+much|what(?:'s|\s+is)?)\s+(?:money\s+)?(?:we\s+(?:have\s+)?|did\s+we\s+|is\s+)?invested"
            r"|total\s+invested"
            r"|cash\s+(?:position|balance|left|available|on\s+hand)"
            r"|(?:how\s+much|what(?:'s|\s+is)?)\s+(?:our\s+|the\s+|my\s+)?cash"
            r"|buying\s+power"
            r"|leverage(?:\s+ratio)?"
            r"|(?:current|our|my|open)\s+positions?"
            r"|open\s+orders?"
            r"|portfolio\s+(?:equity|status|balance|summary|exposure|value))\b",
            re.IGNORECASE,
        )
        is_portfolio_query = (
            bool(_portfolio_re.search(low))
            and "why" not in low
            and not _INVEST_RE.search(raw)
            and not _SHORT_RE.search(raw)
        )
        if is_portfolio_query:
            pe = self.trade_engine
            if pe is None:
                from tools.paper_trading import get_paper_trading_engine
                pe = get_paper_trading_engine()
            try:
                pf = pe.load_portfolio()
            except Exception as exc:
                pf = {"error": str(exc), "positions": [], "total_equity": 0.0}
            fast_diag = {
                "portfolio": {
                    "total_equity": float(pf.get("total_equity") or 0.0),
                    "cash_balance": float(pf.get("cash_balance") or 0.0),
                    "buying_power": float(pf.get("buying_power") or pf.get("cash_balance") or 0.0),
                    "total_invested": float(pf.get("total_invested") or 0.0),
                    "total_open_value": float(pf.get("total_open_value") or 0.0),
                    "gross_exposure": float(pf.get("gross_exposure") or 0.0),
                    "leverage_ratio": float(pf.get("leverage_ratio") or 0.0),
                    "max_leverage": float(pf.get("max_leverage") or 1.0),
                    "return_pct": float(pf.get("portfolio_return_pct") or 0.0),
                    "positions": [
                        {
                            "symbol": p.get("symbol"),
                            "side": p.get("side", "BUY"),
                            "qty": p.get("quantity"),
                            "entry_price": p.get("entry_price"),
                            "current_price": p.get("current_price"),
                            "pnl_pct": p.get("unrealized_pnl_pct"),
                        }
                        for p in (pf.get("positions") or [])[:10]
                    ],
                    "open_orders": list(pf.get("open_orders") or [])[:10],
                }
            }
            result["intent"] = "PORTFOLIO_STATUS"
            result["reply"] = format_portfolio_status_summary(fast_diag, include_live_alpaca=use_llm)
            return _finish(result)

        # 3c. Supported Commands Inventory
        if any(p in low for p in ("all commands", "what commands", "commands can i", "supported commands", "voice help")):
            result["intent"] = "HELP"
            result["reply"] = (
                "Meridian voice & command bar supports: "
                "1) Portfolio & Diagnostics: 'What is our current position, invested money, cash, and leverage?', 'Why did you invest in NVDA?', 'Any system errors?'; "
                "2) Navigation & Sectors: 'Go to coverage screening sector for semiconductors', 'Open DCF', 'Take me to Quant Lab', 'Go back'; "
                "3) Auto Research: 'Research Eli Lilly', 'Go to Research Studio and do research on pharmaceutical sector'; "
                "4) UI & Layout: 'Click Refresh', 'Scroll down', 'Show Monte Carlo for AAPL', 'Split View', 'Single Screen'; "
                "5) Trading: 'Buy NVDA at 135 and sell at 160' (auto-runs research first) or 'Skip research, buy NVDA at 135'; "
                "6) Speech: 'Read answers aloud' or 'Mute voice'."
            )
            return _finish(result)

        if any(p in low for p in ("read answers aloud", "enable voice playback", "speak replies", "unmute voice")):
            result["intent"] = "SET_TTS"
            result["set_tts"] = True
            result["reply"] = "Meridian enabled spoken playback for answers."
            return _finish(result)

        if any(p in low for p in ("mute voice", "stop speaking", "turn off read aloud", "disable voice playback")):
            result["intent"] = "SET_TTS"
            result["set_tts"] = False
            result["reply"] = "Meridian muted spoken playback."
            return _finish(result)

        if any(p in low for p in ("add ",)) and any(p in low for p in ("watchlist", "coverage", "universe")) and explicit_sym:
            result["intent"] = "ADD_WATCHLIST"
            result["add_to_watchlist"] = explicit_sym
            result["set_ticker"] = explicit_sym
            result["reply"] = f"Meridian queued {explicit_sym} to add to your Coverage Universe."
            return _finish(result)

        # 4. Trade Execution with Limit/Target parsing + Research Gate vs Direct Bypass
        has_action_verb = bool(
            re.search(
                r"\b(?:open|go\s+to|take\s+me|switch\s+to|show|scroll|click|tap|press|run|do\s+(?:a\s+)?research|refresh|add|buy|short|invest)\b",
                low,
            )
        )
        is_question = (
            ("?" in raw or low.startswith(("what", "why", "how", "where", "who", "tell me", "explain")))
            and not has_action_verb
        )
        if not is_question and (_INVEST_RE.search(raw) or _SHORT_RE.search(raw)):
            side = "SELL" if _SHORT_RE.search(raw) else "BUY"
            qty_m = _QTY_RE.search(raw)
            try:
                qty = float(qty_m.group(1)) if qty_m else 10.0
            except ValueError:
                qty = 0.0
            if not math.isfinite(qty) or qty <= 0.0:
                result["intent"] = "EXECUTE_TRADE"
                result["trade_result"] = {
                    "ok": False,
                    "symbol": target_sym,
                    "side": side,
                    "quantity": qty,
                    "message": f"Order Blocked: Invalid quantity ({qty!r}); must be a finite number > 0.",
                }
                result["set_ticker"] = target_sym
                result["reply"] = f"Meridian blocked {side} {target_sym}: Invalid quantity ({qty!r}); must be a finite number > 0."
                return _finish(result)

            ks_active, ks_reason = is_kill_switch_active()
            if ks_active:
                result["intent"] = "EXECUTE_TRADE"
                result["trade_result"] = {
                    "ok": False,
                    "symbol": target_sym,
                    "side": side,
                    "quantity": qty,
                    "message": f"Order Blocked: Trading kill switch is active ({ks_reason}).",
                }
                result["set_ticker"] = target_sym
                result["reply"] = f"Meridian blocked {side} {target_sym}: Trading kill switch is active ({ks_reason})."
                return _finish(result)

            skip_research = bool(_SKIP_RESEARCH_RE.search(raw))
            prices = self._parse_trade_prices(raw, side)

            research_res: Optional[Dict[str, Any]] = None
            if not skip_research:
                research_res = run_pretrade_research_check(
                    target_sym,
                    side,
                    project_dir=self.project_dir,
                    scorecard_fn=self.scorecard_fn,
                )
                result["research_check"] = research_res
                if not research_res["passed"]:
                    result["intent"] = "RESEARCH_HOLD"
                    result["set_ticker"] = target_sym
                    result["reply"] = (
                        f"Meridian ran automatic pre-trade research on {target_sym} and paused execution. "
                        f"{research_res['summary']}. Say 'Meridian, skip research and "
                        f"{'short' if side == 'SELL' else 'buy'} {target_sym}' to bypass directly."
                    )
                    return _finish(result)

            trade_res = execute_voice_trade_command(
                target_sym,
                side,
                quantity=qty,
                limit_price=prices["limit_price"],
                take_profit_price=prices["take_profit_price"],
                skip_research=skip_research,
                price_resolver=self.price_resolver,
                engine=self.trade_engine,
            )
            result["intent"] = "EXECUTE_TRADE"
            result["trade_result"] = trade_res
            result["set_ticker"] = target_sym
            mode_note = "Direct pipeline (research skipped)" if skip_research else f"Research passed ({research_res['summary']})"
            limit_note = f", entry limit ${prices['limit_price']:,.2f}" if prices["limit_price"] else ""
            tp_note = f", sell/exit target ${prices['take_profit_price']:,.2f}" if prices["take_profit_price"] else ""
            if trade_res["ok"]:
                result["reply"] = (
                    f"Meridian registered {trade_res['side']} {trade_res['quantity']:g} {trade_res['symbol']} "
                    f"(spot ${trade_res['price']:,.2f}{limit_note}{tp_note}). {mode_note} — {trade_res['message']}"
                )
            else:
                result["reply"] = f"Meridian blocked {side} {target_sym}: {trade_res['message']} ({mode_note})"
            return _finish(result)

        # 5. Zero-Latency Compound UI Navigation + Click / Scroll / Search / Monte Carlo / Research
        ui_action = self._parse_ui_action(raw, low)
        nav_target = self._match_nav_target(low, nav_choices)
        wants_research_run = bool(
            re.search(r"\b(?:do|run|execute|start|conduct|perform)\s+(?:a\s+|an\s+|the\s+)?research\b", low)
            or (
                re.match(r"^\s*research\s+(?:on\s+)?[a-z0-9]", low)
                and "research tab" not in low
                and "research studio" not in low
                and "research committee" not in low
            )
        )
        if wants_research_run and (not nav_choices or "Autonomous Research Studio" in nav_choices):
            nav_target = "Autonomous Research Studio"

        if not is_question and (nav_target or explicit_sym or ui_action or sector_ctx):
            result["navigate_to"] = nav_target
            result["set_ticker"] = explicit_sym
            result["ui_action"] = ui_action
            result["trigger_research"] = wants_research_run
            if nav_target:
                result["intent"] = "NAVIGATE"
            elif ui_action:
                result["intent"] = "UI_ACTION"
            else:
                result["intent"] = "SET_TICKER"

            actions_desc: List[str] = []
            if sector_ctx:
                actions_desc.append(f"loaded {sector_ctx['sector_name']} sector ({', '.join(sector_ctx['tickers'])})")
            if explicit_sym:
                actions_desc.append(f"focused {explicit_sym}")
            if nav_target:
                actions_desc.append(f"opened {nav_target}")
            if wants_research_run:
                actions_desc.append(f"started Autonomous Committee Research for {explicit_sym or target_sym}")
            if ui_action:
                act_t = ui_action["type"]
                if act_t == "click":
                    actions_desc.append(f"triggered '{ui_action['target']}'")
                elif act_t == "scroll":
                    actions_desc.append(f"scrolled {ui_action.get('target') or ui_action.get('direction')}")
                elif act_t == "search":
                    actions_desc.append(f"searched '{ui_action['query']}'")
            result["reply"] = "Meridian " + ", ".join(actions_desc) + "."
            return _finish(result)

        # 6. Open-ended voice chat / diagnostics backed by AutoPortfolioChatAdvisor
        adv = self.advisor.reply(
            raw,
            active_ticker=target_sym,
            history=history,
            use_llm=use_llm,
        )
        result["intent"] = "CHAT"
        result["reply"] = adv["answer"]
        result["advisor_meta"] = {
            "provider": adv["provider"],
            "model": adv["model"],
            "latency_ms": adv["latency_ms"],
            "sources": adv["sources"],
        }
        return _finish(result)
