"""Related companies peer network builder and live provider service.

Sources (zero fabrication — no synthetic peers are ever generated):
1. Massive REST API:
   - ``GET /v1/related-companies/{ticker}`` (Bearer ``MASSIVE_API_KEY``)
   - ``GET /v3/reference/tickers/{ticker}`` (metadata enrichment, cached 24h)
2. Optional fallback: Finnhub ``GET /api/v1/stock/peers?symbol={ticker}``
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from pydantic import BaseModel, Field

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig, get_config

logger = logging.getLogger(__name__)

FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
RELATED_CACHE_TTL_SECONDS = 6 * 3600
METADATA_CACHE_TTL_SECONDS = 24 * 3600
MAX_DEPTH2_NODES = 45
MAX_PEERS_CAP = 25
MAX_DEPTH1_MUTUAL_CHECKS = 6
MAX_DEPTH2_EXPANSIONS = 8
PEER_FETCH_CONCURRENCY = 4
META_FETCH_CONCURRENCY = 5

_VIS_FONT_FAMILY = "Inter, system-ui, sans-serif"


def _normalize_ticker(ticker: Any) -> str:
    return str(ticker or "").strip().upper()


def _to_massive_wire_symbol(ticker: str) -> str:
    return _normalize_ticker(ticker).replace(".", "-")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _safe_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _format_market_cap(value: Optional[float]) -> str:
    if value is None or value <= 0:
        return "N/A"
    if value >= 1e12:
        return f"${value / 1e12:.2f}T"
    if value >= 1e9:
        return f"${value / 1e9:.2f}B"
    if value >= 1e6:
        return f"${value / 1e6:.1f}M"
    return f"${value:,.0f}"


def _dedupe_warnings(warnings: List[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for item in warnings:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _clean_peer_list(raw_items: Any, exclude_ticker: str) -> List[str]:
    if not isinstance(raw_items, list):
        return []
    seen: Set[str] = {exclude_ticker} if exclude_ticker else set()
    peers: List[str] = []
    for item in raw_items:
        candidate = item.get("ticker") if isinstance(item, dict) else item
        sym = _normalize_ticker(candidate)
        if not sym or sym in seen:
            continue
        seen.add(sym)
        peers.append(sym)
    return peers


class RelatedCompanyNode(BaseModel):
    """Node in the related companies peer network."""

    id: str
    ticker: str
    name: str = ""
    hop: int = 1
    market_cap: Optional[float] = None
    sic_code: str = ""
    sic_description: str = ""
    primary_exchange: str = ""
    homepage_url: str = ""
    total_employees: Optional[int] = None
    degree: int = 0
    is_root: bool = False
    data_source: str = "massive"


class RelatedCompanyEdge(BaseModel):
    """Undirected (deduplicated) relationship edge between two companies."""

    source: str
    target: str
    mutual: bool = False
    hop: int = 1
    weight: float = 1.0
    data_source: str = "massive"


class RelatedNetworkGraph(BaseModel):
    """Complete graph payload ready for API, Streamlit, MCP, and vis.js."""

    root_ticker: str
    depth: int = 1
    source: str = "none"
    nodes: List[RelatedCompanyNode] = Field(default_factory=list)
    edges: List[RelatedCompanyEdge] = Field(default_factory=list)
    vis_nodes: List[Dict[str, Any]] = Field(default_factory=list)
    vis_edges: List[Dict[str, Any]] = Field(default_factory=list)
    metrics: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)
    timestamp_utc: str = Field(default_factory=_utc_now_iso)


def _node_tooltip(node: RelatedCompanyNode) -> str:
    role = "Root Company" if node.is_root else f"{node.hop}-Hop Peer"
    lines = [f"{node.ticker}" + (f" — {node.name}" if node.name else "")]
    lines.append(f"Role: {role}")
    if node.primary_exchange:
        lines.append(f"Exchange: {node.primary_exchange}")
    if node.market_cap is not None and node.market_cap > 0:
        lines.append(f"Market Cap: {_format_market_cap(node.market_cap)}")
    if node.sic_description:
        sic_prefix = f"{node.sic_code} " if node.sic_code else ""
        lines.append(f"SIC: {sic_prefix}{node.sic_description}")
    if node.total_employees is not None and node.total_employees > 0:
        lines.append(f"Employees: {node.total_employees:,}")
    lines.append(f"Connections: {node.degree}")
    lines.append(f"Source: {node.data_source}")
    return "\n".join(lines)


def _node_value(node: RelatedCompanyNode) -> float:
    if node.market_cap is not None and node.market_cap > 0:
        # Map roughly $10M (7) .. $5T (12.7) onto clean vis.js sizes
        scaled = 10.0 + max(0.0, math.log10(node.market_cap) - 6.0) * 4.2
    else:
        scaled = 14.0 + node.degree * 2.5

    if node.is_root:
        return round(max(36.0, scaled * 1.25), 2)
    if node.hop == 1:
        return round(max(16.0, min(34.0, scaled)), 2)
    return round(max(10.0, min(22.0, scaled * 0.72)), 2)


def _build_vis_node(node: RelatedCompanyNode) -> Dict[str, Any]:
    if node.is_root or node.hop == 0:
        group = "root"
        color = {
            "background": "#f59e0b",
            "border": "#fde68a",
            "highlight": {"background": "#fbbf24", "border": "#fef3c7"},
        }
        font = {"color": "#f8fafc", "size": 16, "face": _VIS_FONT_FAMILY, "bold": True}
    elif node.hop == 1:
        group = "hop1"
        color = {
            "background": "#0ea5e9",
            "border": "#7dd3fc",
            "highlight": {"background": "#38bdf8", "border": "#e0f2fe"},
        }
        font = {"color": "#f1f5f9", "size": 13, "face": _VIS_FONT_FAMILY}
    else:
        group = "hop2"
        color = {
            "background": "#6366f1",
            "border": "#a5b4fc",
            "highlight": {"background": "#818cf8", "border": "#e0e7ff"},
        }
        font = {"color": "#cbd5e1", "size": 11, "face": _VIS_FONT_FAMILY}

    return {
        "id": node.id,
        "label": node.ticker,
        "title": _node_tooltip(node),
        "group": group,
        "value": _node_value(node),
        "level": node.hop,
        "color": color,
        "font": font,
    }


def _build_vis_edge(edge: RelatedCompanyEdge) -> Dict[str, Any]:
    if edge.mutual:
        color = {"color": "#10b981", "highlight": "#34d399", "opacity": 0.95}
        width = 2.6
        dashes = False
        arrows = ""
        rel_label = f"{edge.source} <-> {edge.target} (Mutual Peer)"
    elif edge.hop == 1:
        color = {"color": "#38bdf8", "highlight": "#7dd3fc", "opacity": 0.85}
        width = 1.6
        dashes = False
        arrows = "to"
        rel_label = f"{edge.source} -> {edge.target} (Direct Peer)"
    else:
        color = {"color": "#64748b", "highlight": "#94a3b8", "opacity": 0.65}
        width = 1.0
        dashes = True
        arrows = "to"
        rel_label = f"{edge.source} -> {edge.target} (2-Hop / Cross-Peer)"

    return {
        "id": f"{edge.source}__{edge.target}",
        "from": edge.source,
        "to": edge.target,
        "width": width,
        "dashes": dashes,
        "arrows": arrows,
        "color": color,
        "title": f"{rel_label}\nSource: {edge.data_source}",
        "mutual": edge.mutual,
    }


def build_related_network_graph(
    root_ticker: str,
    adjacency: Dict[str, List[str]],
    metadata: Optional[Dict[str, Dict[str, Any]]] = None,
    depth: int = 1,
    source: str = "massive",
    warnings: Optional[List[str]] = None,
) -> RelatedNetworkGraph:
    """Build a deduplicated, vis.js-ready ``RelatedNetworkGraph`` from pure adjacency data."""
    root = _normalize_ticker(root_ticker)
    clamped_depth = max(1, min(int(depth), 2))
    clean_warnings = _dedupe_warnings(list(warnings or []))

    if not root:
        return RelatedNetworkGraph(
            root_ticker="",
            depth=clamped_depth,
            source=source,
            metrics={
                "node_count": 0,
                "edge_count": 0,
                "mutual_edge_count": 0,
                "direct_peer_count": 0,
                "second_hop_count": 0,
                "density": 0.0,
                "top_hubs": [],
                "sic_clusters": {},
            },
            warnings=clean_warnings or ["Empty root ticker provided."],
            timestamp_utc=_utc_now_iso(),
        )

    # Normalize adjacency lists and directed edge lookup (dropping self-loops)
    norm_adj: Dict[str, List[str]] = {}
    directed_edges: Set[Tuple[str, str]] = set()
    for raw_src, raw_targets in (adjacency or {}).items():
        src = _normalize_ticker(raw_src)
        if not src:
            continue
        targets = _clean_peer_list(raw_targets, exclude_ticker=src)
        if src in norm_adj:
            existing = set(norm_adj[src])
            for tgt in targets:
                if tgt not in existing:
                    norm_adj[src].append(tgt)
                    existing.add(tgt)
        else:
            norm_adj[src] = targets
        for tgt in norm_adj[src]:
            directed_edges.add((src, tgt))

    # Normalize metadata lookup keys
    norm_meta: Dict[str, Dict[str, Any]] = {}
    for raw_key, info in (metadata or {}).items():
        sym = _normalize_ticker(raw_key)
        if sym and isinstance(info, dict):
            norm_meta[sym] = info

    # Assign hops via BFS from root, respecting depth
    hop_map: Dict[str, int] = {root: 0}
    hop1_nodes: List[str] = []
    for nbr in norm_adj.get(root, []):
        if nbr not in hop_map:
            hop_map[nbr] = 1
            hop1_nodes.append(nbr)

    if clamped_depth >= 2:
        for peer in hop1_nodes:
            for nbr in norm_adj.get(peer, []):
                if nbr not in hop_map:
                    hop_map[nbr] = 2

    # Deduplicate undirected edges between kept nodes while detecting mutual links
    seen_pairs: Set[Tuple[str, str]] = set()
    edges: List[RelatedCompanyEdge] = []
    degree_map: Dict[str, int] = {sym: 0 for sym in hop_map}

    for src, tgt in sorted(directed_edges):
        if src not in hop_map or tgt not in hop_map:
            continue
        pair = (src, tgt) if src < tgt else (tgt, src)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        is_mutual = (src, tgt) in directed_edges and (tgt, src) in directed_edges
        if is_mutual:
            if root in pair:
                edge_src = root
                edge_tgt = pair[1] if pair[0] == root else pair[0]
            else:
                edge_src, edge_tgt = pair
        else:
            edge_src, edge_tgt = src, tgt

        edge_hop = 1 if (edge_src == root or edge_tgt == root) else 2
        edges.append(
            RelatedCompanyEdge(
                source=edge_src,
                target=edge_tgt,
                mutual=is_mutual,
                hop=edge_hop,
                weight=2.0 if is_mutual else 1.0,
                data_source=source,
            )
        )
        degree_map[edge_src] = degree_map.get(edge_src, 0) + 1
        degree_map[edge_tgt] = degree_map.get(edge_tgt, 0) + 1

    # Stable edge order: hop 1 first, mutual first, then tickers
    edges.sort(key=lambda e: (e.hop, 0 if e.mutual else 1, e.source, e.target))

    # Build node objects
    nodes: List[RelatedCompanyNode] = []
    for sym, hop in sorted(hop_map.items(), key=lambda item: (item[1], -degree_map.get(item[0], 0), item[0])):
        info = norm_meta.get(sym, {})
        nodes.append(
            RelatedCompanyNode(
                id=sym,
                ticker=sym,
                name=str(info.get("name") or "").strip(),
                hop=hop,
                market_cap=_safe_float(info.get("market_cap")),
                sic_code=str(info.get("sic_code") or "").strip(),
                sic_description=str(info.get("sic_description") or "").strip(),
                primary_exchange=str(info.get("primary_exchange") or "").strip(),
                homepage_url=str(info.get("homepage_url") or "").strip(),
                total_employees=_safe_int(info.get("total_employees")),
                degree=degree_map.get(sym, 0),
                is_root=(sym == root),
                data_source=source,
            )
        )

    vis_nodes = [_build_vis_node(n) for n in nodes]
    vis_edges = [_build_vis_edge(e) for e in edges]

    node_count = len(nodes)
    edge_count = len(edges)
    mutual_edge_count = sum(1 for e in edges if e.mutual)
    direct_peer_count = sum(1 for n in nodes if n.hop == 1)
    second_hop_count = sum(1 for n in nodes if n.hop == 2)
    density = (
        round((2.0 * edge_count) / (node_count * (node_count - 1)), 4)
        if node_count > 1
        else 0.0
    )

    non_root_nodes = [n for n in nodes if not n.is_root]
    non_root_nodes.sort(
        key=lambda n: (-n.degree, -(n.market_cap or 0.0), n.ticker)
    )
    top_hubs = [
        {
            "ticker": n.ticker,
            "name": n.name,
            "degree": n.degree,
            "hop": n.hop,
            "market_cap": n.market_cap,
            "sic_description": n.sic_description,
        }
        for n in non_root_nodes[:5]
    ]

    sic_counts: Dict[str, int] = {}
    for n in nodes:
        if n.sic_description:
            sic_counts[n.sic_description] = sic_counts.get(n.sic_description, 0) + 1
    sic_clusters = dict(sorted(sic_counts.items(), key=lambda kv: (-kv[1], kv[0])))

    return RelatedNetworkGraph(
        root_ticker=root,
        depth=clamped_depth,
        source=source,
        nodes=nodes,
        edges=edges,
        vis_nodes=vis_nodes,
        vis_edges=vis_edges,
        metrics={
            "node_count": node_count,
            "edge_count": edge_count,
            "mutual_edge_count": mutual_edge_count,
            "direct_peer_count": direct_peer_count,
            "second_hop_count": second_hop_count,
            "density": density,
            "top_hubs": top_hubs,
            "sic_clusters": sic_clusters,
        },
        warnings=clean_warnings,
        timestamp_utc=_utc_now_iso(),
    )


class RelatedCompaniesService:
    """Cached async service for Massive/Finnhub related companies networks."""

    def __init__(
        self,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config or get_config()
        self.cache = cache or SQLiteTTLCache(self.config.cache_db)
        self._external_client = client
        self._owned_client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(timeout=15.0)
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()

    async def fetch_related_tickers(self, ticker: str) -> Tuple[List[str], str, List[str]]:
        """Fetch direct related tickers from Massive, falling back to Finnhub.

        Returns ``(peers, source, warnings)`` with zero fabrication.
        """
        sym = _normalize_ticker(ticker)
        if not sym:
            return [], "none", ["Empty ticker symbol provided."]

        cache_key = f"related_companies:peers:{sym}"
        cached = self.cache.get(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("peers"), list):
            return (
                _clean_peer_list(cached["peers"], exclude_ticker=sym),
                str(cached.get("source") or "massive"),
                [],
            )

        warnings: List[str] = []
        client = self._get_client()

        if self.config.has_massive_key:
            wire_sym = _to_massive_wire_symbol(sym)
            url = f"{self.config.massive_base_url}/v1/related-companies/{wire_sym}"
            headers = {
                "Authorization": f"Bearer {self.config.massive_api_key}",
                "Accept": "application/json",
            }
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    payload = resp.json()
                    raw_results = payload.get("results") if isinstance(payload, dict) else None
                    peers = _clean_peer_list(raw_results, exclude_ticker=sym)
                    if peers:
                        self.cache.set(
                            cache_key,
                            {"peers": peers, "source": "massive"},
                            RELATED_CACHE_TTL_SECONDS,
                        )
                        return peers, "massive", warnings
                    warnings.append(f"Massive returned no related companies for {sym}.")
                else:
                    warnings.append(f"Massive related-companies returned HTTP {resp.status_code} for {sym}.")
            except (httpx.HTTPError, ValueError) as exc:
                logger.debug("Massive related-companies error for %s: %s", sym, type(exc).__name__)
                warnings.append(f"Massive related-companies request failed for {sym} ({type(exc).__name__}).")
        else:
            warnings.append("MASSIVE_API_KEY not configured.")

        if self.config.has_finnhub_key:
            url = f"{FINNHUB_BASE_URL}/stock/peers"
            try:
                resp = await client.get(
                    url,
                    params={"symbol": sym, "token": self.config.finnhub_api_key},
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    peers = _clean_peer_list(payload, exclude_ticker=sym)
                    if peers:
                        self.cache.set(
                            cache_key,
                            {"peers": peers, "source": "finnhub"},
                            RELATED_CACHE_TTL_SECONDS,
                        )
                        return peers, "finnhub", warnings
                    warnings.append(f"Finnhub returned no peers for {sym}.")
                else:
                    warnings.append(f"Finnhub peers returned HTTP {resp.status_code} for {sym}.")
            except (httpx.HTTPError, ValueError) as exc:
                logger.debug("Finnhub peers error for %s: %s", sym, type(exc).__name__)
                warnings.append(f"Finnhub peers request failed for {sym} ({type(exc).__name__}).")
        elif not self.config.has_massive_key:
            warnings.append("FINNHUB_API_KEY not configured.")

        return [], "none", _dedupe_warnings(warnings)

    async def fetch_ticker_metadata(self, ticker: str) -> Dict[str, Any]:
        """Fetch reference metadata from Massive ``/v3/reference/tickers/{ticker}`` (cached 24h)."""
        sym = _normalize_ticker(ticker)
        if not sym or not self.config.has_massive_key:
            return {}

        cache_key = f"related_companies:meta:{sym}"
        cached = self.cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

        wire_sym = _to_massive_wire_symbol(sym)
        url = f"{self.config.massive_base_url}/v3/reference/tickers/{wire_sym}"
        headers = {
            "Authorization": f"Bearer {self.config.massive_api_key}",
            "Accept": "application/json",
        }
        try:
            resp = await self._get_client().get(url, headers=headers)
            if resp.status_code != 200:
                logger.debug("Massive metadata HTTP %s for %s", resp.status_code, sym)
                return {}
            payload = resp.json()
            raw = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(raw, dict):
                return {}
            meta: Dict[str, Any] = {
                "ticker": _normalize_ticker(raw.get("ticker") or sym),
                "name": str(raw.get("name") or "").strip(),
                "primary_exchange": str(raw.get("primary_exchange") or "").strip(),
                "market_cap": _safe_float(raw.get("market_cap")),
                "sic_code": str(raw.get("sic_code") or "").strip(),
                "sic_description": str(raw.get("sic_description") or "").strip(),
                "total_employees": _safe_int(raw.get("total_employees")),
                "homepage_url": str(raw.get("homepage_url") or "").strip(),
                "description": str(raw.get("description") or "").strip(),
            }
            self.cache.set(cache_key, meta, METADATA_CACHE_TTL_SECONDS)
            return meta
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("Massive metadata error for %s: %s", sym, type(exc).__name__)
            return {}

    async def get_network(
        self,
        symbol: str,
        depth: int = 1,
        max_peers: int = 10,
        enrich: bool = True,
        check_mutual: bool = True,
    ) -> RelatedNetworkGraph:
        """Build a live related-companies network graph for ``symbol``."""
        root = _normalize_ticker(symbol)
        clamped_depth = max(1, min(int(depth), 2))
        clamped_max_peers = max(1, min(int(max_peers), MAX_PEERS_CAP))

        if not root:
            return build_related_network_graph(
                root_ticker="",
                adjacency={},
                depth=clamped_depth,
                source="none",
                warnings=["Empty ticker symbol provided."],
            )

        root_peers, root_source, warnings = await self.fetch_related_tickers(root)
        direct_peers = root_peers[:clamped_max_peers]
        adjacency: Dict[str, List[str]] = {root: list(direct_peers)}
        node_order: List[str] = [root] + list(direct_peers)
        node_set: Set[str] = set(node_order)

        if direct_peers and (clamped_depth == 2 or check_mutual):
            peer_limit = min(
                len(direct_peers),
                MAX_DEPTH2_EXPANSIONS if clamped_depth == 2 else MAX_DEPTH1_MUTUAL_CHECKS,
            )
            peers_to_expand = direct_peers[:peer_limit]
            peer_sem = asyncio.Semaphore(PEER_FETCH_CONCURRENCY)

            async def _fetch_one(peer_sym: str) -> Tuple[str, List[str], List[str]]:
                async with peer_sem:
                    nbrs, _, peer_warns = await self.fetch_related_tickers(peer_sym)
                    return peer_sym, nbrs, peer_warns

            results = await asyncio.gather(*(_fetch_one(p) for p in peers_to_expand))

            if clamped_depth == 1:
                allowed = {root} | set(direct_peers)
                for peer_sym, nbrs, peer_warns in results:
                    warnings.extend(peer_warns)
                    adjacency[peer_sym] = [n for n in nbrs if n in allowed and n != peer_sym]
            else:
                for peer_sym, nbrs, peer_warns in results:
                    warnings.extend(peer_warns)
                    kept: List[str] = []
                    added_new = 0
                    for nbr in nbrs:
                        if nbr == peer_sym:
                            continue
                        if nbr in node_set:
                            kept.append(nbr)
                        elif added_new < clamped_max_peers and len(node_set) < MAX_DEPTH2_NODES:
                            node_set.add(nbr)
                            node_order.append(nbr)
                            kept.append(nbr)
                            added_new += 1
                    adjacency[peer_sym] = kept

        metadata_map: Dict[str, Dict[str, Any]] = {}
        if enrich and self.config.has_massive_key and node_order:
            meta_sem = asyncio.Semaphore(META_FETCH_CONCURRENCY)

            async def _fetch_meta(sym: str) -> Tuple[str, Dict[str, Any]]:
                async with meta_sem:
                    return sym, await self.fetch_ticker_metadata(sym)

            meta_results = await asyncio.gather(*(_fetch_meta(s) for s in node_order))
            for sym, meta in meta_results:
                if meta:
                    metadata_map[sym] = meta

        return build_related_network_graph(
            root_ticker=root,
            adjacency=adjacency,
            metadata=metadata_map,
            depth=clamped_depth,
            source=root_source,
            warnings=warnings,
        )

    def get_network_sync(
        self,
        symbol: str,
        depth: int = 1,
        max_peers: int = 10,
        enrich: bool = True,
        check_mutual: bool = True,
    ) -> RelatedNetworkGraph:
        """Synchronous convenience wrapper for Streamlit and MCP callers."""

        async def _run() -> RelatedNetworkGraph:
            try:
                return await self.get_network(
                    symbol=symbol,
                    depth=depth,
                    max_peers=max_peers,
                    enrich=enrich,
                    check_mutual=check_mutual,
                )
            finally:
                await self.aclose()

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_run())

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(_run())).result()
