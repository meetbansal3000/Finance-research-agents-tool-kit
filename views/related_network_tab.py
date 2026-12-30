"""
views/related_network_tab.py - Interactive Related Companies Network (vis.js)
Institutional Streamlit workstation tab for visualizing 1-hop / 2-hop equity
peer networks sourced strictly from live Massive / Finnhub APIs (zero fabrication).
"""

from __future__ import annotations

import html
import json
from typing import Any, Callable, Dict, List, Optional, Set

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from tools.related_companies import (
    RelatedCompaniesService,
    RelatedNetworkGraph,
)
from tools.ui_components import render_stat_card

VIS_NETWORK_CDN_URL = (
    "https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js"
)

VALID_LAYOUTS: tuple[str, ...] = ("forceAtlas2Based", "barnesHut", "hierarchical")

RELATED_PEERS_DF_COLUMNS: List[str] = [
    "Ticker",
    "Name",
    "Hop",
    "Degree",
    "Mutual With Root",
    "Exchange",
    "Market Cap ($B)",
    "Industry (SIC)",
    "Source",
]

EDGE_LIST_DF_COLUMNS: List[str] = [
    "Source",
    "Target",
    "Hop",
    "Mutual",
    "Weight",
    "Data Source",
]


# ---------------------------------------------------------------------------
# Pure Testable Helpers
# ---------------------------------------------------------------------------

