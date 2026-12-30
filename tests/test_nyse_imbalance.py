"""
tests/test_nyse_imbalance.py
Comprehensive offline deterministic test suite for the NYSE Opening & Closing
Auction Order Imbalance Tracker:
- Rule 7.35P clearing-price matching engine & collar clamping
- Microstructure & intraday trajectory analytics
- NYSE auction phase clock (regular, early-close holiday, weekend)
- NYSE Pillar / Massive / Databento feed parsing & SQLite zero-fabrication isolation
- FastAPI backend endpoints & static UI markers
- MCP server read-only tools (direct dispatch & JSON-RPC)
- Streamlit tab helpers & dashboard.py navigation registration
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient

from connectors import mcp_server
from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub
from terminal.research_bridge import ResearchBridge
from terminal.server import create_app
from tools.nyse_imbalance import (
    AuctionImbalanceSnapshot,
    AuctionOrder,
    NYSEImbalanceService,
    NYSEImbalanceStore,
    SyntheticNYSEImbalanceSimulator,
    compute_auction_clearing_price,
    get_nyse_auction_clock,
    parse_nyse_imbalance_csv,
    parse_nyse_imbalance_rows,
)
from views.nyse_imbalance_tab import (
    IMBALANCE_DF_COLUMNS,
    build_imbalance_dataframe,
    generate_sample_pillar_csv,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _et_to_utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime.datetime:
    """Convert a winter EST timestamp (UTC-5) to timezone-aware UTC datetime."""
    est = datetime.timezone(datetime.timedelta(hours=-5))
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=est).astimezone(datetime.timezone.utc)


def _make_service(tmp_path: Path, name: str = "nyse_test.db") -> NYSEImbalanceService:
    store = NYSEImbalanceStore(db_path=tmp_path / name)
    return NYSEImbalanceService(store=store)


class _StubAlpacaProvider:
    async def get_bars(self, symbol: str, timeframe: str = "1D", limit: int = 300) -> Dict[str, Any]:
        return {"symbol": symbol, "timeframe": timeframe, "bars": [], "warnings": [], "source": "alpaca"}

    async def get_news(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        return {"symbol": symbol, "items": [], "warnings": [], "enabled": False, "source": "alpaca"}


class _StubMassiveProvider:
    def __init__(self, payload: Optional[Dict[str, Any]] = None, error: Optional[Exception] = None) -> None:
        self._payload = payload or {}
        self._error = error
        self.calls: list[str] = []

    async def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.calls.append(path)
        if self._error is not None:
            raise self._error
        return dict(self._payload)


def _build_nyse_test_app(
    tmp_path: Path,
    *,
    massive_api_key: str = "",
    massive_provider: Any = None,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    pf_path = tmp_path / "paper_portfolio.json"
    pf_path.write_text(
        json.dumps(
            {
                "initial_cash": 100000.0,
                "cash_balance": 100000.0,
                "total_equity": 100000.0,
                "positions": [],
                "open_orders": [],
                "closed_trades": [],
                "brokerage_events": [],
            }
        ),
        encoding="utf-8",
    )
    cfg = TerminalConfig(
        cache_db=tmp_path / "terminal_cache.db",
        alpaca_api_key="",
        alpaca_secret_key="",
        finnhub_api_key="",
        fred_api_key="",
        massive_api_key=massive_api_key,
        sim_mode=True,
        portfolio_file=pf_path,
    )
    cache = SQLiteTTLCache(cfg.cache_db)
    hub = MarketHub(config=cfg, cache=cache, alpaca_provider=_StubAlpacaProvider(), sim_interval=0.05)
    desk = DeskBridge(portfolio_file=pf_path, watchlist_file=tmp_path / "missing_watchlist.json")
    research = ResearchBridge(db_path=cfg.cache_db)
    nyse_svc = _make_service(tmp_path, name="api_nyse_imbalance.db")

    app = create_app(
        config=cfg,
        cache=cache,
        market_hub=hub,
        research_bridge=research,
        desk_bridge=desk,
        massive_provider=massive_provider,
        nyse_imbalance_service=nyse_svc,
    )
    return app, nyse_svc


# ---------------------------------------------------------------------------
# 1. Rule 7.35P Clearing-Price Matcher
# ---------------------------------------------------------------------------

def test_clearing_price_maximizes_paired_shares():
    orders = [
        AuctionOrder(side="BUY", order_type="LOC", quantity=1000, limit_price=102.0),
        AuctionOrder(side="BUY", order_type="LOC", quantity=500, limit_price=101.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=900, limit_price=100.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=600, limit_price=101.0),
    ]
    res = compute_auction_clearing_price(orders, reference_price=100.0)
    # At 101.0: cum_buy=1500, cum_sell=1500 -> paired=1500 (strictly max), imbalance=0
    assert res.clearing_price == 101.0
    assert res.paired_shares == 1500
    assert res.imbalance_shares == 0
    assert res.imbalance_side == "BALANCED"
    assert res.collar_clamped is False
    assert res.dislocation_bps == pytest.approx(100.0)


def test_clearing_price_minimizes_imbalance_on_paired_tie():
    orders = [
        AuctionOrder(side="BUY", order_type="LOC", quantity=1000, limit_price=102.0),
        AuctionOrder(side="BUY", order_type="LOC", quantity=300, limit_price=100.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=1000, limit_price=100.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=200, limit_price=101.0),
    ]
    res = compute_auction_clearing_price(orders, reference_price=100.0)
    # At 100.0: buy=1300, sell=1000 -> paired=1000, imbalance=300
    # At 101.0: buy=1000, sell=1200 -> paired=1000, imbalance=200
    # At 102.0: buy=1000, sell=1200 -> paired=1000, imbalance=200
    # Tie on paired=1000 -> min imbalance=200 -> tie-break closest to ref 100.0 -> 101.0
    assert res.paired_shares == 1000
    assert res.imbalance_shares == 200
    assert res.imbalance_side == "SELL"
    assert res.clearing_price == 101.0


def test_clearing_price_tiebreaks_closest_to_reference_price():
    orders = [
        AuctionOrder(side="BUY", order_type="LOC", quantity=500, limit_price=105.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=500, limit_price=95.0),
    ]
    # Every price in [95, 105] has paired=500, imbalance=0 -> choose reference_price=99.5
    res = compute_auction_clearing_price(orders, reference_price=99.5)
    assert res.clearing_price == 99.5
    assert res.paired_shares == 500
    assert res.imbalance_shares == 0
    assert res.dislocation_bps == pytest.approx(0.0)

    # Without a candidate at reference_price inside the range, still picks closest (ref itself is always added)
    res_shifted = compute_auction_clearing_price(orders, reference_price=102.0)
    assert res_shifted.clearing_price == 102.0


def test_clearing_price_clamps_upper_and_lower_collars_and_recomputes():
    # Upper collar clamp: natural clearing at 110.0 clamped to 104.0
    upper_orders = [
        AuctionOrder(side="BUY", order_type="LOC", quantity=1000, limit_price=110.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=1000, limit_price=110.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=400, limit_price=103.0),
    ]
    up_res = compute_auction_clearing_price(
        upper_orders,
        reference_price=100.0,
        lower_collar=96.0,
        upper_collar=104.0,
    )
    assert up_res.collar_clamped is True
    assert up_res.clearing_price == 104.0
    # At 104.0: buy=1000, sell=400 -> paired=400, imbalance=600 BUY
    assert up_res.paired_shares == 400
    assert up_res.imbalance_shares == 600
    assert up_res.imbalance_side == "BUY"
    assert up_res.dislocation_bps == pytest.approx(400.0)

    # Lower collar clamp: natural clearing at 90.0 clamped to 96.0
    lower_orders = [
        AuctionOrder(side="BUY", order_type="LOC", quantity=1000, limit_price=90.0),
        AuctionOrder(side="BUY", order_type="LOC", quantity=300, limit_price=97.0),
        AuctionOrder(side="SELL", order_type="LOC", quantity=1000, limit_price=90.0),
    ]
    lo_res = compute_auction_clearing_price(
        lower_orders,
        reference_price=100.0,
        lower_collar=96.0,
        upper_collar=104.0,
    )
    assert lo_res.collar_clamped is True
    assert lo_res.clearing_price == 96.0
    # At 96.0: buy=300, sell=1000 -> paired=300, imbalance=700 SELL
    assert lo_res.paired_shares == 300
    assert lo_res.imbalance_shares == 700
    assert lo_res.imbalance_side == "SELL"
    assert lo_res.dislocation_bps == pytest.approx(-400.0)


def test_clearing_price_supports_moc_moo_loc_dquote_orders():
    orders = [
        AuctionOrder(side="BUY", order_type="MOC", quantity=400),
        AuctionOrder(side="BUY", order_type="MOO", quantity=200),
        AuctionOrder(side="BUY", order_type="DQUOTE", quantity=300, limit_price=101.5),
        AuctionOrder(side="SELL", order_type="MOC", quantity=250),
        AuctionOrder(side="SELL", order_type="LOC", quantity=650, limit_price=101.0),
    ]
    res = compute_auction_clearing_price(orders, reference_price=100.0)
    # At 101.0 or 101.5: buy=900 (400+200+300), sell=900 (250+650) -> paired=900, imb=0
    # Closest to reference_price=100.0 is 101.0
    assert res.clearing_price == 101.0
    assert res.paired_shares == 900
    assert res.imbalance_shares == 0
    assert res.imbalance_side == "BALANCED"

    with pytest.raises(ValueError):
        AuctionOrder(side="BUY", order_type="LOC", quantity=100)  # missing limit_price
    with pytest.raises(ValueError):
        compute_auction_clearing_price(orders, reference_price=100.0, lower_collar=105.0, upper_collar=95.0)


# ---------------------------------------------------------------------------
# 2. Microstructure & Trajectory Analytics
# ---------------------------------------------------------------------------

def test_snapshot_microstructure_analytics_buy_sell_balanced():
    buy_snap = AuctionImbalanceSnapshot(
        symbol="JPM",
        auction_type="CLOSE",
        timestamp_utc="2026-12-22T20:55:00Z",
        imbalance_side="BUY",
        total_imbalance_shares=200_000,
        market_imbalance_shares=50_000,
        paired_shares=800_000,
        reference_price=100.0,
        indicative_match_price=101.8,
        lower_collar=98.0,
        upper_collar=102.0,
        data_source="test_feed",
    )
    assert buy_snap.signed_imbalance_shares == 200_000
    assert buy_snap.imbalance_notional == pytest.approx(200_000 * 101.8)
    assert buy_snap.paired_notional == pytest.approx(800_000 * 101.8)
    assert buy_snap.imbalance_ratio_pct == pytest.approx(20.0)
    assert buy_snap.buy_pressure_pct + buy_snap.sell_pressure_pct == pytest.approx(100.0)
    assert buy_snap.buy_pressure_pct == pytest.approx((1_000_000 / 1_800_000) * 100.0)
    assert buy_snap.clearing_dislocation_bps == pytest.approx(180.0)
    assert buy_snap.collar_utilization_pct == pytest.approx(90.0)
    assert buy_snap.collar_breach_risk is True

    sell_snap = AuctionImbalanceSnapshot(
        symbol="WMT",
        auction_type="CLOSE",
        timestamp_utc="2026-12-22T20:55:00Z",
        imbalance_side="SELL",
        total_imbalance_shares=100_000,
        paired_shares=400_000,
        reference_price=100.0,
        indicative_match_price=98.5,
        lower_collar=98.0,
        upper_collar=102.0,
        data_source="test_feed",
    )
    assert sell_snap.signed_imbalance_shares == -100_000
    assert sell_snap.imbalance_notional == pytest.approx(-9_850_000.0)
    assert sell_snap.buy_pressure_pct + sell_snap.sell_pressure_pct == pytest.approx(100.0)
    assert sell_snap.clearing_dislocation_bps == pytest.approx(-150.0)
    assert sell_snap.collar_utilization_pct == pytest.approx(75.0)
    assert sell_snap.collar_breach_risk is False


def test_trajectory_analytics_deltas_and_side_flips():
    history = [
        AuctionImbalanceSnapshot(
            symbol="BA",
            timestamp_utc="2026-12-22T20:50:00Z",
            imbalance_side="BUY",
            total_imbalance_shares=100_000,
            paired_shares=200_000,
            reference_price=170.0,
            indicative_match_price=170.85,
            data_source="test_feed",
        ),
        AuctionImbalanceSnapshot(
            symbol="BA",
            timestamp_utc="2026-12-22T20:53:00Z",
            imbalance_side="BALANCED",
            total_imbalance_shares=0,
            paired_shares=350_000,
            reference_price=170.0,
            indicative_match_price=170.0,
            data_source="test_feed",
        ),
        AuctionImbalanceSnapshot(
            symbol="BA",
            timestamp_utc="2026-12-22T20:56:00Z",
            imbalance_side="SELL",
            total_imbalance_shares=50_000,
            paired_shares=500_000,
            reference_price=170.0,
            indicative_match_price=169.15,
            data_source="test_feed",
        ),
        AuctionImbalanceSnapshot(
            symbol="BA",
            timestamp_utc="2026-12-22T20:59:00Z",
            imbalance_side="BUY",
            total_imbalance_shares=20_000,
            paired_shares=600_000,
            reference_price=170.0,
            indicative_match_price=170.20,
            data_source="test_feed",
        ),
    ]
    analytics = NYSEImbalanceService.compute_trajectory_analytics(history)
    assert analytics["delta_imbalance_shares"] == 20_000 - 100_000
    assert analytics["paired_growth_pct"] == pytest.approx(200.0)
    assert analytics["side_flipped"] is True
    assert analytics["flip_count"] == 2  # BUY -> SELL -> BUY (ignoring BALANCED)


# ---------------------------------------------------------------------------
# 3. NYSE Auction Clock
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "utc_dt, expected_phase, expected_freeze, expected_auction_type",
    [
        (_et_to_utc(2026, 12, 22, 9, 25), "PRE_OPEN_DISSEMINATION", False, "OPEN"),
        (_et_to_utc(2026, 12, 22, 11, 0), "CONTINUOUS_TRADING", False, "CLOSE"),
        (_et_to_utc(2026, 12, 22, 15, 30), "CONTINUOUS_TRADING", False, "CLOSE"),
        (_et_to_utc(2026, 12, 22, 15, 48), "EARLY_CLOSE_IMBALANCE", False, "CLOSE"),
        (_et_to_utc(2026, 12, 22, 15, 55), "REGULATORY_CLOSE_WINDOW", True, "CLOSE"),
        (_et_to_utc(2026, 12, 22, 16, 15), "POST_CLOSE", False, "OPEN"),
        (_et_to_utc(2026, 12, 26, 12, 0), "WEEKEND_CLOSED", False, "OPEN"),
        # Christmas Eve 2026 (early close at 13:00 ET -> regulatory close window 12:50-13:00 ET)
        (_et_to_utc(2026, 12, 24, 12, 55), "REGULATORY_CLOSE_WINDOW", True, "CLOSE"),
    ],
)
def test_nyse_auction_clock_phases(utc_dt, expected_phase, expected_freeze, expected_auction_type):
    clock = get_nyse_auction_clock(now_utc=utc_dt)
    assert clock["phase"] == expected_phase
    assert clock["moc_freeze_active"] is expected_freeze
    assert clock["active_auction_type"] == expected_auction_type


def test_nyse_auction_clock_early_close_1530_vs_1545_note():
    # Regular Tuesday 2026-12-22 closes at 16:00 ET, so early close imbalance starts at 15:45 ET.
    c_1545 = get_nyse_auction_clock(now_utc=_et_to_utc(2026, 12, 22, 15, 45))
    assert c_1545["phase"] == "EARLY_CLOSE_IMBALANCE"
    assert c_1545["moc_freeze_active"] is False

    # Christmas Eve early close countdown at 12:55 ET should be 300 seconds to 13:00 ET close.
    c_xmas_eve = get_nyse_auction_clock(now_utc=_et_to_utc(2026, 12, 24, 12, 55))
    assert c_xmas_eve["is_market_day"] is True
    assert c_xmas_eve["seconds_to_next_auction"] == 300


# ---------------------------------------------------------------------------
# 4. NYSE Pillar Feed Parser & SQLite Zero-Fabrication Isolation
# ---------------------------------------------------------------------------

def test_parse_csv_tsv_pipe_with_aliases_and_malformed_rows():
    csv_text = (
        "ticker,a,side,total_imbalance_qty,paired_qty,ref_price,ind_match_price,ts,exchange\n"
        "JPM,C,B,150000,900000,245.50,246.25,2026-12-22T20:55:00Z,NYSE\n"
        ",C,B,50000,100000,100.00,100.50,2026-12-22T20:55:00Z,NYSE\n"  # missing symbol
        "GS,C,S,75000,400000,bad_price,575.00,2026-12-22T20:55:00Z,NYSE\n"  # bad ref_price
        "BA,C,S,-100,200000,174.50,174.00,2026-12-22T20:55:00Z,NYSE\n"  # negative qty
    )
    snaps, warnings = parse_nyse_imbalance_csv(csv_text)
    assert len(snaps) == 1
    assert snaps[0].symbol == "JPM"
    assert snaps[0].auction_type == "CLOSE"
    assert snaps[0].imbalance_side == "BUY"
    assert snaps[0].paired_shares == 900_000
    assert snaps[0].total_imbalance_shares == 150_000
    assert len(warnings) == 3

    tsv_text = (
        "t\tauction_type\timbalance_side\timbalance_shares\tpaired_shares\treference_price\tclearing_price\n"
        "WMT\tO\tS\t40000\t350000\t92.80\t92.50\n"
    )
    tsv_snaps, tsv_warnings = parse_nyse_imbalance_csv(tsv_text)
    assert len(tsv_snaps) == 1
    assert tsv_warnings == []
    assert tsv_snaps[0].symbol == "WMT"
    assert tsv_snaps[0].auction_type == "OPEN"
    assert tsv_snaps[0].imbalance_side == "SELL"

    pipe_text = (
        "symbol|auction_type|side|imbalance|paired|ref_price|indicative_match_price\n"
        "IBM|CLOSE|N|0|500000|224.90|224.90\n"
    )
    pipe_snaps, pipe_warnings = parse_nyse_imbalance_csv(pipe_text)
    assert len(pipe_snaps) == 1
    assert pipe_warnings == []
    assert pipe_snaps[0].symbol == "IBM"
    assert pipe_snaps[0].imbalance_side == "BALANCED"


def test_zero_fabrication_guard_and_sqlite_synthetic_isolation(tmp_path: Path):
    svc = _make_service(tmp_path, name="isolation.db")

    # 1. Empty DB in live mode (sim=False)
    empty = svc.get_snapshot(auction_type="CLOSE", sim=False)
    assert empty["snapshots"] == []
    assert empty["data_source"] == "live_none"
    assert empty["is_synthetic"] is False
    assert len(empty["warnings"]) >= 1

    # 2. Write synthetic snapshots directly into SQLite DB
    sim_snaps = SyntheticNYSEImbalanceSimulator().generate_snapshot_universe(
        auction_type="CLOSE", symbols=["JPM", "WMT"], seed=7
    )
    assert all(s.is_synthetic for s in sim_snaps)
    svc.store.upsert_snapshots(sim_snaps)

    # 3. Synthetic rows must NEVER leak into sim=False snapshot or history queries
    after_sim_write = svc.get_snapshot(auction_type="CLOSE", sim=False)
    assert after_sim_write["snapshots"] == []
    assert after_sim_write["data_source"] == "live_none"
    assert after_sim_write["is_synthetic"] is False

    hist_live = svc.get_history("JPM", auction_type="CLOSE", sim=False)
    assert hist_live["history"] == []
    assert hist_live["is_synthetic"] is False

    # 4. sim=True always marks synthetic
    sim_resp = svc.get_snapshot(auction_type="CLOSE", symbols=["JPM", "WMT"], sim=True)
    assert sim_resp["is_synthetic"] is True
    assert sim_resp["data_source"] == "synthetic_sim"
    assert len(sim_resp["snapshots"]) == 2


# ---------------------------------------------------------------------------
# 5. FastAPI Backend (`terminal/server.py`) via TestClient
# ---------------------------------------------------------------------------

def test_fastapi_clock_without_and_with_massive(tmp_path: Path):
    # Without Massive key/provider
    app_no_massive, _ = _build_nyse_test_app(tmp_path / "no_massive")
    client = TestClient(app_no_massive)
    r = client.get("/api/nyse/imbalance/clock")
    assert r.status_code == 200
    body = r.json()
    assert "phase" in body
    assert "live_massive_status" not in body

    # With mocked Massive /v1/marketstatus/now
    massive_ok = _StubMassiveProvider(
        payload={
            "market": "open",
            "exchanges": {"nyse": "open"},
            "earlyHours": False,
            "afterHours": False,
            "serverTime": "2026-12-22T16:00:00Z",
        }
    )
    app_massive, _ = _build_nyse_test_app(
        tmp_path / "with_massive",
        massive_api_key="test-key",
        massive_provider=massive_ok,
    )
    c_ok = TestClient(app_massive)
    r_ok = c_ok.get("/api/nyse/imbalance/clock")
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["live_massive_status"]["nyse_exchange"] == "open"
    assert massive_ok.calls == ["/v1/marketstatus/now"]

    # Graceful failure when Massive raises
    massive_err = _StubMassiveProvider(error=RuntimeError("massive timeout"))
    app_err, _ = _build_nyse_test_app(
        tmp_path / "err_massive",
        massive_api_key="test-key",
        massive_provider=massive_err,
    )
    c_err = TestClient(app_err)
    r_err = c_err.get("/api/nyse/imbalance/clock")
    assert r_err.status_code == 200
    assert "phase" in r_err.json()
    assert "live_massive_status" not in r_err.json()


def test_fastapi_snapshot_ingest_history_clearing_and_static_ui(tmp_path: Path):
    app, _ = _build_nyse_test_app(tmp_path)
    client = TestClient(app)

    # Empty live state
    r_empty = client.get("/api/nyse/imbalance/snapshot?sim=false")
    assert r_empty.status_code == 200
    assert r_empty.json()["snapshots"] == []
    assert r_empty.json()["data_source"] == "live_none"

    # Synthetic universe & symbols filtering
    r_sim = client.get("/api/nyse/imbalance/snapshot?sim=true&symbols=JPM,WMT")
    assert r_sim.status_code == 200
    sim_body = r_sim.json()
    assert sim_body["is_synthetic"] is True
    assert sim_body["data_source"] == "synthetic_sim"
    assert {s["symbol"] for s in sim_body["snapshots"]} == {"JPM", "WMT"}

    # Ingest validation: 400 on empty payload
    r_bad = client.post("/api/nyse/imbalance/ingest", json={"csv_text": "   "})
    assert r_bad.status_code == 400

    # Ingest CSV (initial BUY for JPM)
    csv_payload = (
        "symbol,auction_type,imbalance_side,total_imbalance_shares,paired_shares,"
        "reference_price,indicative_match_price,timestamp_utc\n"
        "JPM,CLOSE,BUY,180000,700000,245.50,246.50,2026-12-22T20:50:00Z\n"
    )
    r_ing_csv = client.post(
        "/api/nyse/imbalance/ingest",
        json={"csv_text": csv_payload, "source": "nyse_pillar_test"},
    )
    assert r_ing_csv.status_code == 200
    assert r_ing_csv.json()["ingested"] == 1
    assert r_ing_csv.json()["symbols"] == ["JPM"]

    # Ingest JSON rows (second snapshot flips JPM to SELL)
    r_ing_json = client.post(
        "/api/nyse/imbalance/ingest",
        json={
            "source": "nyse_pillar_test",
            "rows": [
                {
                    "symbol": "JPM",
                    "auction_type": "CLOSE",
                    "imbalance_side": "SELL",
                    "total_imbalance_shares": 90000,
                    "paired_shares": 1050000,
                    "reference_price": 245.50,
                    "indicative_match_price": 245.10,
                    "timestamp_utc": "2026-12-22T20:55:00Z",
                }
            ],
        },
    )
    assert r_ing_json.status_code == 200
    assert r_ing_json.json()["ingested"] == 1

    # Reflected immediately in sim=false snapshot & history with side-flip detection
    r_live = client.get("/api/nyse/imbalance/snapshot?sim=false")
    assert r_live.status_code == 200
    live_snaps = r_live.json()["snapshots"]
    assert len(live_snaps) == 1
    assert live_snaps[0]["symbol"] == "JPM"
    assert live_snaps[0]["imbalance_side"] == "SELL"

    r_hist_live = client.get("/api/nyse/imbalance/history/JPM?sim=false")
    assert r_hist_live.status_code == 200
    hist_live = r_hist_live.json()
    assert len(hist_live["history"]) == 2
    assert hist_live["analytics"]["side_flipped"] is True
    assert hist_live["analytics"]["flip_count"] == 1

    r_hist_sim = client.get("/api/nyse/imbalance/history/BA?sim=true&limit=12")
    assert r_hist_sim.status_code == 200
    assert r_hist_sim.json()["is_synthetic"] is True
    assert len(r_hist_sim.json()["history"]) == 12

    # Simulate clearing price (valid + 400 invalid)
    r_calc = client.post(
        "/api/nyse/imbalance/simulate-clearing",
        json={
            "reference_price": 100.0,
            "lower_collar": 95.0,
            "upper_collar": 105.0,
            "orders": [
                {"side": "BUY", "order_type": "MOC", "quantity": 500},
                {"side": "SELL", "order_type": "LOC", "quantity": 500, "limit_price": 101.0},
            ],
        },
    )
    assert r_calc.status_code == 200
    assert r_calc.json()["clearing_price"] == 101.0
    assert r_calc.json()["paired_shares"] == 500

    r_calc_bad = client.post(
        "/api/nyse/imbalance/simulate-clearing",
        json={
            "reference_price": 100.0,
            "lower_collar": 105.0,
            "upper_collar": 95.0,
            "orders": [{"side": "BUY", "order_type": "MOC", "quantity": 100}],
        },
    )
    assert r_calc_bad.status_code == 400

    # Static UI markers
    r_index = client.get("/")
    assert r_index.status_code == 200
    html_text = r_index.text
    assert "view-IMBAL" in html_text
    assert "nyse-clock-pill" in html_text
    assert 'data-view="IMBAL"' in html_text


# ---------------------------------------------------------------------------
# 6. MCP Tools (`connectors/mcp_server.py`)
# ---------------------------------------------------------------------------

def test_mcp_nyse_imbalance_tools(tmp_path: Path):
    db_file = str(tmp_path / "mcp_nyse.db")

    # Snapshot sim=False zero-fabrication
    live_snap = mcp_server.dispatch_tool(
        "nyse_imbalance_snapshot",
        {"auction_type": "CLOSE", "sim": False, "db_path": db_file},
    )
    assert live_snap["read_only"] is True
    assert live_snap["is_synthetic"] is False
    assert live_snap["data_source"] == "live_none"
    assert live_snap["snapshots"] == []

    # Snapshot sim=True
    sim_snap = mcp_server.dispatch_tool(
        "nyse_imbalance_snapshot",
        {"auction_type": "CLOSE", "symbols": "JPM,WMT", "sim": True, "db_path": db_file},
    )
    assert sim_snap["read_only"] is True
    assert sim_snap["is_synthetic"] is True
    assert len(sim_snap["snapshots"]) == 2

    # Symbol trajectory sim=False & sim=True
    live_sym = mcp_server.dispatch_tool(
        "nyse_imbalance_symbol",
        {"symbol": "BA", "sim": False, "db_path": db_file},
    )
    assert live_sym["read_only"] is True
    assert live_sym["history"] == []
    assert live_sym["latest"] is None

    sim_sym = mcp_server.dispatch_tool(
        "nyse_imbalance_symbol",
        {"symbol": "BA", "sim": True, "limit": 16, "db_path": db_file},
    )
    assert sim_sym["read_only"] is True
    assert sim_sym["is_synthetic"] is True
    assert len(sim_sym["history"]) == 16
    assert sim_sym["analytics"]["side_flipped"] is True
    assert sim_sym["latest"] is not None

    # Clearing price calc: direct dispatch
    calc_args = {
        "reference_price": 100.0,
        "orders": [
            {"side": "BUY", "order_type": "MOC", "quantity": 400},
            {"side": "SELL", "order_type": "LOC", "quantity": 400, "limit_price": 102.0},
        ],
        "upper_collar": 101.0,
    }
    direct_calc = mcp_server.dispatch_tool("nyse_clearing_price_calc", calc_args)
    assert direct_calc["read_only"] is True
    assert direct_calc["collar_clamped"] is True
    assert direct_calc["clearing_price"] == 101.0

    # Clearing price calc: JSON-RPC process_message
    rpc_resp = mcp_server.process_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "nyse_clearing_price_calc", "arguments": calc_args},
        }
    )
    assert rpc_resp is not None
    assert rpc_resp["id"] == 99
    assert rpc_resp["result"]["isError"] is False
    parsed = json.loads(rpc_resp["result"]["content"][0]["text"])
    assert parsed["clearing_price"] == 101.0
    assert parsed["collar_clamped"] is True


# ---------------------------------------------------------------------------
# 7. Streamlit View Helpers & dashboard.py Registration
# ---------------------------------------------------------------------------

def test_streamlit_view_helpers_and_dashboard_registration():
    sample_csv = generate_sample_pillar_csv()
    snaps, warnings = parse_nyse_imbalance_csv(sample_csv)
    assert warnings == []
    assert len(snaps) == 3

    empty_df = build_imbalance_dataframe([])
    assert list(empty_df.columns) == IMBALANCE_DF_COLUMNS
    assert len(empty_df) == 0

    df = build_imbalance_dataframe(snaps)
    assert list(df.columns) == IMBALANCE_DF_COLUMNS
    assert len(df) == 3
    assert set(df["Symbol"]) == {"JPM", "WMT", "IBM"}

    dashboard_src = (REPO_ROOT / "dashboard.py").read_text(encoding="utf-8")
    assert '"NYSE Order Imbalance"' in dashboard_src
    assert 'elif "NYSE Order Imbalance" in selected_nav:' in dashboard_src
    assert "render_nyse_imbalance_tab" in dashboard_src
