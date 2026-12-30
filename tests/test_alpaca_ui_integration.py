"""Tests for first-class live Alpaca Paper UI integration across Meridian Streamlit modules."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from data.storage import SQLiteStorage
import tools.broker_client as broker_mod
import views.alpaca_ui_helpers as alpaca_ui_helpers
import views.auto_portfolio_tab as ap_tab
import views.desk_v2_tab as dv2_tab


def _clear_alpaca_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "APCA_API_KEY_ID",
        "APCA_API_SECRET_KEY",
        "APCA_API_BASE_URL",
        "ALPACA_API_KEY",
        "ALPACA_SECRET_KEY",
        "ALPACA_API_BASE_URL",
        "ALPACA_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)


def _clear_streamlit_caches() -> None:
    alpaca_ui_helpers.clear_alpaca_paper_cache()


def test_bootstrap_secrets_maps_alpaca_aliases_both_ways(monkeypatch: pytest.MonkeyPatch):
    import dashboard

    _clear_alpaca_env(monkeypatch)
    monkeypatch.setattr(dashboard, "PROJECT_DIR", str(Path(__file__).resolve().parent / "nonexistent_dir"))
    monkeypatch.setattr(dashboard.st, "secrets", {})
    monkeypatch.setenv("ALPACA_API_KEY", "PKALIAS123456")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "SKALIAS123456")
    monkeypatch.setenv("ALPACA_API_BASE_URL", "https://paper-api.alpaca.markets")

    dashboard._bootstrap_secrets_into_env()

    assert os.environ["APCA_API_KEY_ID"] == "PKALIAS123456"
    assert os.environ["APCA_API_SECRET_KEY"] == "SKALIAS123456"
    assert os.environ["APCA_API_BASE_URL"] == "https://paper-api.alpaca.markets"

    # Reverse direction: canonical APCA_* preserved and mirrored to ALPACA_*
    _clear_alpaca_env(monkeypatch)
    monkeypatch.setenv("APCA_API_KEY_ID", "PKCANON999999")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SKCANON999999")
    dashboard._bootstrap_secrets_into_env()

    assert os.environ["APCA_API_KEY_ID"] == "PKCANON999999"
    assert os.environ["ALPACA_API_KEY"] == "PKCANON999999"
    assert os.environ["ALPACA_SECRET_KEY"] == "SKCANON999999"


def test_dashboard_alpaca_status_and_command_bar_offline_and_mocked(monkeypatch: pytest.MonkeyPatch):
    import dashboard

    _clear_streamlit_caches()
    _clear_alpaca_env(monkeypatch)

    # 1. Keys absent -> zero network calls, NOT_CONFIGURED
    def _boom(*args, **kwargs):
        raise AssertionError("Network call must not happen when Alpaca keys are absent")

    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_account", _boom)
    st_off = dashboard.get_alpaca_paper_status()
    assert st_off["configured"] is False
    assert st_off["connected"] is False
    assert st_off["status"] == "NOT_CONFIGURED"
    bar_off = dashboard.format_alpaca_command_bar_html(st_off)
    assert "ALPACA PAPER:" in bar_off
    assert "NOT CONFIGURED" in bar_off

    # 2. Keys present + mocked ACTIVE account -> displays live equity & ACTIVE
    monkeypatch.setenv("ALPACA_API_KEY", "PKTESTLIVE123")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "SKTESTLIVE123")
    _clear_streamlit_caches()
    monkeypatch.setattr(
        broker_mod.AlpacaBrokerClient,
        "get_account",
        lambda self: {
            "broker": "Alpaca Markets",
            "status": "ACTIVE",
            "equity_usd": 102_345.67,
            "cash_usd": 51_000.00,
            "buying_power_usd": 153_000.00,
            "configured": True,
        },
    )
    st_on = dashboard.get_alpaca_paper_status()
    assert st_on["configured"] is True
    assert st_on["connected"] is True
    assert st_on["status"] == "ACTIVE"
    assert st_on["equity_usd"] == pytest.approx(102_345.67)
    bar_on = dashboard.format_alpaca_command_bar_html(st_on)
    assert "$102,345.67" in bar_on
    assert "ACTIVE" in bar_on

    # 3. Timeout -> graceful fallback without hanging
    _clear_streamlit_caches()

    def _slow_acct(self):
        time.sleep(1.5)
        return {"status": "ACTIVE", "equity_usd": 100_000.0, "configured": True}

    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_account", _slow_acct)
    st_to = dashboard.get_alpaca_paper_status(timeout_seconds=0.5)
    assert st_to["configured"] is True
    assert st_to["connected"] is False
    assert st_to["status"] == "TIMEOUT"
    bar_to = dashboard.format_alpaca_command_bar_html(st_to)
    assert "TIMEOUT" in bar_to


def test_desk_v2_tab_auto_enables_live_alpaca_when_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_streamlit_caches()
    _clear_alpaca_env(monkeypatch)
    empty_storage = SQLiteStorage(db_path=tmp_path / "dv2.db", tenant_id="dv2_alpaca_test")
    j_dir = tmp_path / "journal"

    # 1. Keys absent -> include_live_alpaca defaults off without hitting network
    res_off = dv2_tab.render_desk_v2_tab(
        journal_dir=j_dir,
        storage=empty_storage,
        key_prefix="dv2_off",
    )
    assert res_off["rendered"] is True
    assert res_off["alpaca_live_enabled"] is False
    assert res_off["alpaca_connected"] is False

    # 2. Keys present -> include_live_alpaca auto-enabled and reconciles live Alpaca Paper
    monkeypatch.setenv("APCA_API_KEY_ID", "PKDESKV2TEST1")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SKDESKV2TEST1")
    monkeypatch.setattr(
        broker_mod.AlpacaBrokerClient,
        "get_account",
        lambda self: {
            "broker": "Alpaca Markets",
            "status": "ACTIVE",
            "equity_usd": 105_500.0,
            "last_equity_usd": 105_000.0,
            "cash_usd": 80_000.0,
            "buying_power_usd": 160_000.0,
            "configured": True,
        },
    )
    monkeypatch.setattr(
        broker_mod.AlpacaBrokerClient,
        "get_positions",
        lambda self: [
            {
                "symbol": "NVDA",
                "quantity": 100.0,
                "side": "LONG",
                "market_value_usd": 14_000.0,
                "cost_basis_usd": 13_500.0,
                "unrealized_pnl_usd": 500.0,
                "unrealized_pnl_pct": 3.7,
                "current_price": 140.0,
            }
        ],
    )

    _clear_streamlit_caches()
    res_on = dv2_tab.render_desk_v2_tab(
        journal_dir=j_dir,
        storage=empty_storage,
        key_prefix="dv2_on",
    )
    assert res_on["rendered"] is True
    assert res_on["alpaca_live_enabled"] is True
    assert res_on["alpaca_connected"] is True
    alpaca_recon = next(r for r in res_on["eod_report"]["reconciliation"] if r["desk"] == "Alpaca Paper")
    assert alpaca_recon["available"] is True
    assert alpaca_recon["current_equity"] == pytest.approx(105_500.0)
    assert res_on["eod_report"]["position_reconciliation"]["alpaca_symbols"] == 1

    # 3. Explicit include_live_alpaca=False still overrides even when keys are configured
    res_opt_out = dv2_tab.render_desk_v2_tab(
        journal_dir=j_dir,
        storage=empty_storage,
        include_live_alpaca=False,
        key_prefix="dv2_optout",
    )
    assert res_opt_out["alpaca_live_enabled"] is False
    assert res_opt_out["alpaca_connected"] is False

    # 4. TIMEOUT in desk_v2_tab also degrades gracefully without crashing
    _clear_streamlit_caches()

    def _slow_desk_acct(self):
        time.sleep(1.2)
        return {"status": "ACTIVE", "equity_usd": 100_000.0, "configured": True}

    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_account", _slow_desk_acct)
    snap_to = dv2_tab.get_desk_alpaca_snapshot(timeout_seconds=0.5)
    assert snap_to["connected"] is False
    assert snap_to["status"] == "TIMEOUT"

    # 5. Global refresh clears the shared Alpaca cache
    dashboard_mod = __import__("dashboard")
    dashboard_mod._refresh_live_market_caches()


def test_auto_portfolio_tab_stream_status_reflects_daemon_and_in_process(monkeypatch: pytest.MonkeyPatch):
    # 1. In-process standby + running daemon holding stream -> LIVE (DAEMON)
    st_daemon = ap_tab.resolve_alpaca_stream_status(
        {"authenticated": False, "connected": False},
        {"running": True, "pid": os.getpid(), "alpaca_stream_connected": True},
        daemon_alive=True,
    )
    assert st_daemon["live"] is True
    assert st_daemon["label"] == "LIVE"
    assert st_daemon["source"] == "DAEMON"

    # 2. Stale/stopped daemon with alpaca_stream_connected=True -> STANDBY
    st_stopped = ap_tab.resolve_alpaca_stream_status(
        {"authenticated": False, "connected": False},
        {"running": False, "pid": None, "alpaca_stream_connected": True},
        daemon_alive=False,
    )
    assert st_stopped["live"] is False
    assert st_stopped["label"] == "STANDBY"
    assert st_stopped["source"] == "NONE"

    # 3. Dead PID check when daemon_alive not explicitly supplied
    monkeypatch.setattr(ap_tab, "_is_pid_alive", lambda pid: False)
    st_dead_pid = ap_tab.resolve_alpaca_stream_status(
        {"authenticated": False},
        {"running": True, "pid": 999999, "alpaca_stream_connected": True},
    )
    assert st_dead_pid["live"] is False
    assert st_dead_pid["label"] == "STANDBY"

    # 4. In-process authenticated stream -> LIVE (IN_PROCESS)
    st_inproc = ap_tab.resolve_alpaca_stream_status(
        {"authenticated": True, "connected": True},
        {"running": False, "alpaca_stream_connected": False},
    )
    assert st_inproc["live"] is True
    assert st_inproc["label"] == "LIVE"
    assert st_inproc["source"] == "IN_PROCESS"


def test_auto_portfolio_tab_cached_desk_snapshot_and_graceful_fallback(monkeypatch: pytest.MonkeyPatch):
    _clear_streamlit_caches()
    _clear_alpaca_env(monkeypatch)

    snap_off = ap_tab.get_alpaca_desk_snapshot()
    assert snap_off["configured"] is False
    assert snap_off["connected"] is False

    monkeypatch.setenv("APCA_API_KEY_ID", "PKAPTAB123456")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SKAPTAB123456")

    call_counts = {"acct": 0, "pos": 0, "orders": 0}

    def _acct(self) -> Dict[str, Any]:
        call_counts["acct"] += 1
        return {
            "status": "ACTIVE",
            "equity_usd": 99_800.0,
            "cash_usd": 45_000.0,
            "buying_power_usd": 90_000.0,
            "configured": True,
        }

    def _pos(self) -> List[Dict[str, Any]]:
        call_counts["pos"] += 1
        return [{"symbol": "AAPL", "quantity": 10.0, "side": "LONG", "current_price": 220.0, "unrealized_pnl_usd": 50.0, "unrealized_pnl_pct": 2.3}]

    def _orders(self, status: str = "open", limit: int = 50) -> List[Dict[str, Any]]:
        call_counts["orders"] += 1
        return []

    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_account", _acct)
    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_positions", _pos)
    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_orders", _orders)

    _clear_streamlit_caches()
    s1 = ap_tab.get_alpaca_desk_snapshot()
    s2 = ap_tab.get_alpaca_desk_snapshot()
    assert s1["connected"] is True
    assert s1["account"]["equity_usd"] == pytest.approx(99_800.0)
    assert len(s1["positions"]) == 1
    assert s2["account"]["equity_usd"] == pytest.approx(99_800.0)
    # Cached on 2nd call
    assert call_counts == {"acct": 1, "pos": 1, "orders": 1}

    # Connection error degrades gracefully
    ap_tab.clear_alpaca_desk_cache()
    monkeypatch.setattr(
        broker_mod.AlpacaBrokerClient,
        "get_account",
        lambda self: {"status": "CONNECTION_ERROR", "error": "network unreachable", "configured": False},
    )
    s_err = ap_tab.get_alpaca_desk_snapshot()
    assert s_err["configured"] is True
    assert s_err["connected"] is False
    assert "network unreachable" in s_err["error"]


def test_dashboard_apptest_command_bar_shows_alpaca_paper_when_configured(monkeypatch: pytest.MonkeyPatch):
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    for dg in (getattr(st, "sidebar", None), getattr(st, "_main", None)):
        if dg is not None and hasattr(dg, "_form_data"):
            dg._form_data = None

    _clear_alpaca_env(monkeypatch)
    monkeypatch.setenv("ALPACA_API_KEY", "PKAPPTEST1234")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "SKAPPTEST1234")
    monkeypatch.setattr(
        broker_mod.AlpacaBrokerClient,
        "get_account",
        lambda self: {
            "broker": "Alpaca Markets",
            "status": "ACTIVE",
            "equity_usd": 111_222.33,
            "cash_usd": 60_000.0,
            "buying_power_usd": 120_000.0,
            "configured": True,
        },
    )
    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_positions", lambda self: [])
    monkeypatch.setattr(broker_mod.AlpacaBrokerClient, "get_orders", lambda self, status="open", limit=50: [])
    monkeypatch.setattr(
        broker_mod.AlpacaBrokerClient,
        "get_latest_snapshots",
        lambda self, syms, **kw: {s: 140.0 for s in syms},
    )

    dash_path = str(Path(__file__).resolve().parent.parent / "dashboard.py")
    at = AppTest.from_file(dash_path, default_timeout=60)
    at.run()
    assert not at.exception
    md_text = "\n".join(getattr(m, "value", "") for m in list(at.markdown))
    assert "ALPACA PAPER:" in md_text
    assert "$111,222.33" in md_text
    assert "ACTIVE" in md_text
