"""Tests for AutoPortfolioChatAdvisor, VoiceDeskAgent, and upgraded Meridian UI."""

from __future__ import annotations

import json
from pathlib import Path

from agents.voice_agent import VoiceDeskAgent
from tools.auto_portfolio_chat import AutoPortfolioChatAdvisor, collect_system_diagnostics


def test_collect_diagnostics_surfaces_blocked_trades_and_daemon_errors(tmp_path: Path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    daemon_p = j_dir / "fast_daemon_status.json"
    log_p = j_dir / "auto_pilot_log.jsonl"
    blocked_p = j_dir / "blocked_trades.jsonl"
    comm_p = j_dir / "ai_committee_cache.json"

    daemon_p.write_text(json.dumps({"running": False, "last_error": "Alpaca WebSocket timeout"}), encoding="utf-8")
    log_p.write_text(json.dumps({"timestamp_et": "2026-12-29T10:00:00", "error": "yfinance rate limit"}) + "\n", encoding="utf-8")
    blocked_p.write_text(
        json.dumps({"symbol": "TSLA", "side": "BUY", "rule": "MAX_VAR_CAP", "rejection_reason": "VaR > 4.0%"}) + "\n",
        encoding="utf-8",
    )
    comm_p.write_text(json.dumps({"portfolio_stance": "CAUTIOUS", "position_verdicts": {"TSLA": {"action": "TRIM"}}}), encoding="utf-8")

    diag = collect_system_diagnostics(
        project_dir=str(tmp_path),
        active_ticker="NVDA",
        daemon_status_path=str(daemon_p),
        auto_log_path=str(log_p),
        blocked_trades_path=str(blocked_p),
        committee_cache_path=str(comm_p),
    )

    assert diag["active_ticker"] == "NVDA"
    assert diag["blocked_trades_count"] == 1
    assert any("Alpaca WebSocket timeout" in x for x in diag["issues"])
    assert any("TSLA" in x and "MAX_VAR_CAP" in x for x in diag["issues"])
    assert "TSLA (TRIM)" in diag["committee_flagged"]


def test_auto_portfolio_chat_advisor_answers_diagnostics_and_backing(tmp_path: Path):
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True)
    (j_dir / "blocked_trades.jsonl").write_text(
        json.dumps({"symbol": "AMD", "side": "BUY", "rule": "LIQUIDITY_FLOOR", "rejection_reason": "ADV below min"}) + "\n",
        encoding="utf-8",
    )
    advisor = AutoPortfolioChatAdvisor(project_dir=str(tmp_path))

    err_res = advisor.reply("Where did things go wrong?", active_ticker="NVDA", use_llm=False)
    assert "AMD" in err_res["answer"]
    assert "LIQUIDITY_FLOOR" in err_res["answer"]
    assert err_res["provider"] == "Deterministic Diagnostic Engine"

    back_res = advisor.reply("Who backs your reasoning?", active_ticker="NVDA", use_llm=False)
    assert "CrossAssetRiskOfficer" in back_res["answer"]
    assert "AIPortfolioCommittee" in back_res["answer"]


def test_voice_desk_agent_routes_commands_and_chat(tmp_path: Path):
    agent = VoiceDeskAgent(project_dir=str(tmp_path))
    navs = ["Executive Summary", "Intrinsic Valuation (DCF)", "Regulatory Filings & Alerts", "My Portfolio & Positions"]

    nav_res = agent.handle_utterance("open dcf for NVDA", watchlist=["NVDA", "MSFT"], nav_choices=navs, use_llm=False)
    assert nav_res["intent"] == "NAVIGATE"
    assert nav_res["navigate_to"] == "Intrinsic Valuation (DCF)"
    assert nav_res["set_ticker"] == "NVDA"

    split_res = agent.handle_utterance("switch to split view", nav_choices=navs, use_llm=False)
    assert split_res["intent"] == "SET_LAYOUT"
    assert split_res["set_layout"] == "Split View"

    single_res = agent.handle_utterance("go back to single screen", nav_choices=navs, use_llm=False)
    assert single_res["intent"] == "SET_LAYOUT"
    assert single_res["set_layout"] == "Single Screen"

    chat_res = agent.handle_utterance("What should we do next?", active_ticker="NVDA", nav_choices=navs, use_llm=False)
    assert chat_res["intent"] == "CHAT"
    assert "Meridian Portfolio Brief" in chat_res["reply"]


