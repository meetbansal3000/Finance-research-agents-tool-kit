"""Offline unit tests for Phase 10C Hardened Read-Only MCP Terminal Tools."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Dict

from connectors import mcp_server
from terminal.config import TerminalConfig
from terminal.providers.base import MacroSnapshot, OHLCVBar
from terminal.research_bridge import ResearchBridge

NEW_READONLY_MCP_TOOLS = (
    "meridian_get_desk_risk_state",
    "meridian_get_market_bars",
    "meridian_get_sec_financials",
    "meridian_get_macro_snapshot",
    "meridian_get_research_signal",
    "meridian_get_promotion_scorecard",
)

FORBIDDEN_EXEC_AND_WRITE_CALLS = {
    "place_order",
    "execute_paper_trade",
    "close_paper_position",
    "handle_execute_paper_trade",
    "handle_close_paper_position",
    "get_paper_trading_engine",
    "save_portfolio",
    "save_promotion_scorecard",
    "write_text",
    "write_bytes",
}


def test_mcp_tools_list_includes_all_six_readonly_meridian_tools() -> None:
    resp = mcp_server.process_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    tools = resp["result"]["tools"]
    names = {t["name"] for t in tools}
    for expected in NEW_READONLY_MCP_TOOLS:
        assert expected in names, f"Missing MCP tool: {expected}"


def test_mcp_all_six_tools_dispatch_and_process_message_offline(tmp_path: Path, monkeypatch) -> None:
    # 1. Prepare temp portfolio, temp journal, and temp SQLite PIT research DB
    journal_dir = tmp_path / "journal"
    reports_dir = tmp_path / "reports"
    journal_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    pf_path = journal_dir / "paper_portfolio.json"
    pf_path.write_text(
        json.dumps(
            {
                "initial_cash": 100_000.0,
                "cash_balance": 75_000.0,
                "total_equity": 100_000.0,
                "total_unrealized_pnl": 0.0,
                "total_realized_pnl": 0.0,
                "positions": [
                    {
                        "position_id": "pos-1",
                        "symbol": "SPY",
                        "side": "BUY",
                        "quantity": 50,
                        "entry_price": 500.0,
                        "current_price": 500.0,
                    }
                ],
                "open_orders": [],
                "closed_trades": [],
                "brokerage_events": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    pf_sha_before = hashlib.sha256(pf_path.read_bytes()).hexdigest()

    cache_db = tmp_path / "terminal_cache.db"
    cfg = TerminalConfig(
        cache_db=cache_db,
        alpaca_api_key="",
        alpaca_secret_key="",
        finnhub_api_key="",
        fred_api_key="",
    )
    monkeypatch.setattr(mcp_server, "get_terminal_config", lambda: cfg)

    # Seed PIT research DB using public offline ResearchBridge API
    rbridge = ResearchBridge(db_path=cache_db)
    asyncio.run(rbridge.run_research("AAPL", offline=True))

    # Guard: forbid ANY order execution or paper trading engine access during these 6 tools
    def _forbidden(*args, **kwargs):
        raise AssertionError("Order execution / portfolio mutation must NEVER be called by read-only MCP tools")

    monkeypatch.setattr(mcp_server, "handle_execute_paper_trade", _forbidden)
    monkeypatch.setattr(mcp_server, "handle_close_paper_position", _forbidden)
    monkeypatch.setattr(mcp_server, "get_paper_trading_engine", _forbidden)

    # Mock MarketHub, EdgarProvider, FredProvider so tests are 100% offline
    class FakeMarketHub:
        def __init__(self, **kwargs):
            pass

        async def get_bars(self, symbol: str, timeframe: str = "1D", limit: int = 60, sim: bool = False):
            return {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": [
                    OHLCVBar(
                        time=1766500000,
                        open=590.0,
                        high=595.0,
                        low=589.0,
                        close=594.0,
                        volume=1200000.0,
                        symbol=symbol,
                        timeframe=timeframe,
                    )
                ],
                "warnings": [],
                "source": "sim" if sim else "alpaca",
            }

    class FakeEdgarProvider:
        def __init__(self, **kwargs):
            pass

        async def get_financials(self, symbol: str, period: str = "annual", periods: int = 4):
            return {
                "symbol": symbol,
                "cik": "0000320193",
                "company_name": "Apple Inc.",
                "period": period,
                "statements": {
                    "income": {"rows": [{"label": "Revenue", "2025": 430100}]},
                    "balance": {"rows": [{"label": "Assets", "2025": 380000}]},
                    "cash_flow": {"rows": [{"label": "OCF", "2025": 126000}]},
                },
                "margins": {"2025": {"operating_margin_pct": 32.0}},
                "yoy_growth": {"2025": {"revenue_yoy_pct": 10.0}},
                "warnings": [],
                "source": "edgartools",
            }

    class FakeFredProvider:
        def __init__(self, **kwargs):
            pass

        async def get_macro_snapshot(self, days: int = 90):
            return MacroSnapshot(
                as_of="2026-12-23",
                yield_curve=[{"tenor": "2Y", "rate": 4.2}, {"tenor": "10Y", "rate": 4.4}],
                t10y2y=0.20,
                vix=16.5,
                dgs3mo=4.42,
                fed_funds=4.33,
                history=[{"date": "2026-12-23", "VIXCLS": 16.5, "T10Y2Y": 0.20}],
                warnings=[],
            )

    monkeypatch.setattr(mcp_server, "MarketHub", FakeMarketHub)
    monkeypatch.setattr(mcp_server, "EdgarProvider", FakeEdgarProvider)
    monkeypatch.setattr(mcp_server, "FredProvider", FakeFredProvider)

    invocations: list[tuple[str, Dict[str, Any]]] = [
        ("meridian_get_desk_risk_state", {"portfolio_file": str(pf_path)}),
        ("meridian_get_market_bars", {"symbol": "SPY", "timeframe": "1D", "limit": 10}),
        ("meridian_get_sec_financials", {"symbol": "AAPL"}),
        ("meridian_get_macro_snapshot", {"days": 30}),
        ("meridian_get_research_signal", {"symbol": "AAPL", "db_path": str(cache_db)}),
        ("meridian_get_promotion_scorecard", {"journal_dir": str(journal_dir), "reports_dir": str(reports_dir)}),
    ]

    for idx, (tool_name, args) in enumerate(invocations, start=10):
        # Test dispatch_tool directly
        direct = mcp_server.dispatch_tool(tool_name, args)
        assert isinstance(direct, dict)
        assert direct.get("read_only") is True
        json.dumps(direct)  # Must be strictly JSON-serializable

        # Test full JSON-RPC process_message("tools/call")
        rpc_resp = mcp_server.process_message(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            }
        )
        assert rpc_resp is not None
        assert rpc_resp["result"]["isError"] is False
        parsed = json.loads(rpc_resp["result"]["content"][0]["text"])
        assert parsed["read_only"] is True

    # Spot-check domain fields on each tool
    desk = mcp_server.dispatch_tool("meridian_get_desk_risk_state", {"portfolio_file": str(pf_path)})
    assert desk["equity"] == 100_000.0
    assert isinstance(desk["risk_telemetry"], dict)
    assert "macro_throttle" in desk["risk_telemetry"]

    bars = mcp_server.dispatch_tool("meridian_get_market_bars", {"symbol": "SPY", "timeframe": "1D", "limit": 10})
    assert bars["count"] == 1
    assert bars["bars"][0]["close"] == 594.0

    sec = mcp_server.dispatch_tool("meridian_get_sec_financials", {"symbol": "AAPL"})
    assert sec["available"] is True
    assert sec["summary"]["latest_margin_period"] == "2025"

    macro = mcp_server.dispatch_tool("meridian_get_macro_snapshot", {"days": 30})
    assert macro["vix"] == 16.5
    assert macro["spreads"]["curve_inverted"] is False
    assert macro["history_count"] == 1

    rsig = mcp_server.dispatch_tool("meridian_get_research_signal", {"symbol": "AAPL", "db_path": str(cache_db)})
    assert rsig["available"] is True
    assert rsig["ledger_hash_valid"] is True
    assert rsig["recent_count"] == 1

    promo = mcp_server.dispatch_tool(
        "meridian_get_promotion_scorecard",
        {"journal_dir": str(journal_dir), "reports_dir": str(reports_dir)},
    )
    assert "paper_shadow" in promo
    assert promo["paper_shadow"]["status"] in ("READY", "IN_PROGRESS", "BLOCKED")

    # Verify running sync dispatch_tool from INSIDE an active asyncio loop works safely
    async def _inside_loop():
        return mcp_server.dispatch_tool("meridian_get_macro_snapshot", {"days": 5})

    loop_res = asyncio.run(_inside_loop())
    assert loop_res["vix"] == 16.5

    # Verify zero mutations to portfolio file or creation of scorecard files in journal_dir
    assert hashlib.sha256(pf_path.read_bytes()).hexdigest() == pf_sha_before
    assert not (journal_dir / "promotion_scorecard.json").exists()


def test_mcp_six_tools_offline_graceful_degradation(tmp_path: Path, monkeypatch) -> None:
    cfg = TerminalConfig(cache_db=tmp_path / "missing_cache.db")
    monkeypatch.setattr(mcp_server, "get_terminal_config", lambda: cfg)

    class FailingProvider:
        def __init__(self, **kwargs):
            pass

        async def get_bars(self, *args, **kwargs):
            raise RuntimeError("offline network")

        async def get_financials(self, *args, **kwargs):
            raise RuntimeError("sec unreachable")

        async def get_macro_snapshot(self, *args, **kwargs):
            raise RuntimeError("fred unreachable")

    class FailingDeskBridge:
        def __init__(self, **kwargs):
            pass

        def get_desk_state(self):
            raise RuntimeError("disk error")

    monkeypatch.setattr(mcp_server, "MarketHub", FailingProvider)
    monkeypatch.setattr(mcp_server, "EdgarProvider", FailingProvider)
    monkeypatch.setattr(mcp_server, "FredProvider", FailingProvider)
    monkeypatch.setattr(mcp_server, "DeskBridge", FailingDeskBridge)

    # 1. Desk risk state degrades gracefully
    r1 = mcp_server.dispatch_tool("meridian_get_desk_risk_state", {})
    assert r1["read_only"] is True
    assert len(r1["warnings"]) >= 1

    # 2. Market bars degrades gracefully
    r2 = mcp_server.dispatch_tool("meridian_get_market_bars", {"symbol": "SPY"})
    assert r2["bars"] == []
    assert len(r2["warnings"]) >= 1

    # 3. SEC financials degrades gracefully
    r3 = mcp_server.dispatch_tool("meridian_get_sec_financials", {"symbol": "AAPL"})
    assert r3["available"] is False
    assert len(r3["warnings"]) >= 1

    # 4. Macro snapshot degrades gracefully
    r4 = mcp_server.dispatch_tool("meridian_get_macro_snapshot", {})
    assert r4["vix"] is None
    assert len(r4["warnings"]) >= 1

    # 5. Research signal degrades gracefully WITHOUT creating a missing DB file
    missing_db = tmp_path / "does_not_exist.db"
    r5 = mcp_server.dispatch_tool("meridian_get_research_signal", {"symbol": "AAPL", "db_path": str(missing_db)})
    assert r5["available"] is False
    assert len(r5["warnings"]) >= 1
    assert not missing_db.exists()

    # 6. Promotion scorecard degrades gracefully if evaluator raises
    def _boom(**kwargs):
        raise RuntimeError("scorecard unavailable")

    monkeypatch.setattr(mcp_server, "evaluate_promotion_scorecard", _boom)
    r6 = mcp_server.dispatch_tool("meridian_get_promotion_scorecard", {"journal_dir": str(tmp_path / "empty_j")})
    assert r6["read_only"] is True
    assert len(r6["warnings"]) >= 1


def test_ast_readonly_guard_on_new_meridian_mcp_tools() -> None:
    """AST static check: zero order-execution or portfolio file-write calls inside the 6 new MCP tools."""
    src_path = Path(mcp_server.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))

    target_funcs = {
        "handle_meridian_get_desk_risk_state",
        "handle_meridian_get_market_bars",
        "handle_meridian_get_sec_financials",
        "handle_meridian_get_macro_snapshot",
        "handle_meridian_get_research_signal",
        "handle_meridian_get_promotion_scorecard",
        "_evaluate_paper_shadow_readonly",
    }

    found_funcs: set[str] = set()
    violations: list[str] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in target_funcs:
            found_funcs.add(node.name)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    callee = ""
                    if isinstance(sub.func, ast.Name):
                        callee = sub.func.id
                    elif isinstance(sub.func, ast.Attribute):
                        callee = sub.func.attr

                    if callee in FORBIDDEN_EXEC_AND_WRITE_CALLS:
                        violations.append(f"{node.name}:{sub.lineno} calls forbidden '{callee}'")

                    if callee == "open":
                        # Check for write/append modes if open() were ever used
                        for arg in sub.args[1:]:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                if any(m in arg.value for m in ("w", "a", "x", "+")):
                                    violations.append(f"{node.name}:{sub.lineno} opens file with write mode {arg.value!r}")
                        for kw in sub.keywords:
                            if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                                if any(m in kw.value.value for m in ("w", "a", "x", "+")):
                                    violations.append(f"{node.name}:{sub.lineno} opens file with write mode {kw.value.value!r}")

    assert found_funcs == target_funcs, f"Missing expected MCP handler functions: {target_funcs - found_funcs}"
    assert violations == [], "Read-only AST violations found:\n" + "\n".join(violations)
