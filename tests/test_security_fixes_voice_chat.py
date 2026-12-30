"""Regression tests for High/Medium security & runtime fixes in commit 9a519ea."""

from __future__ import annotations

import ast
import json
import math
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agents.voice_agent import VoiceDeskAgent, transcribe_voice_audio_bytes
from tools.auto_portfolio_chat import (
    collect_system_diagnostics,
    execute_voice_trade_command,
    run_pretrade_research_check,
)
from views import live_terminal_tab, market_overview_views

ROOT = Path(__file__).resolve().parent.parent


def _capture_live_terminal_keys(key_prefix: str) -> list[str]:
    captured: list[str] = []

    def _record_key(*args, **kwargs):
        if "key" in kwargs and kwargs["key"] is not None:
            captured.append(str(kwargs["key"]))
        return kwargs.get("value", 900) if "value" in kwargs else (kwargs.get("options", [900])[0] if "options" in kwargs else False)

    fake_st = MagicMock()
    fake_st.session_state = {"meridian_v3_terminal_url": "http://127.0.0.1:8080"}
    fake_st.columns.side_effect = lambda spec: [nullcontext() for _ in spec]
    fake_st.text_input.side_effect = lambda *a, **kw: (captured.append(str(kw["key"])), kw.get("value", ""))[1]
    fake_st.selectbox.side_effect = lambda *a, **kw: (captured.append(str(kw["key"])), kw.get("options", [900])[0])[1]
    fake_st.button.side_effect = _record_key

    with (
        patch.object(live_terminal_tab, "st", fake_st),
        patch.object(
            live_terminal_tab,
            "probe_terminal_health",
            return_value={"online": False, "url": "http://127.0.0.1:8080", "status_code": None, "payload": {}, "error": "down"},
        ),
    ):
        live_terminal_tab.render_live_terminal_tab(active_ticker="NVDA", key_prefix=key_prefix)
    return captured


def test_render_live_terminal_tab_key_prefix_avoids_duplicate_keys():
    main_keys = _capture_live_terminal_keys("")
    dock_keys = _capture_live_terminal_keys("split_dock_")

    expected_base = {
        "meridian_v3_terminal_url_input",
        "meridian_v3_terminal_height",
        "meridian_v3_terminal_sync",
        "meridian_v3_start_live",
        "meridian_v3_start_sim",
    }
    assert set(main_keys) == expected_base
    assert set(dock_keys) == {f"split_dock_{k}" for k in expected_base}
    assert set(main_keys).isdisjoint(set(dock_keys))


@pytest.mark.parametrize(
    "scorecard,expected_passed",
    [
        ({"Verdict": "HIGH LEVERAGE ALERT", "Operating Margin": "8.0%", "Debt/Equity": "3.20x", "Balance Sheet": "-$25.00B Debt"}, False),
        ({"Verdict": "SELL", "Operating Margin": "2.0%", "Debt/Equity": "2.50x"}, False),
        ({"Verdict": "AVOID", "Operating Margin": "-5.0%", "Debt/Equity": "4.00x"}, False),
        ({"Verdict": "VERIFIED BUY", "Operating Margin": "62.0%", "Debt/Equity": "0.15x", "Balance Sheet": "+$20.00B Buffer"}, True),
        ({"Verdict": "BUY (MONITOR LEVERAGE)", "Operating Margin": "40.0%", "Debt/Equity": "1.20x"}, True),
        ({"Score": 82, "Signal": "STRONG BUY", "Operating Margin": "62%", "Debt/Equity": "0.4"}, True),
        ({"Score": 25, "Signal": "WEAK", "Operating Margin": "3%", "Debt/Equity": "3.1"}, False),
        ({"score": 82.0, "signal": "BULLISH", "op_margin": 0.61, "debt_to_equity": 0.15}, True),
        ({"score": 20.0, "signal": "BEARISH"}, False),
    ],
)
def test_run_pretrade_research_check_real_and_mock_schemas(tmp_path: Path, scorecard: dict, expected_passed: bool):
    res = run_pretrade_research_check(
        "XYZ",
        "BUY",
        project_dir=str(tmp_path),
        scorecard_fn=lambda sym: scorecard,
    )
    assert res["passed"] is expected_passed
    if not expected_passed:
        assert len(res["flags"]) >= 1