def test_voice_desk_agent_meridian_thesis_and_trade_execution(tmp_path: Path):
    class _FakeEngine:
        def __init__(self):
            self.orders = []

        def execute_trade(self, **kwargs):
            self.orders.append(kwargs)
            return True, f"Filled {kwargs['side']} {kwargs['quantity']} {kwargs['symbol']} @ ${kwargs['price']:.2f}", {}

    fake_engine = _FakeEngine()
    agent = VoiceDeskAgent(
        project_dir=str(tmp_path),
        price_resolver=lambda sym: 140.5 if sym == "NVDA" else 250.0,
        trade_engine=fake_engine,
    )
    navs = ["Executive Summary", "Intrinsic Valuation (DCF)"]

    buy_res = agent.handle_utterance("Meridian, invest in NVDA 15 shares", watchlist=["NVDA", "TSLA"], nav_choices=navs, use_llm=False)
    assert buy_res["intent"] == "EXECUTE_TRADE"
    assert buy_res["trade_result"]["ok"] is True
    assert fake_engine.orders[-1]["side"] == "BUY"
    assert fake_engine.orders[-1]["quantity"] == 15.0
    assert "Meridian Voice Long Invest" in fake_engine.orders[-1]["strategy_type"]

    short_res = agent.handle_utterance("Meridian, short this stock", active_ticker="TSLA", watchlist=["NVDA", "TSLA"], nav_choices=navs, use_llm=False)
    assert short_res["intent"] == "EXECUTE_TRADE"
    assert short_res["trade_result"]["ok"] is True
    assert fake_engine.orders[-1]["symbol"] == "TSLA"
    assert fake_engine.orders[-1]["side"] == "SELL"

    why_res = agent.handle_utterance("Meridian, tell me why you invested in NVDA", watchlist=["NVDA", "TSLA"], nav_choices=navs, use_llm=False)
    assert why_res["intent"] == "EXPLAIN_THESIS"
    assert "Meridian Strategy & Thesis for `NVDA`" in why_res["reply"]


def test_voice_desk_agent_limit_orders_research_gate_and_bypass(tmp_path: Path):
    class _FakeEngine:
        def __init__(self):
            self.orders = []

        def execute_trade(self, **kwargs):
            self.orders.append(kwargs)
            return True, f"Working LIMIT {kwargs['side']} {kwargs['quantity']} {kwargs['symbol']}", {}

    fake_engine = _FakeEngine()

    # 1. Guided trade (default): research passes -> registers limit buy at 135 & sell target at 160
    guided_agent = VoiceDeskAgent(
        project_dir=str(tmp_path),
        price_resolver=lambda sym: 140.0,
        trade_engine=fake_engine,
        scorecard_fn=lambda sym: {"Score": 82, "Signal": "STRONG BUY", "Operating Margin": "62%", "Debt/Equity": "0.4"},
    )
    ok_res = guided_agent.handle_utterance(
        "Meridian, buy 20 shares of NVDA at 135 and sell at 160",
        watchlist=["NVDA", "TSLA"],
        use_llm=False,
    )
    assert ok_res["intent"] == "EXECUTE_TRADE"
    assert ok_res["research_check"]["passed"] is True
    assert fake_engine.orders[-1]["order_type"] == "limit"
    assert fake_engine.orders[-1]["limit_price"] == 135.0
    assert fake_engine.orders[-1]["take_profit_price"] == 160.0
    assert fake_engine.orders[-1]["queue_unfilled_limit"] is True

    # 2. Guided trade when research flags weak fundamentals -> pauses trade (RESEARCH_HOLD)
    cautious_agent = VoiceDeskAgent(
        project_dir=str(tmp_path),
        price_resolver=lambda sym: 250.0,
        trade_engine=fake_engine,
        scorecard_fn=lambda sym: {"Score": 25, "Signal": "WEAK", "Operating Margin": "3%", "Debt/Equity": "3.1"},
    )
    hold_res = cautious_agent.handle_utterance(
        "Meridian, buy TSLA at 240 and sell at 280",
        watchlist=["NVDA", "TSLA"],
        use_llm=False,
    )
    assert hold_res["intent"] == "RESEARCH_HOLD"
    assert hold_res["research_check"]["passed"] is False
    assert "skip research" in hold_res["reply"].lower()

    # 3. Direct bypass ("don't need to do research") -> skips research and routes straight to engine
    bypass_res = cautious_agent.handle_utterance(
        "Meridian, you don't need to do research on TSLA, just buy 5 shares at 240 and sell at 280",
        watchlist=["NVDA", "TSLA"],
        use_llm=False,
    )
    assert bypass_res["intent"] == "EXECUTE_TRADE"
    assert bypass_res["research_check"] is None
    assert fake_engine.orders[-1]["symbol"] == "TSLA"
    assert fake_engine.orders[-1]["limit_price"] == 240.0
    assert fake_engine.orders[-1]["take_profit_price"] == 280.0
    assert fake_engine.orders[-1]["quantity"] == 5.0


