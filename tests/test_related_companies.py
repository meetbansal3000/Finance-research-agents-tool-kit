"""
tests/test_related_companies.py
Comprehensive offline deterministic test suite for the Related Companies
Network (vis.js) feature:
- Pure graph builder (`build_related_network_graph`): 1-hop, 2-hop, mutual edges,
  self-loop stripping, undirected deduplication, metrics, and plain-text tooltips
- `RelatedCompaniesService`: zero-fabrication when no API keys are configured,
  mocked Massive `httpx.MockTransport` + SQLite caching (0 extra HTTP calls on
  second fetch), and Finnhub `/stock/peers` fallback on HTTP 403/429
- FastAPI backend (`terminal/server.py`): `/api/network/related/{symbol}`,
  query validation (422), and static UI markers (`view-NET`, `vis-network-canvas`)
- Streamlit view (`views/related_network_tab.py`) & `dashboard.py` registration
- MCP server (`connectors/mcp_server.py`): read-only registration, direct
  `dispatch_tool`, and JSON-RPC `process_message` with zero fabrication
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from fastapi.testclient import TestClient

import tools.related_companies as rc_module
from connectors import mcp_server
from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.desk_bridge import DeskBridge
from terminal.market_hub import MarketHub
from terminal.research_bridge import ResearchBridge
from terminal.server import create_app
from tools.related_companies import (
    RelatedCompaniesService,
    RelatedNetworkGraph,
    build_related_network_graph,
)
from views.related_network_tab import (
    RELATED_PEERS_DF_COLUMNS,
    build_related_peers_dataframe,
    build_vis_network_html,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class _StubAlpacaProvider:
    async def get_bars(self, symbol: str, timeframe: str = "1D", limit: int = 300) -> Dict[str, Any]:
        return {"symbol": symbol, "timeframe": timeframe, "bars": [], "warnings": [], "source": "alpaca"}

    async def get_news(self, symbol: str, limit: int = 20) -> Dict[str, Any]:
        return {"symbol": symbol, "items": [], "warnings": [], "enabled": False, "source": "alpaca"}


def _build_massive_mock_transport(
    related_map: Dict[str, List[str]],
    meta_map: Dict[str, Dict[str, Any]],
    call_log: List[str],
    *,
    force_related_status: int | None = None,
    finnhub_peers_map: Dict[str, List[str]] | None = None,
) -> httpx.MockTransport:
    """Create an offline ``httpx.MockTransport`` serving Massive and/or Finnhub endpoints."""

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        call_log.append(f"{request.method} {request.url.host}{path}")

        if request.url.host == "finnhub.io" and path == "/api/v1/stock/peers":
            sym = (request.url.params.get("symbol") or "").upper()
            if finnhub_peers_map is not None and sym in finnhub_peers_map:
                return httpx.Response(200, json=finnhub_peers_map[sym])
            return httpx.Response(200, json=[])

        if path.startswith("/v1/related-companies/"):
            if force_related_status is not None:
                return httpx.Response(force_related_status, json={"error": "forced error"})
            sym = path.rsplit("/", 1)[-1].upper()
            peers = related_map.get(sym, [])
            return httpx.Response(
                200,
                json={"results": [{"ticker": p} for p in peers]},
            )

        if path.startswith("/v3/reference/tickers/"):
            sym = path.rsplit("/", 1)[-1].upper()
            meta = meta_map.get(sym)
            if meta is None:
                return httpx.Response(404, json={"status": "NOT_FOUND"})
            return httpx.Response(200, json={"results": meta})

        return httpx.Response(404, json={"error": f"unhandled path {path}"})

    return httpx.MockTransport(_handler)


# ---------------------------------------------------------------------------
# 1. Pure Graph Builder (`build_related_network_graph`)
# ---------------------------------------------------------------------------

def test_build_graph_1hop_mutual_dedup_self_loops_and_metrics():
    adjacency = {
        "nvda": ["NVDA", "AMD", "AVGO", "AMD", "INTC"],  # self-loop + duplicate
        "AMD": ["NVDA", "AVGO", "AMD"],  # mutual with NVDA, cross-link to AVGO
        "AVGO": ["MRVL"],  # one-way peer outside 1-hop -> excluded when depth=1
        "INTC": [],
    }
    metadata = {
        "NVDA": {
            "name": "NVIDIA Corporation",
            "market_cap": 3_200_000_000_000,
            "sic_code": "3674",
            "sic_description": "Semiconductors & Related Devices",
            "primary_exchange": "XNAS",
            "total_employees": 29600,
        },
        "AMD": {
            "name": "Advanced Micro Devices",
            "market_cap": 260_000_000_000,
            "sic_code": "3674",
            "sic_description": "Semiconductors & Related Devices",
            "primary_exchange": "XNAS",
        },
        "AVGO": {
            "name": "Broadcom Inc.",
            "market_cap": 850_000_000_000,
            "sic_code": "3674",
            "sic_description": "Semiconductors & Related Devices",
            "primary_exchange": "XNAS",
        },
        "INTC": {
            "name": "Intel Corporation",
            "market_cap": 100_000_000_000,
            "sic_code": "3679",
            "sic_description": "Electronic Components, NEC",
            "primary_exchange": "XNAS",
        },
    }

    graph = build_related_network_graph(
        root_ticker="nvda",
        adjacency=adjacency,
        metadata=metadata,
        depth=1,
        source="massive",
    )

    assert graph.root_ticker == "NVDA"
    assert graph.depth == 1
    assert graph.source == "massive"

    # Node hop assignments & self-loop / depth-2 exclusion (MRVL excluded)
    node_by_id = {n.id: n for n in graph.nodes}
    assert set(node_by_id.keys()) == {"NVDA", "AMD", "AVGO", "INTC"}
    assert node_by_id["NVDA"].hop == 0
    assert node_by_id["NVDA"].is_root is True
    for peer in ("AMD", "AVGO", "INTC"):
        assert node_by_id[peer].hop == 1
        assert node_by_id[peer].is_root is False

    # No self-loops and undirected edge deduplication:
    # (NVDA, AMD) mutual, (NVDA, AVGO) one-way, (NVDA, INTC) one-way, (AMD, AVGO) one-way
    assert len(graph.edges) == 4
    assert all(e.source != e.target for e in graph.edges)
    edge_pairs = {(e.source, e.target): e for e in graph.edges}
    undirected_keys = {tuple(sorted((e.source, e.target))) for e in graph.edges}
    assert len(undirected_keys) == len(graph.edges) == 4

    mutual_edge = edge_pairs[("NVDA", "AMD")]
    assert mutual_edge.mutual is True
    assert mutual_edge.weight == 2.0

    oneway_edge = edge_pairs[("NVDA", "AVGO")]
    assert oneway_edge.mutual is False
    assert oneway_edge.weight == 1.0

    # Vis.js edge styling: mutual = #10b981 width 2.6 no arrows; one-way = arrows "to"
    vis_edge_by_id = {ve["id"]: ve for ve in graph.vis_edges}
    ve_mutual = vis_edge_by_id["NVDA__AMD"]
    assert ve_mutual["color"]["color"] == "#10b981"
    assert ve_mutual["width"] == 2.6
    assert ve_mutual["arrows"] == ""
    assert ve_mutual["dashes"] is False

    ve_oneway = vis_edge_by_id["NVDA__AVGO"]
    assert ve_oneway["arrows"] == "to"
    assert ve_oneway["color"]["color"] == "#38bdf8"
    assert ve_oneway["width"] == 1.6
    assert ve_oneway["dashes"] is False

    # Degrees: NVDA=3, AMD=2, AVGO=2, INTC=1
    assert node_by_id["NVDA"].degree == 3
    assert node_by_id["AMD"].degree == 2
    assert node_by_id["AVGO"].degree == 2
    assert node_by_id["INTC"].degree == 1

    # Density = 2E / (N*(N-1)) = 8 / 12 = 0.6667
    metrics = graph.metrics
    assert metrics["node_count"] == 4
    assert metrics["edge_count"] == 4
    assert metrics["mutual_edge_count"] == 1
    assert metrics["direct_peer_count"] == 3
    assert metrics["second_hop_count"] == 0
    assert metrics["density"] == pytest.approx(0.6667, abs=1e-4)

    # Top hubs (non-root sorted by degree desc, market_cap desc -> AVGO before AMD since tied deg=2)
    top_hubs = metrics["top_hubs"]
    assert [h["ticker"] for h in top_hubs] == ["AVGO", "AMD", "INTC"]
    assert top_hubs[0]["degree"] == 2

    # SIC clusters
    assert metrics["sic_clusters"] == {
        "Semiconductors & Related Devices": 3,
        "Electronic Components, NEC": 1,
    }


def test_build_graph_2hop_nodes_and_dashed_edges():
    adjacency = {
        "NVDA": ["AMD"],
        "AMD": ["NVDA", "INTC"],
        "INTC": ["AMD"],
    }
    graph = build_related_network_graph(
        root_ticker="NVDA",
        adjacency=adjacency,
        depth=2,
        source="massive",
    )

    node_by_id = {n.id: n for n in graph.nodes}
    assert node_by_id["NVDA"].hop == 0
    assert node_by_id["AMD"].hop == 1
    assert node_by_id["INTC"].hop == 2

    vis_node_by_id = {vn["id"]: vn for vn in graph.vis_nodes}
    assert vis_node_by_id["INTC"]["group"] == "hop2"
    assert vis_node_by_id["INTC"]["color"]["background"] == "#6366f1"

    # Test a one-way 2-hop edge is dashed #64748b
    graph_oneway = build_related_network_graph(
        root_ticker="NVDA",
        adjacency={"NVDA": ["AMD"], "AMD": ["INTC"]},
        depth=2,
        source="massive",
    )
    vis_edges = {ve["id"]: ve for ve in graph_oneway.vis_edges}
    hop2_edge = vis_edges["AMD__INTC"]
    assert hop2_edge["dashes"] is True
    assert hop2_edge["color"]["color"] == "#64748b"
    assert hop2_edge["arrows"] == "to"
    assert graph_oneway.metrics["second_hop_count"] == 1


def test_build_graph_plain_text_tooltips_no_html_tags():
    graph = build_related_network_graph(
        root_ticker="NVDA",
        adjacency={"NVDA": ["AMD"]},
        metadata={
            "NVDA": {
                "name": "NVIDIA Corp",
                "primary_exchange": "XNAS",
                "market_cap": 3_000_000_000_000,
                "sic_code": "3674",
                "sic_description": "Semiconductors",
                "total_employees": 29600,
            }
        },
        depth=1,
        source="massive",
    )
    for vn in graph.vis_nodes:
        title = vn["title"]
        assert isinstance(title, str)
        assert "\n" in title
        for html_tag in ("<div", "<span", "<br", "<script", "<b>", "</b>", "<img"):
            assert html_tag not in title.lower()
    nvda_title = next(vn["title"] for vn in graph.vis_nodes if vn["id"] == "NVDA")
    assert "NVDA — NVIDIA Corp" in nvda_title
    assert "Role: Root Company" in nvda_title
    assert "Market Cap: $3.00T" in nvda_title
    assert "SIC: 3674 Semiconductors" in nvda_title
    assert "Employees: 29,600" in nvda_title


# ---------------------------------------------------------------------------
# 2. Service & Zero-Fabrication (`RelatedCompaniesService`)
# ---------------------------------------------------------------------------

def test_service_zero_fabrication_when_no_api_keys(tmp_path: Path):
    cache = SQLiteTTLCache(tmp_path / "rc_nokey.db")
    cfg = TerminalConfig(
        cache_db=tmp_path / "rc_nokey.db",
        massive_api_key="",
        finnhub_api_key="",
    )
    service = RelatedCompaniesService(config=cfg, cache=cache)
    try:
        graph = service.get_network_sync("NVDA", depth=2, max_peers=10, enrich=True)
    finally:
        cache.close()

    assert graph.root_ticker == "NVDA"
    assert graph.source == "none"
    assert graph.edges == []
    assert len(graph.nodes) == 1
    assert graph.nodes[0].ticker == "NVDA"
    assert graph.nodes[0].is_root is True
    assert graph.nodes[0].hop == 0
    assert graph.metrics["node_count"] == 1
    assert graph.metrics["edge_count"] == 0
    joined_warnings = " ".join(graph.warnings)
    assert "MASSIVE_API_KEY" in joined_warnings
    assert "FINNHUB_API_KEY" in joined_warnings


def test_service_massive_mock_transport_enrichment_and_sqlite_cache(tmp_path: Path):
    cache = SQLiteTTLCache(tmp_path / "rc_massive.db")
    cfg = TerminalConfig(
        cache_db=tmp_path / "rc_massive.db",
        massive_api_key="test-massive-key",
        finnhub_api_key="",
    )
    call_log: List[str] = []
    related_map = {
        "NVDA": ["AMD", "AVGO"],
        "AMD": ["NVDA"],
        "AVGO": ["MRVL"],
    }
    meta_map = {
        "NVDA": {
            "ticker": "NVDA",
            "name": "NVIDIA Corporation",
            "primary_exchange": "XNAS",
            "market_cap": 3_100_000_000_000,
            "sic_code": "3674",
            "sic_description": "Semiconductors",
            "total_employees": 29600,
        },
        "AMD": {
            "ticker": "AMD",
            "name": "Advanced Micro Devices",
            "primary_exchange": "XNAS",
            "market_cap": 250_000_000_000,
            "sic_code": "3674",
            "sic_description": "Semiconductors",
        },
        "AVGO": {
            "ticker": "AVGO",
            "name": "Broadcom Inc.",
            "primary_exchange": "XNAS",
            "market_cap": 820_000_000_000,
            "sic_code": "3674",
            "sic_description": "Semiconductors",
        },
    }
    transport = _build_massive_mock_transport(related_map, meta_map, call_log)

    async def _run() -> tuple[RelatedNetworkGraph, RelatedNetworkGraph, int, int]:
        async with httpx.AsyncClient(transport=transport) as client:
            service = RelatedCompaniesService(config=cfg, cache=cache, client=client)
            g1 = await service.get_network("NVDA", depth=1, max_peers=5, enrich=True, check_mutual=True)
            calls_after_first = len(call_log)
            g2 = await service.get_network("NVDA", depth=1, max_peers=5, enrich=True, check_mutual=True)
            calls_after_second = len(call_log)
            return g1, g2, calls_after_first, calls_after_second

    try:
        g1, g2, c1, c2 = asyncio.run(_run())
    finally:
        cache.close()

    assert g1.source == "massive"
    assert c1 > 0
    assert c2 == c1, f"Expected SQLite cache hit with 0 extra HTTP requests, got {c2 - c1}"
    assert any("/v1/related-companies/NVDA" in entry for entry in call_log)
    assert any("/v3/reference/tickers/NVDA" in entry for entry in call_log)

    n_map = {n.ticker: n for n in g1.nodes}
    assert set(n_map.keys()) == {"NVDA", "AMD", "AVGO"}
    assert n_map["NVDA"].name == "NVIDIA Corporation"
    assert n_map["AMD"].market_cap == 250_000_000_000
    assert g1.metrics["mutual_edge_count"] == 1
    assert g1.metrics["sic_clusters"] == {"Semiconductors": 3}
    assert len(g2.nodes) == len(g1.nodes)
    assert len(g2.edges) == len(g1.edges)


@pytest.mark.parametrize("massive_status", [403, 429])
def test_service_finnhub_fallback_on_massive_403_429(tmp_path: Path, massive_status: int):
    cache = SQLiteTTLCache(tmp_path / f"rc_fallback_{massive_status}.db")
    cfg = TerminalConfig(
        cache_db=tmp_path / f"rc_fallback_{massive_status}.db",
        massive_api_key="test-massive-key",
        finnhub_api_key="test-finnhub-key",
    )
    call_log: List[str] = []
    transport = _build_massive_mock_transport(
        related_map={},
        meta_map={},
        call_log=call_log,
        force_related_status=massive_status,
        finnhub_peers_map={
            "NVDA": ["NVDA", "AMD", "MU"],
            "AMD": ["NVDA"],
            "MU": ["WDC"],
        },
    )

    async def _run() -> RelatedNetworkGraph:
        async with httpx.AsyncClient(transport=transport) as client:
            service = RelatedCompaniesService(config=cfg, cache=cache, client=client)
            return await service.get_network("NVDA", depth=1, max_peers=5, enrich=False, check_mutual=True)

    try:
        graph = asyncio.run(_run())
    finally:
        cache.close()

    assert graph.source == "finnhub"
    assert {n.ticker for n in graph.nodes} == {"NVDA", "AMD", "MU"}
    assert graph.metrics["mutual_edge_count"] == 1
    assert any("finnhub.io/api/v1/stock/peers" in entry for entry in call_log)
    assert any(f"HTTP {massive_status}" in w for w in graph.warnings)


# ---------------------------------------------------------------------------
# 3. FastAPI Backend (`terminal/server.py`) via `TestClient`
# ---------------------------------------------------------------------------

def test_fastapi_related_network_endpoint_validation_and_static_ui(tmp_path: Path):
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
        cache_db=tmp_path / "api_rc.db",
        alpaca_api_key="",
        alpaca_secret_key="",
        finnhub_api_key="",
        fred_api_key="",
        massive_api_key="test-massive-key",
        sim_mode=True,
        portfolio_file=pf_path,
    )
    cache = SQLiteTTLCache(cfg.cache_db)
    call_log: List[str] = []
    transport = _build_massive_mock_transport(
        related_map={"NVDA": ["AMD", "AVGO"], "AMD": ["NVDA"], "AVGO": []},
        meta_map={"NVDA": {"ticker": "NVDA", "name": "NVIDIA Corp", "market_cap": 3_000_000_000_000}},
        call_log=call_log,
    )
    http_client = httpx.AsyncClient(transport=transport)
    rc_service = RelatedCompaniesService(config=cfg, cache=cache, client=http_client)
    hub = MarketHub(config=cfg, cache=cache, alpaca_provider=_StubAlpacaProvider(), sim_interval=0.05)
    desk = DeskBridge(portfolio_file=pf_path, watchlist_file=tmp_path / "missing_wl.json")
    research = ResearchBridge(db_path=cfg.cache_db)

    app = create_app(
        config=cfg,
        cache=cache,
        market_hub=hub,
        desk_bridge=desk,
        research_bridge=research,
        related_companies_service=rc_service,
    )

    try:
        with TestClient(app) as client:
            r_ok = client.get("/api/network/related/NVDA?depth=1&max_peers=10&enrich=true")
            assert r_ok.status_code == 200
            data = r_ok.json()
            assert data["root_ticker"] == "NVDA"
            assert data["source"] == "massive"
            assert isinstance(data["vis_nodes"], list) and len(data["vis_nodes"]) == 3
            assert isinstance(data["vis_edges"], list) and len(data["vis_edges"]) == 2
            assert "metrics" in data and data["metrics"]["mutual_edge_count"] == 1

            # Query parameter validation
            assert client.get("/api/network/related/NVDA?depth=3").status_code == 422
            assert client.get("/api/network/related/NVDA?max_peers=30").status_code == 422

            # Static UI check
            r_idx = client.get("/")
            assert r_idx.status_code == 200
            html_text = r_idx.text
            assert "vis-network" in html_text
            assert "view-NET" in html_text
            assert 'data-view="NET"' in html_text
            assert "vis-network-canvas" in html_text
    finally:
        asyncio.run(http_client.aclose())
        cache.close()


# ---------------------------------------------------------------------------
# 4. Streamlit View (`views/related_network_tab.py`) & `dashboard.py`
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("layout", ["forceAtlas2Based", "barnesHut", "hierarchical"])
def test_build_vis_network_html_layouts_and_xss_escape(layout: str):
    graph = build_related_network_graph(
        root_ticker="NVDA",
        adjacency={"NVDA": ["AMD"]},
        metadata={
            "NVDA": {
                "name": "Evil</script><script>alert(1)</script>Corp",
                "market_cap": 3_000_000_000_000,
                "sic_code": "3674",
                "sic_description": "Semiconductors",
                "primary_exchange": "XNAS",
            }
        },
        depth=1,
        source="massive",
    )
    html_out = build_vis_network_html(graph, height_px=560, layout=layout, physics_enabled=True)

    assert "vis-network@9.1.9" in html_out
    assert "new vis.Network" in html_out
    assert "new vis.DataSet" in html_out
    assert "#0b0f17" in html_out
    assert layout in html_out

    # Ensure script-tag breakout is escaped safely
    assert r"<\/script>" in html_out
    assert "Evil</script><script>alert(1)</script>Corp" not in html_out


def test_build_related_peers_dataframe_populated_and_empty():
    empty_graph = RelatedNetworkGraph(root_ticker="NVDA", depth=1, source="none", nodes=[], edges=[])
    empty_df = build_related_peers_dataframe(empty_graph)
    assert list(empty_df.columns) == RELATED_PEERS_DF_COLUMNS
    assert len(empty_df.columns) == 9
    assert len(empty_df) == 0

    graph = build_related_network_graph(
        root_ticker="NVDA",
        adjacency={"NVDA": ["AMD", "INTC"], "AMD": ["NVDA"]},
        metadata={
            "NVDA": {
                "name": "NVIDIA Corp",
                "primary_exchange": "XNAS",
                "market_cap": 3_250_000_000_000,
                "sic_code": "3674",
                "sic_description": "Semiconductors",
            },
            "AMD": {
                "name": "AMD Inc",
                "primary_exchange": "XNAS",
                "market_cap": 250_500_000_000,
                "sic_code": "3674",
                "sic_description": "Semiconductors",
            },
            "INTC": {
                "name": "Intel Corp",
                "primary_exchange": "XNAS",
                "market_cap": 100_000_000_000,
                "sic_code": "3679",
                "sic_description": "Electronic Components",
            },
        },
        depth=1,
        source="massive",
    )
    df = build_related_peers_dataframe(graph)
    assert list(df.columns) == RELATED_PEERS_DF_COLUMNS
    assert len(df.columns) == 9
    assert len(df) == 3

    rows = df.set_index("Ticker").to_dict(orient="index")
    assert rows["NVDA"]["Hop"] == 0
    assert rows["NVDA"]["Degree"] == 2
    assert rows["NVDA"]["Mutual With Root"] == "Root"
    assert rows["NVDA"]["Market Cap ($B)"] == 3250.0
    assert rows["NVDA"]["Industry (SIC)"] == "3674 - Semiconductors"
    assert rows["NVDA"]["Source"] == "massive"

    assert rows["AMD"]["Hop"] == 1
    assert rows["AMD"]["Mutual With Root"] == "Yes"
    assert rows["AMD"]["Market Cap ($B)"] == 250.5

    assert rows["INTC"]["Hop"] == 1
    assert rows["INTC"]["Mutual With Root"] == "No"
    assert rows["INTC"]["Exchange"] == "XNAS"
    assert rows["INTC"]["Industry (SIC)"] == "3679 - Electronic Components"


def test_dashboard_registers_related_companies_network():
    dashboard_src = (REPO_ROOT / "dashboard.py").read_text(encoding="utf-8")
    assert '"Related Companies Network"' in dashboard_src
    assert 'elif "Related Companies Network" in selected_nav:' in dashboard_src
    assert "render_related_network_tab" in dashboard_src


# ---------------------------------------------------------------------------
# 5. MCP Tool (`connectors/mcp_server.py`)
# ---------------------------------------------------------------------------

def test_mcp_related_companies_network_registration_and_zero_fabrication(tmp_path: Path, monkeypatch):
    assert "related_companies_network" in mcp_server.READ_ONLY_MERIDIAN_TOOLS
    tool_names = [t["name"] for t in mcp_server.MCP_TOOLS]
    assert "related_companies_network" in tool_names

    tool_def = next(t for t in mcp_server.MCP_TOOLS if t["name"] == "related_companies_network")
    props = tool_def["inputSchema"]["properties"]
    for key in ("symbol", "depth", "max_peers", "enrich", "check_mutual"):
        assert key in props

    created_caches: List[SQLiteTTLCache] = []
    real_cache_cls = SQLiteTTLCache

    def _tracking_cache(db_path):
        instance = real_cache_cls(db_path)
        created_caches.append(instance)
        return instance

    cfg = TerminalConfig(
        cache_db=tmp_path / "mcp_rc.db",
        massive_api_key="",
        finnhub_api_key="",
    )
    monkeypatch.setattr(rc_module, "get_config", lambda: cfg)
    monkeypatch.setattr(rc_module, "SQLiteTTLCache", _tracking_cache)

    try:
        # Direct dispatch_tool
        direct = mcp_server.dispatch_tool(
            "related_companies_network",
            {"symbol": "NVDA", "depth": 1, "max_peers": 8, "enrich": False},
        )
        assert direct["read_only"] is True
        assert direct["root_ticker"] == "NVDA"
        assert direct["source"] == "none"
        assert direct["edges"] == []
        assert len(direct["nodes"]) == 1
        assert len(direct["warnings"]) >= 1

        # JSON-RPC process_message ("tools/call")
        rpc_resp = mcp_server.process_message(
            {
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {
                    "name": "related_companies_network",
                    "arguments": {"symbol": "AAPL", "depth": 2, "max_peers": 5},
                },
            }
        )
        assert rpc_resp is not None
        assert rpc_resp["id"] == 202
        assert rpc_resp["result"]["isError"] is False
        parsed = json.loads(rpc_resp["result"]["content"][0]["text"])
        assert parsed["read_only"] is True
        assert parsed["root_ticker"] == "AAPL"
        assert parsed["source"] == "none"
        assert parsed["edges"] == []
        assert len(parsed["nodes"]) == 1
    finally:
        for c in created_caches:
            c.close()