def test_execute_voice_trade_command_and_voice_agent_respect_kill_switch_and_validate_qty(tmp_path: Path, monkeypatch):
    class _FakeEngine:
        def __init__(self):
            self.orders = []

        def execute_trade(self, **kwargs):
            self.orders.append(kwargs)
            return True, "filled", {}

    fake_engine = _FakeEngine()

    # Invalid quantities rejected without calling broker/engine
    for bad_qty in (0, -5, float("nan"), float("inf"), float("-inf"), True, False, "abc"):
        res = execute_voice_trade_command(
            "NVDA",
            "BUY",
            quantity=bad_qty,  # type: ignore[arg-type]
            price_resolver=lambda sym: 140.0,
            engine=fake_engine,
        )
        assert res["ok"] is False
        assert "Invalid quantity" in res["message"]
    assert fake_engine.orders == []

    # Invalid non-finite limit/TP/SL prices rejected
    for kw in ({"limit_price": float("nan")}, {"take_profit_price": float("inf")}, {"stop_loss_price": -1.0}):
        res = execute_voice_trade_command("NVDA", "BUY", quantity=5, price_resolver=lambda sym: 140.0, engine=fake_engine, **kw)
        assert res["ok"] is False
    assert fake_engine.orders == []

    # Negative / zero shares in voice command rejected cleanly
    agent = VoiceDeskAgent(
        project_dir=str(tmp_path),
        price_resolver=lambda sym: 140.0,
        trade_engine=fake_engine,
        scorecard_fn=lambda sym: {"Verdict": "VERIFIED BUY"},
    )
    neg_res = agent.handle_utterance("Meridian, buy -5 shares of NVDA", watchlist=["NVDA"], use_llm=False)
    assert neg_res["trade_result"]["ok"] is False
    assert "Invalid quantity" in neg_res["trade_result"]["message"]
    zero_res = agent.handle_utterance("Meridian, buy 0 shares of NVDA", watchlist=["NVDA"], use_llm=False)
    assert zero_res["trade_result"]["ok"] is False
    assert "Invalid quantity" in zero_res["trade_result"]["message"]
    assert fake_engine.orders == []

    # Kill switch blocks both execute_voice_trade_command and VoiceDeskAgent
    monkeypatch.setenv("TRADING_KILL_SWITCH", "true")
    ks_direct = execute_voice_trade_command(
        "NVDA",
        "BUY",
        quantity=5,
        price_resolver=lambda sym: 140.0,
        engine=fake_engine,
    )
    assert ks_direct["ok"] is False
    assert "kill switch" in ks_direct["message"].lower()

    ks_voice = agent.handle_utterance("Meridian, skip research and buy 5 shares of NVDA", watchlist=["NVDA"], use_llm=False)
    assert ks_voice["trade_result"]["ok"] is False
    assert "kill switch" in ks_voice["trade_result"]["message"].lower()
    assert fake_engine.orders == []