def test_voice_desk_agent_zero_latency_ui_navigation_click_scroll_and_global_app():
    from streamlit.testing.v1 import AppTest
    import streamlit as st

    agent = VoiceDeskAgent()
    navs = [
        "Executive Summary",
        "Autonomous Research Studio",
        "Quant Lab",
        "Desk Risk & Attribution (V2)",
        "Regulatory Filings & Alerts",
    ]

    r1 = agent.handle_utterance("Meridian, open research tab and do research on NVDA", watchlist=["NVDA", "AAPL"], nav_choices=navs, use_llm=False)
    assert r1["intent"] == "NAVIGATE"
    assert r1["navigate_to"] == "Autonomous Research Studio"
    assert r1["set_ticker"] == "NVDA"
    assert r1["latency_ms"] < 50.0

    r2 = agent.handle_utterance("Meridian, show me a Monte Carlo scenario for AAPL", watchlist=["NVDA", "AAPL"], nav_choices=navs, use_llm=False)
    assert r2["intent"] == "NAVIGATE"
    assert r2["navigate_to"] == "Quant Lab"
    assert r2["set_ticker"] == "AAPL"
    assert r2["ui_action"] == {"type": "click", "target": "Monte Carlo"}
    assert r2["latency_ms"] < 50.0

    r3 = agent.handle_utterance("scroll down", nav_choices=navs, use_llm=False)
    assert r3["intent"] == "UI_ACTION"
    assert r3["ui_action"] == {"type": "scroll", "direction": "down"}

    r4 = agent.handle_utterance("click Refresh", nav_choices=navs, use_llm=False)
    assert r4["intent"] == "UI_ACTION"
    assert r4["ui_action"] == {"type": "click", "target": "Refresh"}

    # Verify global command bar works from a non-home tab in AppTest
    for dg in (getattr(st, "sidebar", None), getattr(st, "_main", None)):
        if dg is not None and hasattr(dg, "_form_data"):
            dg._form_data = None
    dash_path = str(Path(__file__).resolve().parent.parent / "dashboard.py")
    at = AppTest.from_file(dash_path, default_timeout=60)
    at.run()
    assert not at.exception
    at.sidebar.radio[0].set_value("Regulatory Filings & Alerts").run()
    assert not at.exception
    at.text_input(key="global_cmd_bar_input").set_value("Meridian, open dcf for AAPL").run()
    assert not at.exception


def test_dashboard_apptest_split_view_fundamental_and_chat():
    from streamlit.testing.v1 import AppTest
    import streamlit as st

    for dg in (getattr(st, "sidebar", None), getattr(st, "_main", None)):
        if dg is not None and hasattr(dg, "_form_data"):
            dg._form_data = None

    dash_path = str(Path(__file__).resolve().parent.parent / "dashboard.py")
    at = AppTest.from_file(dash_path, default_timeout=60)
    at.run()
    assert not at.exception

    # Switch to Split View and verify no exceptions
    at.selectbox(key="workspace_layout_select").set_value("Split View").run()
    assert not at.exception

    # Switch to Fundamental Analysis (Intrinsic Valuation DCF) while in Split View
    at.sidebar.radio[0].set_value("Intrinsic Valuation (DCF)").run()
    assert not at.exception
    md_text = "\n".join(getattr(m, "value", "") for m in list(at.markdown))
    assert "Intrinsic Valuation Model (DCF)" in md_text

    # Verify Back button restores the exact last page opened (Executive Summary)
    at.button(key="global_nav_back_btn").click().run()
    assert not at.exception
    assert at.session_state["active_page"] == "Executive Summary"

    # Verify Workflow Preset ("Deep Research") routes to DCF + Split View
    at.button(key="preset_deep_research").click().run()
    assert not at.exception
    assert at.session_state["active_page"] == "Intrinsic Valuation (DCF)"
    assert at.session_state["workspace_layout"] == "Split View"