def _safe_json_for_script(obj: Any) -> str:
    """Serialize data to JSON safe for embedding directly inside a <script> tag."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_market_cap_short(value: Optional[float]) -> str:
    if value is None or value <= 0:
        return "N/A"
    if value >= 1e12:
        return f"${value / 1e12:.2f}T"
    if value >= 1e9:
        return f"${value / 1e9:.2f}B"
    if value >= 1e6:
        return f"${value / 1e6:.1f}M"
    return f"${value:,.0f}"


def _format_sic_label(sic_code: str, sic_description: str) -> str:
    code = str(sic_code or "").strip()
    desc = str(sic_description or "").strip()
    if code and desc:
        return f"{code} - {desc}"
    return desc or code


def build_related_peers_dataframe(graph: RelatedNetworkGraph) -> pd.DataFrame:
    """Build a structured peer directory DataFrame from a ``RelatedNetworkGraph``."""
    if not graph.nodes:
        return pd.DataFrame(columns=RELATED_PEERS_DF_COLUMNS)

    root = graph.root_ticker.upper()
    mutual_with_root: Set[str] = set()
    for edge in graph.edges:
        if not edge.mutual:
            continue
        if edge.source.upper() == root:
            mutual_with_root.add(edge.target.upper())
        elif edge.target.upper() == root:
            mutual_with_root.add(edge.source.upper())

    rows: List[Dict[str, Any]] = []
    for node in graph.nodes:
        sym = node.ticker.upper()
        if node.is_root or sym == root:
            mutual_flag = "Root"
        else:
            mutual_flag = "Yes" if sym in mutual_with_root else "No"

        mcap_b: Optional[float] = (
            round(node.market_cap / 1e9, 2)
            if (node.market_cap is not None and node.market_cap > 0)
            else None
        )
        rows.append(
            {
                "Ticker": node.ticker,
                "Name": node.name,
                "Hop": int(node.hop),
                "Degree": int(node.degree),
                "Mutual With Root": mutual_flag,
                "Exchange": node.primary_exchange,
                "Market Cap ($B)": mcap_b,
                "Industry (SIC)": _format_sic_label(node.sic_code, node.sic_description),
                "Source": node.data_source,
            }
        )

    return pd.DataFrame(rows, columns=RELATED_PEERS_DF_COLUMNS)


def _build_edges_dataframe(graph: RelatedNetworkGraph) -> pd.DataFrame:
    if not graph.edges:
        return pd.DataFrame(columns=EDGE_LIST_DF_COLUMNS)
    rows = [
        {
            "Source": edge.source,
            "Target": edge.target,
            "Hop": int(edge.hop),
            "Mutual": "Yes" if edge.mutual else "No",
            "Weight": float(edge.weight),
            "Data Source": edge.data_source,
        }
        for edge in graph.edges
    ]
    return pd.DataFrame(rows, columns=EDGE_LIST_DF_COLUMNS)


def build_vis_network_html(
    graph: RelatedNetworkGraph,
    *,
    height_px: int = 560,
    layout: str = "forceAtlas2Based",
    physics_enabled: bool = True,
) -> str:
    """Build a self-contained HTML5 vis.js network graph widget."""
    safe_height = max(320, min(int(height_px), 1200))
    canvas_height = max(240, safe_height - 104)
    chosen_layout = layout if layout in VALID_LAYOUTS else "forceAtlas2Based"
    safe_root = html.escape(graph.root_ticker or "N/A")
    safe_source = html.escape((graph.source or "none").upper())

    nodes_json = _safe_json_for_script(graph.vis_nodes)
    edges_json = _safe_json_for_script(graph.vis_edges)

    meta_map: Dict[str, Dict[str, Any]] = {}
    for node in graph.nodes:
        meta_map[node.id] = {
            "ticker": node.ticker,
            "name": node.name or "N/A",
            "hop": "Root (0)" if node.is_root else f"{node.hop}-Hop",
            "market_cap": _fmt_market_cap_short(node.market_cap),
            "sic": _format_sic_label(node.sic_code, node.sic_description) or "N/A",
            "exchange": node.primary_exchange or "N/A",
            "degree": int(node.degree),
            "source": node.data_source,
        }
    meta_json = _safe_json_for_script(meta_map)
    config_json = _safe_json_for_script(
        {
            "layout": chosen_layout,
            "physicsEnabled": bool(physics_enabled),
            "rootId": graph.root_ticker,
        }
    )

    physics_btn_label = "Pause Physics" if physics_enabled else "Resume Physics"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Related Companies Network — {safe_root}</title>
<script src="{VIS_NETWORK_CDN_URL}"></script>
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: #0b0f17;
    color: #eaecef;
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    overflow: hidden;
  }}
  .net-shell {{
    width: 100%;
    height: {safe_height}px;
    display: flex;
    flex-direction: column;
    border: 1px solid #242830;
    border-radius: 10px;
    background: #0b0f17;
    overflow: hidden;
  }}
  .net-toolbar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 7px 12px;
    background: #111622;
    border-bottom: 1px solid #1f2636;
    font-size: 11px;
    color: #cbd5e1;
  }}
  .net-legend {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }}
  .lg-item {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
  }}
  .lg-dot {{
    width: 9px;
    height: 9px;
    border-radius: 50%;
    display: inline-block;
  }}
  .lg-line {{
    width: 18px;
    height: 0;
    display: inline-block;
    border-top-width: 2px;
  }}
  .net-actions {{
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .net-badge {{
    padding: 2px 7px;
    border-radius: 5px;
    background: #1a2234;
    border: 1px solid #2c3750;
    color: #93c5fd;
    font-weight: 600;
    letter-spacing: 0.03em;
    font-size: 10px;
  }}
  .net-btn {{
    background: #1a2234;
    color: #e2e8f0;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 3px 9px;
    font-size: 11px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.12s ease;
  }}
  .net-btn:hover {{
    background: #243047;
    border-color: #475569;
  }}
  #network-canvas {{
    width: 100%;
    height: {canvas_height}px;
    flex: 1 1 auto;
    position: relative;
    background: radial-gradient(circle at 50% 45%, #111827 0%, #0b0f17 75%);
  }}
  .net-inspector {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 14px;
    padding: 8px 12px;
    min-height: 44px;
    background: #111622;
    border-top: 1px solid #1f2636;
    font-size: 11.5px;
    color: #cbd5e1;
  }}
  .ins-field {{
    display: inline-flex;
    align-items: baseline;
    gap: 5px;
    max-width: 280px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .ins-label {{
    color: #64748b;
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }}
  .ins-val {{
    color: #f8fafc;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }}
  .ins-ticker {{
    color: #fbbf24;
    font-weight: 700;
    font-size: 12.5px;
  }}
  .canvas-fallback {{
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    text-align: center;
    color: #94a3b8;
    font-size: 13px;
  }}
</style>
</head>
<body>
<div class="net-shell">
  <div class="net-toolbar">
    <div class="net-legend">
      <span class="lg-item"><span class="lg-dot" style="background:#f59e0b;border:1px solid #fde68a;"></span>Root</span>
      <span class="lg-item"><span class="lg-dot" style="background:#0ea5e9;border:1px solid #7dd3fc;"></span>1-Hop</span>
      <span class="lg-item"><span class="lg-dot" style="background:#6366f1;border:1px solid #a5b4fc;"></span>2-Hop</span>
      <span class="lg-item"><span class="lg-line" style="border-top:2px solid #10b981;"></span>Mutual</span>
      <span class="lg-item"><span class="lg-line" style="border-top:2px solid #38bdf8;"></span>One-Way &#8594;</span>
      <span class="lg-item"><span class="lg-line" style="border-top:2px dashed #64748b;"></span>2-Hop</span>
    </div>
    <div class="net-actions">
      <span class="net-badge">{safe_source}</span>
      <button type="button" id="btn-physics" class="net-btn">{html.escape(physics_btn_label)}</button>
      <button type="button" id="btn-fit" class="net-btn">Fit to Screen</button>
    </div>
  </div>

  <div id="network-canvas"></div>

  <div class="net-inspector" id="node-inspector">
    <span class="ins-field"><span class="ins-label">Selected</span><span class="ins-ticker" id="ins-ticker">{safe_root}</span></span>
    <span class="ins-field"><span class="ins-label">Name</span><span class="ins-val" id="ins-name">Click any node to inspect</span></span>
    <span class="ins-field"><span class="ins-label">Hop</span><span class="ins-val" id="ins-hop">-</span></span>
    <span class="ins-field"><span class="ins-label">Market Cap</span><span class="ins-val" id="ins-mcap">-</span></span>
    <span class="ins-field"><span class="ins-label">SIC Industry</span><span class="ins-val" id="ins-sic">-</span></span>
    <span class="ins-field"><span class="ins-label">Degree</span><span class="ins-val" id="ins-degree">-</span></span>
  </div>
</div>

<script>
(function () {{
  const rawNodes = {nodes_json};
  const rawEdges = {edges_json};
  const nodeMeta = {meta_json};
  const cfg = {config_json};

  const container = document.getElementById("network-canvas");
  const btnPhysics = document.getElementById("btn-physics");
  const btnFit = document.getElementById("btn-fit");

  const elTicker = document.getElementById("ins-ticker");
  const elName = document.getElementById("ins-name");
  const elHop = document.getElementById("ins-hop");
  const elMcap = document.getElementById("ins-mcap");
  const elSic = document.getElementById("ins-sic");
  const elDegree = document.getElementById("ins-degree");

  function setInspector(nodeId) {{
    const m = nodeMeta[nodeId];
    if (!m) {{
      return;
    }}
    elTicker.textContent = String(m.ticker || nodeId);
    elName.textContent = String(m.name || "N/A");
    elHop.textContent = String(m.hop || "-");
    elMcap.textContent = String(m.market_cap || "N/A");
    elSic.textContent = String(m.sic || "N/A");
    elDegree.textContent = String(m.degree != null ? m.degree : "-");
  }}

  if (cfg.rootId && nodeMeta[cfg.rootId]) {{
    setInspector(cfg.rootId);
  }}

  if (!window.vis || !vis.Network || !vis.DataSet) {{
    const msg = document.createElement("div");
    msg.className = "canvas-fallback";
    msg.textContent = "Unable to load vis-network from CDN (offline or blocked). Use the Peer Directory table below.";
    container.appendChild(msg);
    return;
  }}

  if (!rawNodes.length) {{
    const msg = document.createElement("div");
    msg.className = "canvas-fallback";
    msg.textContent = "No related companies available to render.";
    container.appendChild(msg);
    return;
  }}

  const data = {{
    nodes: new vis.DataSet(rawNodes),
    edges: new vis.DataSet(rawEdges)
  }};

  const isHierarchical = cfg.layout === "hierarchical";
  const solver = cfg.layout === "barnesHut" ? "barnesHut" : "forceAtlas2Based";

  const options = {{
    autoResize: true,
    interaction: {{
      hover: true,
      tooltipDelay: 120,
      navigationButtons: false,
      keyboard: false,
      zoomView: true,
      dragView: true,
      dragNodes: true
    }},
    nodes: {{
      shape: "dot",
      borderWidth: 2,
      scaling: {{
        min: 10,
        max: 42
      }},
      shadow: {{
        enabled: true,
        color: "rgba(0,0,0,0.45)",
        size: 10,
        x: 0,
        y: 3
      }}
    }},
    edges: {{
      smooth: {{
        enabled: true,
        type: isHierarchical ? "cubicBezier" : "continuous",
        roundness: 0.25
      }},
      hoverWidth: 1.5,
      selectionWidth: 2.2
    }},
    layout: isHierarchical
      ? {{
          hierarchical: {{
            enabled: true,
            direction: "UD",
            sortMethod: "directed",
            levelSeparation: 145,
            nodeSpacing: 130,
            treeSpacing: 160
          }}
        }}
      : {{
          improvedLayout: true,
          randomSeed: 42
        }},
    physics: {{
      enabled: Boolean(cfg.physicsEnabled),
      solver: isHierarchical ? "hierarchicalRepulsion" : solver,
      forceAtlas2Based: {{
        gravitationalConstant: -70,
        centralGravity: 0.015,
        springLength: 145,
        springConstant: 0.06,
        damping: 0.45,
        avoidOverlap: 0.75
      }},
      barnesHut: {{
        gravitationalConstant: -4500,
        centralGravity: 0.25,
        springLength: 140,
        springConstant: 0.04,
        damping: 0.14,
        avoidOverlap: 0.5
      }},
      hierarchicalRepulsion: {{
        nodeDistance: 140,
        springLength: 135,
        damping: 0.18
      }},
      stabilization: {{
        enabled: true,
        iterations: 160,
        updateInterval: 25
      }}
    }}
  }};

  const network = new vis.Network(container, data, options);
  let physicsOn = Boolean(cfg.physicsEnabled);

  network.on("click", function (params) {{
    if (params.nodes && params.nodes.length > 0) {{
      setInspector(params.nodes[0]);
    }}
  }});

  network.once("stabilizationIterationsDone", function () {{
    network.fit({{ animation: {{ duration: 350, easingFunction: "easeInOutQuad" }} }});
  }});

  btnPhysics.addEventListener("click", function () {{
    physicsOn = !physicsOn;
    network.setOptions({{ physics: {{ enabled: physicsOn }} }});
    btnPhysics.textContent = physicsOn ? "Pause Physics" : "Resume Physics";
  }});

  btnFit.addEventListener("click", function () {{
    network.fit({{ animation: {{ duration: 300, easingFunction: "easeInOutQuad" }} }});
  }});
}})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Main Tab Entrypoint
# ---------------------------------------------------------------------------

def render_related_network_tab(
    render_tab_info_guide: Optional[Callable[..., Any]] = None,
) -> None:
    """Render the interactive Related Companies Network (vis.js) workstation tab."""
    st.markdown("## Related Companies Network")
    if callable(render_tab_info_guide):
        try:
            render_tab_info_guide(
                "Related Companies Peer Graph (vis.js)",
                "Visualizes live 1-hop and 2-hop peer ecosystems, mutual links, and SIC industry "
                "clusters sourced strictly from Massive /v1/related-companies (with Finnhub fallback).",
            )
        except Exception:
            pass

    default_ticker = str(st.session_state.get("active_ticker", "NVDA") or "NVDA").strip().upper()

    c1, c2, c3, c4, c5 = st.columns([1.4, 1.0, 1.4, 1.5, 1.0])
    with c1:
        symbol_input = st.text_input(
            "Root Ticker",
            value=default_ticker,
            max_chars=12,
            key="rc_net_symbol_input",
        ).strip().upper()
    with c2:
        depth_label = st.selectbox(
            "Depth",
            options=["1-Hop", "2-Hop"],
            index=0,
            key="rc_net_depth_select",
        )
    with c3:
        max_peers = st.slider(
            "Max Peers",
            min_value=4,
            max_value=20,
            value=10,
            step=1,
            key="rc_net_max_peers",
        )
    with c4:
        layout = st.selectbox(
            "Layout",
            options=list(VALID_LAYOUTS),
            index=0,
            key="rc_net_layout_select",
        )
    with c5:
        st.markdown("<div style='height:1.72rem;'></div>", unsafe_allow_html=True)
        build_clicked = st.button(
            "Build Network",
            type="primary",
            width="stretch",
            key="rc_net_build_btn",
        )

    opt1, opt2, opt3 = st.columns([1.3, 1.5, 1.0])
    with opt1:
        check_mutual = st.checkbox(
            "Check Mutual Links",
            value=True,
            key="rc_net_check_mutual",
        )
    with opt2:
        enrich_meta = st.checkbox(
            "Enrich Company Metadata",
            value=False,
            help="Fetches Massive /v3/reference/tickers/{ticker} (cached 24h; off by default for 5 RPM tier).",
            key="rc_net_enrich_meta",
        )
    with opt3:
        physics_enabled = st.checkbox(
            "Physics",
            value=True,
            key="rc_net_physics_enabled",
        )

    depth_val = 2 if depth_label == "2-Hop" else 1
    req_sig = (symbol_input, depth_val, int(max_peers), bool(enrich_meta), bool(check_mutual))
    state_graph_key = "_rc_net_last_graph"
    state_sig_key = "_rc_net_last_sig"

    graph: Optional[RelatedNetworkGraph] = st.session_state.get(state_graph_key)
    last_sig = st.session_state.get(state_sig_key)

    if (build_clicked or graph is None) and symbol_input:
        with st.spinner(f"Fetching related companies network for {symbol_input}..."):
            service = RelatedCompaniesService()
            graph = service.get_network_sync(
                symbol=symbol_input,
                depth=depth_val,
                max_peers=int(max_peers),
                enrich=bool(enrich_meta),
                check_mutual=bool(check_mutual),
            )
        st.session_state[state_graph_key] = graph
        st.session_state[state_sig_key] = req_sig
        last_sig = req_sig
    elif last_sig is not None and req_sig != last_sig:
        st.caption(
            f"Showing cached graph for `{last_sig[0]}` ({last_sig[1]}-Hop, max {last_sig[2]} peers). "
            "Click **Build Network** to refresh with the updated parameters."
        )

    if graph is None:
        st.info("Enter a valid ticker symbol and click **Build Network**.")
        return

    src_upper = (graph.source or "none").upper()
    if src_upper in ("MASSIVE", "FINNHUB") and len(graph.edges) > 0:
        st.success(
            f"Live Provenance Source: **{src_upper}** — Root `{graph.root_ticker}` "
            f"({graph.depth}-Hop, {len(graph.nodes)} nodes, {len(graph.edges)} edges). "
            "Zero synthetic peers generated."
        )
    else:
        st.warning(
            "Zero-Fabrication Guard Active — No live peer links were returned "
            f"(source: `{src_upper}`). Configure `MASSIVE_API_KEY` (primary) or "
            "`FINNHUB_API_KEY` (fallback) in `.env`, or try another liquid US equity ticker."
        )

    for warn in graph.warnings:
        st.caption(f"Note: {warn}")

    metrics = graph.metrics or {}
    node_count = int(metrics.get("node_count", len(graph.nodes)))
    edge_count = int(metrics.get("edge_count", len(graph.edges)))
    mutual_count = int(metrics.get("mutual_edge_count", 0))
    density = float(metrics.get("density", 0.0))
    top_hubs = metrics.get("top_hubs") or []
    if top_hubs:
        hub_sym = str(top_hubs[0].get("ticker", "N/A"))
        hub_deg = int(top_hubs[0].get("degree", 0))
        hub_note = f"{hub_deg} connections"
    else:
        hub_sym = "N/A"
        hub_note = "No peer hubs"

    k1, k2, k3, k4, k5 = st.columns(5)
    with k1:
        st.markdown(
            render_stat_card(
                "Total Nodes",
                str(node_count),
                f"{int(metrics.get('direct_peer_count', 0))} direct",
                is_positive=(node_count > 1),
                note=f"{int(metrics.get('second_hop_count', 0))} 2-hop",
            ),
            unsafe_allow_html=True,
        )
    with k2:
        st.markdown(
            render_stat_card(
                "Total Edges",
                str(edge_count),
                f"{graph.depth}-Hop graph",
                is_positive=(edge_count > 0),
                note=f"Source: {src_upper}",
            ),
            unsafe_allow_html=True,
        )
    with k3:
        st.markdown(
            render_stat_card(
                "Mutual Links",
                str(mutual_count),
                "Bidirectional",
                is_positive=(mutual_count > 0),
                note="Confirmed pairs",
            ),
            unsafe_allow_html=True,
        )
    with k4:
        st.markdown(
            render_stat_card(
                "Graph Density",
                f"{density:.3f}",
                "Clustering ratio",
                is_positive=(density >= 0.15),
                note="2E / N(N-1)",
            ),
            unsafe_allow_html=True,
        )
    with k5:
        st.markdown(
            render_stat_card(
                "Top Hub",
                hub_sym,
                hub_note,
                is_positive=(hub_sym != "N/A"),
                note="Non-root max degree",
            ),
            unsafe_allow_html=True,
        )

    st.markdown("<div style='height:0.65rem;'></div>", unsafe_allow_html=True)

    html_str = build_vis_network_html(
        graph,
        height_px=560,
        layout=layout,
        physics_enabled=bool(physics_enabled),
    )
    components.html(html_str, height=600, scrolling=False)

    st.markdown("### Peer Directory")
    peers_df = build_related_peers_dataframe(graph)
    st.dataframe(peers_df, width="stretch", hide_index=True)

    col_sic, col_edges = st.columns([1.1, 1.9])
    with col_sic:
        st.markdown("#### SIC Industry Clusters")
        sic_clusters: Dict[str, int] = metrics.get("sic_clusters") or {}
        if sic_clusters:
            sic_df = pd.DataFrame(
                [
                    {"Industry (SIC Description)": industry, "Companies": int(count)}
                    for industry, count in sic_clusters.items()
                ]
            )
            st.dataframe(sic_df, width="stretch", hide_index=True)
        else:
            st.caption(
                "Enable **Enrich Company Metadata** and click **Build Network** "
                "to populate Massive SIC industry clusters."
            )

    with col_edges:
        st.markdown("#### Edge List")
        edges_df = _build_edges_dataframe(graph)
        if not edges_df.empty:
            st.dataframe(edges_df, width="stretch", hide_index=True)
        else:
            st.caption("No edges returned for the current ticker.")