def test_transcribe_voice_audio_bytes_does_not_probe_sys_executable_parent_env(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    src = (ROOT / "agents" / "voice_agent.py").read_text(encoding="utf-8")
    assert "sys.executable" not in src

    res = transcribe_voice_audio_bytes(b"RIFFfake")
    # Regardless of whether the repo's own .env has a key, no sys.executable lookup occurred.
    assert isinstance(res, dict)
    assert "ok" in res


def test_collect_system_diagnostics_respects_project_dir_and_vercel_env_alias(tmp_path: Path, monkeypatch):
    # 1. Non-default project_dir without paper_portfolio.json must NOT call global get_paper_trading_engine()
    with patch("tools.auto_portfolio_chat.get_paper_trading_engine", side_effect=AssertionError("global engine called")):
        diag_empty = collect_system_diagnostics(project_dir=str(tmp_path), active_ticker="NVDA")
    assert diag_empty["portfolio"]["total_equity"] == 0.0
    assert diag_empty["portfolio"]["position_count"] == 0
    assert not (tmp_path / "journal" / "paper_portfolio.json").exists()

    # 2. Non-default project_dir WITH paper_portfolio.json loads strictly that file
    j_dir = tmp_path / "journal"
    j_dir.mkdir(parents=True, exist_ok=True)
    custom_pf = {
        "cash_balance": 42000.0,
        "initial_cash": 50000.0,
        "positions": [
            {
                "symbol": "TESTCO",
                "side": "BUY",
                "quantity": 10.0,
                "entry_price": 100.0,
                "current_price": 110.0,
                "unrealized_pnl_pct": 10.0,
            }
        ],
    }
    (j_dir / "paper_portfolio.json").write_text(json.dumps(custom_pf), encoding="utf-8")
    monkeypatch.delenv("AI_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("VERCEL_AI_GATEWAY_API_KEY", "dummy-vercel-key")

    with patch("tools.auto_portfolio_chat.get_paper_trading_engine", side_effect=AssertionError("global engine called")):
        diag_custom = collect_system_diagnostics(project_dir=str(tmp_path), active_ticker="TESTCO")

    assert diag_custom["portfolio"]["position_count"] == 1
    assert diag_custom["portfolio"]["positions"][0]["symbol"] == "TESTCO"
    assert diag_custom["integrations"]["vercel_gateway"] is True
    assert not math.isnan(diag_custom["portfolio"]["total_equity"])


def test_dashboard_security_hardening_static_checks():
    dash_src = (ROOT / "dashboard.py").read_text(encoding="utf-8")
    tree = ast.parse(dash_src)
    assert tree is not None

    # 1. ?voice_cmd= must stage into voice_pending_cmd and NOT auto-execute inside the query_params branch
    qp_idx = dash_src.index('st.query_params.get("voice_cmd")')
    qp_block = dash_src[qp_idx : qp_idx + 600]
    assert 'st.session_state["voice_pending_cmd"] = _q_voice' in qp_block
    assert "handle_utterance" not in qp_block

    # 2. _cmd_sym, _cmd_src_str, _cmd_ts_str, _cmd_c_sym must be HTML escaped
    for var in ("_cmd_sym", "_cmd_src_str", "_cmd_ts_str", "_cmd_c_sym"):
        assert f"html.escape(str({var}))" in dash_src

    # 3. <script> JSON payloads must escape closing tags
    assert 'json.dumps(_tts_clean[:600]).replace("</", "<\\\\/")' in dash_src
    assert 'json.dumps(_pending_ui_act).replace("</", "<\\\\/")' in dash_src

    # 4. Split View companion dock passes distinct key_prefix to render_live_terminal_tab
    assert 'render_live_terminal_tab(active_ticker=active_sym, key_prefix="split_dock_")' in dash_src


def test_market_overview_views_escapes_html_fields(tmp_path: Path):
    evil_sym = "<script>alert(1)</script>"
    reports_root = tmp_path / "reports"
    real_report_dir = reports_root / "SAFE_20260101"
    real_report_dir.mkdir(parents=True)
    (real_report_dir / "final_report.md").write_text("# report", encoding="utf-8")

    # Use a mocked DirEntry so illegal Windows filename chars (<, >) can still be tested.
    fake_entry = MagicMock()
    fake_entry.name = "EVIL<b>_20260101"
    fake_entry.path = str(real_report_dir)
    fake_entry.is_dir.return_value = True
    fake_stat = MagicMock()
    fake_stat.st_mtime = 1700000000.0
    fake_entry.stat.return_value = fake_stat

    html_chunks: list[str] = []
    fake_st = MagicMock()
    fake_st.session_state = {"active_ticker": evil_sym, "watchlist": [evil_sym]}
    fake_st.columns.side_effect = lambda spec: [nullcontext() for _ in (range(spec) if isinstance(spec, int) else spec)]
    fake_st.container.side_effect = lambda **kw: nullcontext()
    fake_st.button.return_value = False
    fake_st.selectbox.return_value = evil_sym
    fake_st.number_input.return_value = 10

    def _capture_md(body, *args, **kwargs):
        if kwargs.get("unsafe_allow_html"):
            html_chunks.append(str(body))

    fake_st.markdown.side_effect = _capture_md

    fake_engine = MagicMock()
    fake_engine.load_portfolio.return_value = {
        "cash_balance": 100000.0,
        "total_equity": 100000.0,
        "total_invested": 0.0,
        "net_return_dollar": 0.0,
        "portfolio_return_pct": 0.0,
    }

    ctx = {
        "PROJECT_DIR": str(tmp_path),
        "_render_stock_liquidity_strip": lambda *a, **kw: None,
        "render_tab_info_guide": lambda **kw: None,
    }

    with (
        patch.object(market_overview_views, "st", fake_st),
        patch.object(market_overview_views, "get_paper_trading_engine", return_value=fake_engine),
        patch.object(market_overview_views.os, "scandir", return_value=[fake_entry]),
    ):
        market_overview_views.render_executive_summary(ctx)

    joined = "\n".join(html_chunks)
    assert "<script>alert(1)</script>" not in joined
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in joined
    assert "EVIL<b>" not in joined
    assert "EVIL&lt;b&gt;" in joined

    src = (ROOT / "views" / "market_overview_views.py").read_text(encoding="utf-8")
    assert "html.escape(str(active_sym))" in src
    assert "html.escape(str(latest_date))" in src
    assert "html.escape(str(ticker_label))" in src
    assert "html.escape(str(updated))" in src