def test_voice_hey_meridian_coverage_take_trade_go_back_and_stt_helper():
    from agents.voice_agent import transcribe_voice_audio_bytes
    from tools.paper_trading import PaperTradingEngine

    agent = VoiceDeskAgent(
        price_resolver=lambda sym: 141.50,
        trade_engine=PaperTradingEngine(),
        scorecard_fn=lambda sym: {
            "score": 82.0,
            "signal": "BULLISH",
            "op_margin": 0.61,
            "debt_to_equity": 0.15,
            "dossier_count": 1,
        },
    )
    navs = [
        "Executive Summary",
        "Coverage & Screening",
        "Intrinsic Valuation (DCF)",
        "Autonomous Research Studio",
        "Regulatory Filings & Alerts",
    ]

    r_cov = agent.handle_utterance("Hey Meridian, go to coverage and screening", nav_choices=navs, use_llm=False)
    assert r_cov["intent"] == "NAVIGATE"
    assert r_cov["navigate_to"] == "Coverage & Screening"
    assert r_cov["latency_ms"] < 50.0

    r_take = agent.handle_utterance("take me to coverage and screening", nav_choices=navs, use_llm=False)
    assert r_take["intent"] == "NAVIGATE"
    assert r_take["navigate_to"] == "Coverage & Screening"

    r_back = agent.handle_utterance("Meridian, go back", nav_choices=navs, use_llm=False)
    assert r_back["intent"] == "GO_BACK"
    assert r_back["go_back"] is True

    empty_stt = transcribe_voice_audio_bytes(b"")
    assert empty_stt["ok"] is False

    # Sector & compound routing tests
    r_pharma = agent.handle_utterance(
        "I told Meridian to go to coverage screening sector and to research studio to do a research on pharmaceutical sector",
        nav_choices=navs,
        use_llm=False,
    )
    assert r_pharma["intent"] == "NAVIGATE"
    assert r_pharma["navigate_to"] == "Autonomous Research Studio"
    assert r_pharma["set_ticker"] == "LLY"
    assert r_pharma["trigger_research"] is True
    assert r_pharma["sector_context"]["sector_name"] == "Pharmaceuticals"
    assert "LLY" in r_pharma["sector_context"]["tickers"]

    r_cov_sec = agent.handle_utterance(
        "Can you take me to coverage screening sector for semiconductors",
        nav_choices=navs,
        use_llm=False,
    )
    assert r_cov_sec["intent"] == "NAVIGATE"
    assert r_cov_sec["navigate_to"] == "Coverage & Screening"
    assert r_cov_sec["sector_context"]["sector_name"] == "Semiconductors"
    assert r_cov_sec["set_ticker"] == "NVDA"

    r_co = agent.handle_utterance("Research Eli Lilly", nav_choices=navs, use_llm=False)
    assert r_co["navigate_to"] == "Autonomous Research Studio"
    assert r_co["set_ticker"] == "LLY"
    assert r_co["trigger_research"] is True

    # Portfolio position, invested capital, cash, leverage, & help command tests
    r_port = agent.handle_utterance(
        "Meridian, what is our current position and how much money we have invested and what is cash position and leverage?",
        nav_choices=navs,
        use_llm=False,
    )
    assert r_port["intent"] == "PORTFOLIO_STATUS"
    assert "Portfolio Equity" in r_port["reply"]
    assert "Invested Capital" in r_port["reply"]
    assert "Cash Position" in r_port["reply"]
    assert "Leverage" in r_port["reply"]
    assert "Open Positions" in r_port["reply"]
    assert r_port["latency_ms"] < 150.0

    r_help = agent.handle_utterance("Tell me all commands I can ask for", nav_choices=navs, use_llm=False)
    assert r_help["intent"] == "HELP"
    assert "Portfolio & Diagnostics" in r_help["reply"]

    r_act = agent.handle_utterance("Hey Meridian, activate", nav_choices=navs, use_llm=False)
    assert r_act["intent"] == "ACTIVATE"
    assert "Hey Meridian activated" in r_act["reply"]


