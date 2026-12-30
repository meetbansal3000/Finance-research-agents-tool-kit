"""Offline unit tests for Phase 3: Meridian India/Kite UI tab, dashboard wiring, and Kite MCP tools."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from connectors import mcp_server
import views.india_kite_tab as kite_tab


class _MockKiteSessionError(RuntimeError):
    def __init__(self, message: str = "session expired; run `kite auth login`", error_type: str = "MissingSession"):
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.exit_code = 1


class _FakeKiteClientLive:
    def __init__(self) -> None:
        self.preview_calls: List[Dict[str, Any]] = []
        self.margin_calls: List[Any] = []
        self.charge_calls: List[Any] = []

    def is_installed(self) -> bool:
        return True

    def version(self) -> str:
        return "kite 0.6.1"

    def doctor(self, no_live: bool = False) -> Dict[str, Any]:
        return {
            "ok": True,
            "version": "0.6.1",
            "auth": {
                "api_key": "SECRET_SHOULD_BE_REDACTED",
                "user_id": {"present": True, "value": "AB1234"},
                "access_token": {"present": True, "value": "tok_secret_xyz"},
            },
            "api": {"checked": not no_live, "ok": True},
            "setup": [],
        }

    def get_holdings(self, mtf_only: bool = False) -> List[Dict[str, Any]]:
        rows = [
            {"tradingsymbol": "TCS", "exchange": "NSE", "quantity": 5, "mtf": {"quantity": 0}, "average_price": 3800.0, "last_price": 4050.0, "pnl": 1250.0},
            {"tradingsymbol": "INFY", "exchange": "NSE", "quantity": 10, "mtf": {"quantity": 4}, "average_price": 1450.0, "last_price": 1520.0, "pnl": 700.0},
        ]
        if mtf_only:
            return [r for r in rows if (r.get("mtf") or {}).get("quantity", 0) > 0]
        return rows

    def get_positions_raw(self, group_by: Optional[str] = None, include_groups: bool = False) -> Dict[str, Any]:
        return {
            "net": [{"tradingsymbol": "RELIANCE", "exchange": "NSE", "quantity": 2, "pnl": 180.0}],
            "day": [{"tradingsymbol": "RELIANCE", "exchange": "NSE", "quantity": 2, "pnl": 180.0}],
        }

    def get_positions(self) -> List[Dict[str, Any]]:
        return [{"tradingsymbol": "RELIANCE", "exchange": "NSE", "quantity": 2, "pnl": 180.0}]

    def get_margins(self, segment: Optional[str] = None) -> Dict[str, Any]:
        return {
            "equity": {"enabled": True, "net": 250000.0, "available": {"cash": 250000.0}},
            "commodity": {"enabled": True, "net": 50000.0},
        }

    def get_mf_holdings(self) -> List[Dict[str, Any]]:
        return [{"fund": "Parag Parikh Flexi Cap", "folio": "12345", "quantity": 100.0, "last_price": 82.5}]

    def get_mf_sips(self) -> List[Dict[str, Any]]:
        return [{"sip_id": "SIP001", "fund": "Nifty 50 Index", "status": "ACTIVE", "instalment_amount": 5000.0}]

    def preview_order(self, **kwargs: Any) -> Dict[str, Any]:
        self.preview_calls.append(kwargs)
        return {
            "dry_run": True,
            "method": "POST",
            "path": f"/orders/{kwargs.get('variety', 'regular')}",
            "body": kwargs,
        }

    def calculate_order_margins(self, orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        self.margin_calls.append(orders)
        return [{"tradingsymbol": orders[0]["tradingsymbol"], "total": 1500.0}]

    def calculate_order_charges(self, orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        self.charge_calls.append(orders)
        return [{"tradingsymbol": orders[0]["tradingsymbol"], "charges": {"total": 2.45, "stt": 1.5}}]

    def submit_order(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("submit_order must NEVER be called from UI or kite_order_dry_run MCP tool")


class _FakeKiteClientExpired:
    def is_installed(self) -> bool:
        return True

    def version(self) -> str:
        return "kite 0.6.1"

    def doctor(self, no_live: bool = False) -> Dict[str, Any]:
        return {
            "ok": False,
            "version": "0.6.1",
            "auth": {"user_id": {"present": False}, "access_token": {"present": False}},
            "setup": ["run `kite auth login`"],
        }

    def get_holdings(self, mtf_only: bool = False) -> List[Dict[str, Any]]:
        raise _MockKiteSessionError()

    def get_positions_raw(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise _MockKiteSessionError()

    def get_margins(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise _MockKiteSessionError()

    def preview_order(self, **kwargs: Any) -> Dict[str, Any]:
        raise _MockKiteSessionError()

    def calculate_order_margins(self, orders: List[Dict[str, Any]]) -> Any:
        raise _MockKiteSessionError()

    def calculate_order_charges(self, orders: List[Dict[str, Any]]) -> Any:
        raise _MockKiteSessionError()


class _FakeMarketServiceLive:
    def __init__(self, kite_client: Any = None) -> None:
        self.kite_client = kite_client

    def status(self) -> Dict[str, Any]:
        return {
            "installed": True,
            "version": "kite 0.6.1",
            "session_active": True,
            "mode": "Kite Live",
            "ist_market": {"is_open": True, "session": "REGULAR", "ist_time": "2026-12-29 11:30:00 IST"},
        }

    def get_quote(self, symbol: str) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "kite_symbol": "NSE:RELIANCE",
            "yf_symbol": "RELIANCE.NS",
            "last_price": 2950.50,
            "open": 2930.0,
            "high": 2965.0,
            "low": 2925.0,
            "prev_close": 2920.0,
            "change": 30.50,
            "change_pct": 1.04,
            "volume": 4500000,
            "currency": "INR",
            "source": "kite",
            "depth": {},
            "timestamp": "2026-12-29T11:30:00+05:30",
        }

    def get_batch_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        return {s: self.get_quote(s) for s in symbols}

    def search_instruments(self, query: str, exchange: Optional[str] = "NSE", limit: int = 20) -> List[Dict[str, Any]]:
        return [
            {"exchange": exchange or "NSE", "tradingsymbol": "TCS", "name": "Tata Consultancy Services Ltd", "instrument_token": 2953217}
        ]

    def get_option_chain(self, underlying: str = "NIFTY", expiry: Optional[str] = None, strikes: int = 10) -> Dict[str, Any]:
        return {
            "ok": True,
            "underlying": underlying,
            "expiry": expiry or "2026-12-31",
            "spot": 24150.25,
            "window_pcr": 1.12,
            "rows": [
                {
                    "strike": 24150.0,
                    "atm": True,
                    "call": {"instrument": "NFO:NIFTY26DEC24150CE", "last_price": 145.0, "bid": 144.5, "ask": 145.5, "oi": 250000},
                    "put": {"instrument": "NFO:NIFTY26DEC24150PE", "last_price": 132.0, "bid": 131.5, "ask": 132.5, "oi": 280000},
                }
            ],
        }


class _FakeMarketServiceFallback:
    def __init__(self, kite_client: Any = None) -> None:
        self.kite_client = kite_client

    def status(self) -> Dict[str, Any]:
        return {
            "installed": True,
            "version": "kite 0.6.1",
            "session_active": False,
            "mode": "yfinance 24/7 Fallback",
            "ist_market": {"is_open": False, "session": "CLOSED", "ist_time": "2026-12-29 20:00:00 IST"},
        }

    def get_quote(self, symbol: str) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "kite_symbol": "NSE:TCS",
            "yf_symbol": "TCS.NS",
            "last_price": 4012.75,
            "open": 4000.0,
            "high": 4030.0,
            "low": 3990.0,
            "prev_close": 3995.0,
            "change": 17.75,
            "change_pct": 0.44,
            "volume": 1800000,
            "currency": "INR",
            "source": "yfinance_india",
            "depth": {},
            "timestamp": "2026-12-29T15:30:00+05:30",
        }

    def search_instruments(self, query: str, exchange: Optional[str] = "NSE", limit: int = 20) -> List[Dict[str, Any]]:
        return [{"exchange": "NSE", "tradingsymbol": "INFY", "name": "Infosys Ltd", "instrument_token": 408065}]

    def get_option_chain(self, underlying: str = "NIFTY", expiry: Optional[str] = None, strikes: int = 10) -> Dict[str, Any]:
        return {
            "ok": False,
            "needs_login": True,
            "hint": "Run `kite auth login` in your terminal for live NFO/BFO option chains.",
            "underlying": underlying,
        }


# =============================================================================
# 1. views/india_kite_tab.py TESTS
# =============================================================================

def test_get_kite_ui_status_live_and_fallback():
    live_st = kite_tab.get_kite_ui_status(
        client=_FakeKiteClientLive(),
        market_service=_FakeMarketServiceLive(),
    )
    assert live_st["installed"] is True
    assert live_st["version"] == "kite 0.6.1"
    assert live_st["session_active"] is True
    assert live_st["mode"] == "Live Kite"
    assert live_st["ist_market"]["session"] == "REGULAR"
    assert live_st["login_hint"] == ""

    fb_st = kite_tab.get_kite_ui_status(
        client=_FakeKiteClientExpired(),
        market_service=_FakeMarketServiceFallback(),
    )
    assert fb_st["installed"] is True
    assert fb_st["session_active"] is False
    assert fb_st["mode"] == "24/7 Public NSE/BSE Fallback"
    assert fb_st["ist_market"]["session"] == "CLOSED"
    assert "kite auth login" in fb_st["login_hint"]


def test_india_kite_tab_helpers_and_dry_run_safety():
    # Watchlist dataframe formats INR cleanly
    wl_df = kite_tab.build_watchlist_dataframe(
        {"NSE:RELIANCE": {"kite_symbol": "NSE:RELIANCE", "last_price": 2950.5, "change_pct": 1.04, "volume": 4500000, "source": "kite"}},
        symbols=["NSE:RELIANCE"],
    )
    assert len(wl_df) == 1
    assert wl_df.iloc[0]["LTP (₹)"] == "₹2,950.50"
    assert wl_df.iloc[0]["Change %"] == "+1.04%"

    # Option chain dataframe maps ATM + Call/Put OI
    oc_df = kite_tab.build_option_chain_dataframe(_FakeMarketServiceLive().get_option_chain("NIFTY"))
    assert len(oc_df) == 1
    assert "★" in str(oc_df.iloc[0]["Strike"])
    assert oc_df.iloc[0]["Call OI"] == 250000
    assert oc_df.iloc[0]["Put OI"] == 280000

    # Dry-run order & charges helper never invokes submit_order
    fake_client = _FakeKiteClientLive()
    res = kite_tab.run_dry_run_order_and_charges(
        fake_client,
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        order_type="LIMIT",
        quantity=2,
        product="CNC",
        price=1500.0,
    )
    assert res["ok"] is True
    assert res["dry_run_only"] is True
    assert res["preview"]["dry_run"] is True
    assert len(fake_client.preview_calls) == 1
    assert len(fake_client.margin_calls) == 1
    assert len(fake_client.charge_calls) == 1

    # Expired session degrades gracefully without throwing
    res_exp = kite_tab.run_dry_run_order_and_charges(
        _FakeKiteClientExpired(),
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        order_type="LIMIT",
        quantity=1,
        price=1500.0,
    )
    assert res_exp["ok"] is False
    assert res_exp["dry_run_only"] is True
    assert len(res_exp["errors"]) == 3


def test_india_kite_tab_ast_has_no_confirm_or_password_inputs():
    src = Path(kite_tab.__file__).read_text(encoding="utf-8")
    assert "--confirm" not in src
    assert 'type="password"' not in src
    assert "type='password'" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr != "submit_order", "UI module must never call submit_order"
        if isinstance(node, ast.keyword) and node.arg == "confirm":
            if isinstance(node.value, ast.Constant) and node.value.value is True:
                raise AssertionError("UI module must never pass confirm=True")


def test_render_india_kite_tab_callable_and_smoke(monkeypatch: pytest.MonkeyPatch):
    assert callable(kite_tab.render_india_kite_tab)
    monkeypatch.setattr(
        kite_tab,
        "_cached_india_watchlist_quotes",
        lambda syms, mode: {s: _FakeMarketServiceFallback().get_quote(s) for s in syms},
    )
    res = kite_tab.render_india_kite_tab(
        client=_FakeKiteClientExpired(),
        market_service=_FakeMarketServiceFallback(),
    )
    assert res["rendered"] is True
    assert res["dry_run_only"] is True
    assert res["session_active"] is False


# =============================================================================
# 2. dashboard.py WIRING TESTS
# =============================================================================

def test_dashboard_kite_status_helper_and_nav(monkeypatch: pytest.MonkeyPatch):
    import dashboard

    assert "Indian Markets & Kite" in dashboard.NAV_CHOICES
    dashboard._cached_fetch_kite_status.clear()

    monkeypatch.setattr(
        kite_tab,
        "get_kite_ui_status",
        lambda: {
            "installed": True,
            "version": "kite 0.6.1",
            "session_active": True,
            "mode": "Live Kite",
            "ist_market": {"is_open": True, "session": "REGULAR", "ist_time": "2026-12-29 11:00:00 IST"},
            "login_hint": "",
        },
    )
    st_live = dashboard.get_kite_status()
    assert st_live["installed"] is True
    assert st_live["session_active"] is True
    assert st_live["mode"] == "Live Kite"

    # Exception / error fallback inside cached status helper degrades gracefully
    dashboard._cached_fetch_kite_status.clear()

    def _boom():
        raise RuntimeError("cli crashed")

    monkeypatch.setattr(kite_tab, "get_kite_ui_status", _boom)
    st_err = dashboard.get_kite_status()
    assert st_err["session_active"] is False
    assert st_err["mode"] == "24/7 Public NSE/BSE Fallback"
    assert "cli crashed" in st_err["error"]


# =============================================================================
# 3. connectors/mcp_server.py 6 KITE MCP TOOLS TESTS
# =============================================================================

KITE_MCP_TOOL_NAMES = (
    "kite_doctor_status",
    "india_market_quote",
    "kite_search_instruments",
    "kite_portfolio_snapshot",
    "kite_option_chain",
    "kite_order_dry_run",
)


def test_kite_mcp_tools_registered_and_listed():
    names = {t["name"] for t in mcp_server.MCP_TOOLS}
    for tool_name in KITE_MCP_TOOL_NAMES:
        assert tool_name in names, f"Missing MCP tool: {tool_name}"

    for ro_name in KITE_MCP_TOOL_NAMES[:-1]:
        assert ro_name in mcp_server.READ_ONLY_MERIDIAN_TOOLS
    assert "kite_order_dry_run" not in mcp_server.READ_ONLY_MERIDIAN_TOOLS

    list_resp = mcp_server.process_message({"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}})
    listed_names = {t["name"] for t in list_resp["result"]["tools"]}
    for tool_name in KITE_MCP_TOOL_NAMES:
        assert tool_name in listed_names


def test_kite_mcp_tools_live_mocked_dispatch(monkeypatch: pytest.MonkeyPatch):
    live_client = _FakeKiteClientLive()
    monkeypatch.setattr(mcp_server, "KiteCLIClient", lambda: live_client)
    monkeypatch.setattr(mcp_server, "HybridIndiaMarketService", lambda kite_client=None: _FakeMarketServiceLive(kite_client))

    # 1. kite_doctor_status (verifies credential redaction!)
    doc_res = mcp_server.dispatch_tool("kite_doctor_status", {"no_live": True})
    assert doc_res["installed"] is True
    assert doc_res["session_active"] is True
    assert doc_res["mode"] == "Live Kite"
    assert doc_res["credentials_redacted"] is True
    dumped_doc = json.dumps(doc_res)
    assert "SECRET_SHOULD_BE_REDACTED" not in dumped_doc
    assert "tok_secret_xyz" not in dumped_doc
    assert "AB1234" not in dumped_doc

    # 2. india_market_quote
    q_res = mcp_server.dispatch_tool("india_market_quote", {"symbol": "NSE:RELIANCE"})
    assert q_res["ok"] is True
    assert q_res["currency"] == "INR"
    assert q_res["last_price"] == pytest.approx(2950.50)
    assert q_res["source"] == "kite"

    # 3. kite_search_instruments
    s_res = mcp_server.dispatch_tool("kite_search_instruments", {"query": "TCS", "exchange": "NSE", "limit": 5})
    assert s_res["count"] == 1
    assert s_res["matches"][0]["tradingsymbol"] == "TCS"

    # 4. kite_portfolio_snapshot
    p_res = mcp_server.dispatch_tool("kite_portfolio_snapshot", {"include_mtf_only": False, "include_mf": True})
    assert p_res["ok"] is True
    assert p_res["currency"] == "INR"
    assert len(p_res["holdings"]) == 2
    assert len(p_res["positions"]["net"]) == 1
    assert p_res["margins"]["equity"]["net"] == pytest.approx(250000.0)
    assert len(p_res["mf_holdings"]) == 1
    assert len(p_res["mf_sips"]) == 1

    # 5. kite_option_chain
    oc_res = mcp_server.dispatch_tool("kite_option_chain", {"underlying": "NIFTY", "strikes": 10})
    assert oc_res["ok"] is True
    assert oc_res["window_pcr"] == pytest.approx(1.12)
    assert len(oc_res["rows"]) == 1

    # 6. kite_order_dry_run
    dr_res = mcp_server.dispatch_tool(
        "kite_order_dry_run",
        {
            "exchange": "NSE",
            "tradingsymbol": "INFY",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "quantity": 1,
            "product": "CNC",
            "price": 1500.0,
        },
    )
    assert dr_res["ok"] is True
    assert dr_res["dry_run_only"] is True
    assert dr_res["confirmed"] is False
    assert dr_res["preview"]["dry_run"] is True
    assert len(live_client.preview_calls) == 1


def test_kite_mcp_tools_expired_session_and_dry_run_enforcement(monkeypatch: pytest.MonkeyPatch):
    exp_client = _FakeKiteClientExpired()
    monkeypatch.setattr(mcp_server, "KiteCLIClient", lambda: exp_client)
    monkeypatch.setattr(mcp_server, "HybridIndiaMarketService", lambda kite_client=None: _FakeMarketServiceFallback(kite_client))

    # 1. doctor -> fallback mode + login hint
    doc_res = mcp_server.dispatch_tool("kite_doctor_status", {})
    assert doc_res["session_active"] is False
    assert doc_res["mode"] == "24/7 Public NSE/BSE Fallback"
    assert "kite auth login" in doc_res["login_hint"]

    # 2. quote -> yfinance fallback works 24/7
    q_res = mcp_server.dispatch_tool("india_market_quote", {"symbol": "TCS.NS"})
    assert q_res["ok"] is True
    assert q_res["source"] == "yfinance_india"
    assert q_res["currency"] == "INR"

    # 3. portfolio -> graceful needs_login
    p_res = mcp_server.dispatch_tool("kite_portfolio_snapshot", {})
    assert p_res["ok"] is False
    assert p_res["needs_login"] is True
    assert "kite auth login" in p_res["hint"]

    # 4. option chain -> graceful needs_login
    oc_res = mcp_server.dispatch_tool("kite_option_chain", {"underlying": "BANKNIFTY"})
    assert oc_res["ok"] is False
    assert oc_res["needs_login"] is True
    assert "kite auth login" in oc_res["hint"]

    # 5. dry_run -> graceful needs_login when unauthenticated, AND strictly blocks confirm=True
    dr_exp = mcp_server.dispatch_tool(
        "kite_order_dry_run",
        {"exchange": "NSE", "tradingsymbol": "TCS", "transaction_type": "BUY", "order_type": "MARKET", "quantity": 1},
    )
    assert dr_exp["ok"] is False
    assert dr_exp["dry_run_only"] is True
    assert dr_exp["needs_login"] is True

    dr_blocked = mcp_server.dispatch_tool(
        "kite_order_dry_run",
        {
            "exchange": "NSE",
            "tradingsymbol": "TCS",
            "transaction_type": "BUY",
            "order_type": "MARKET",
            "quantity": 1,
            "confirm": True,
        },
    )
    assert dr_blocked["ok"] is False
    assert dr_blocked["dry_run_only"] is True
    assert dr_blocked["confirmed"] is False
    assert "forbidden" in dr_blocked["error"].lower()


def test_kite_mcp_handlers_ast_never_call_submit_order_or_confirm():
    src_path = Path(mcp_server.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    target_funcs = {
        "handle_kite_doctor_status",
        "handle_india_market_quote",
        "handle_kite_search_instruments",
        "handle_kite_portfolio_snapshot",
        "handle_kite_option_chain",
        "handle_kite_order_dry_run",
    }
    found = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in target_funcs:
            found.add(node.name)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                    assert sub.func.attr not in ("submit_order", "cancel_order"), (
                        f"{node.name} must never call {sub.func.attr}"
                    )
    assert found == target_funcs