def test_voice_full_20_tab_sweep_and_invested_amount_queries():
    all_navs = [
        "Executive Summary",
        "Live Terminal (V3)",
        "My Portfolio & Positions",
        "Desk Risk & Attribution (V2)",
        "Coverage & Screening",
        "Market Terminal & Charts",
        "Chart Engine & Paper Desk",
        "Intrinsic Valuation (DCF)",
        "Autonomous Research Studio",
        "Sentiment & Conviction Agent",
        "Watchlist Screener",
        "Backtesting & Attribution",
        "Financial Copilot",
        "Meridian Multi-Asset Desk",
        "Portfolio Construction Lab",
        "Quant Lab",
        "Supply Chain & Logistics Risk",
        "Interactive 3D Pipeline Map",
        "Investment Decision Journal",
        "Regulatory Filings & Alerts",
    ]
    agent = VoiceDeskAgent()

    tab_cases = [
        ("Go to Executive Summary", "Executive Summary"),
        ("Open Terminal", "Live Terminal (V3)"),
        ("Go to My Portfolio", "My Portfolio & Positions"),
        ("Take me to Desk Risk & Attribution", "Desk Risk & Attribution (V2)"),
        ("Take me to Risk", "Desk Risk & Attribution (V2)"),
        ("Go to Coverage & Screening", "Coverage & Screening"),
        ("Show Market Terminal & Charts", "Market Terminal & Charts"),
        ("Open Paper Desk", "Chart Engine & Paper Desk"),
        ("Open Intrinsic Valuation", "Intrinsic Valuation (DCF)"),
        ("Go to Research Studio", "Autonomous Research Studio"),
        ("Open Sentiment", "Sentiment & Conviction Agent"),
        ("Open Watchlist Screener", "Watchlist Screener"),
        ("Go to Backtesting & Attribution", "Backtesting & Attribution"),
        ("Open Financial Copilot", "Financial Copilot"),
        ("Go to Multi-Asset Desk", "Meridian Multi-Asset Desk"),
        ("Open Portfolio Construction Lab", "Portfolio Construction Lab"),
        ("Open Quant Lab", "Quant Lab"),
        ("Open Supply Chain & Logistics Risk", "Supply Chain & Logistics Risk"),
        ("Open 3D Pipeline Map", "Interactive 3D Pipeline Map"),
        ("Open Decision Journal", "Investment Decision Journal"),
        ("Open Regulatory Filings", "Regulatory Filings & Alerts"),
    ]
    for phrase, expected in tab_cases:
        res = agent.handle_utterance(phrase, nav_choices=all_navs, use_llm=False)
        assert res["intent"] == "NAVIGATE", f"Failed intent for {phrase}: {res}"
        assert res["navigate_to"] == expected, f"Misrouted {phrase} -> {res['navigate_to']}"

    for pq in (
        "What is our invested amount?",
        "How much money is invested?",
        "What is the cash?",
        "What is our leverage?",
        "What is our current position and invested amount?",
    ):
        pres = agent.handle_utterance(pq, nav_choices=all_navs, use_llm=False)
        assert pres["intent"] == "PORTFOLIO_STATUS", f"Failed portfolio query {pq}: {pres}"
        assert "Invested Capital:" in pres["reply"]
        assert "Cash Position:" in pres["reply"]
        assert "Leverage:" in pres["reply"]

    # End-to-end AppTest check starting from Desk Risk & Attribution (V2)
    from streamlit.testing.v1 import AppTest
    import streamlit as st
    for dg in (getattr(st, "sidebar", None), getattr(st, "_main", None)):
        if dg is not None and hasattr(dg, "_form_data"):
            dg._form_data = None
    dash_path = str(Path(__file__).resolve().parent.parent / "dashboard.py")
    at = AppTest.from_file(dash_path, default_timeout=60)
    at.run()
    assert not at.exception
    at.sidebar.radio[0].set_value("Desk Risk & Attribution (V2)").run()
    assert not at.exception
    assert at.session_state["active_page"] == "Desk Risk & Attribution (V2)"

    def _submit_cmd(txt: str) -> None:
        at.text_input(key="global_cmd_bar_input").set_value(txt)
        go_btn = next(b for b in at.button if getattr(b, "label", "") == "Go")
        go_btn.click().run()

    # Asking invested amount should reply cleanly without misrouting
    _submit_cmd("What is our invested amount?")
    assert not at.exception
    assert "Invested Capital:" in (at.session_state["_voice_last_reply"] or "")

    # Asking Backtesting & Attribution must open Backtesting & Attribution (not Desk Risk)
    _submit_cmd("Go to Backtesting & Attribution")
    assert not at.exception
    assert at.session_state["active_page"] == "Backtesting & Attribution"

    # Asking Open Terminal must open Live Terminal (V3)
    _submit_cmd("Open Terminal")
    assert not at.exception
    assert at.session_state["active_page"] == "Live Terminal (V3)"
