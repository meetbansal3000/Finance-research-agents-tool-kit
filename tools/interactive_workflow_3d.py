"""
tools/interactive_workflow_3d.py - Live Interactive 3D WebGL AI Agent Bot Org Chart

Renders an interactive Three.js (r128) 3D spatial visualization of the complete
23-agent Market Intelligence hierarchy built dynamically from
``agents.market_intelligence.schemas.AGENT_REGISTRY``:
  - Tier 1 (1 Chief): Chief Market Intelligence Officer (platinum octagonal prism bot)
  - Tier 2 (5 Leads): Division 1-5 Leads
  - Tier 3 (17 Specialists): Vertical specialist columns beneath each Division Lead

Every agent node is rendered as a stylized glowing 3D AI Agent Bot with two
expressive vertical dark capsule eyes, subtle floating bob and blink animations,
division-coded shape geometry and halo aura, and a crisp canvas label.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from agents.market_intelligence.schemas import AGENT_REGISTRY, AgentSpec

DIVISION_META: Dict[str, Dict[str, Any]] = {
    "executive": {
        "order": 0,
        "code": "EXEC",
        "short_label": "Chief Officer",
        "title": "Executive Orchestration",
        "color": "#f8fafc",
        "glow": "#e2e8f0",
        "shape": "octagon",
        "x": 0.0,
    },
    "market_news": {
        "order": 1,
        "code": "DIV 1",
        "short_label": "Market News",
        "title": "Division 1 — Market News Research",
        "color": "#ff2d55",
        "glow": "#ff6b81",
        "shape": "sphere",
        "x": -12.0,
    },
    "equity_research": {
        "order": 2,
        "code": "DIV 2",
        "short_label": "Equity Research",
        "title": "Division 2 — Equity Research",
        "color": "#2563eb",
        "glow": "#60a5fa",
        "shape": "sphere",
        "x": -6.0,
    },
    "industry_geopolitics": {
        "order": 3,
        "code": "DIV 3",
        "short_label": "Industry & Geo",
        "title": "Division 3 — Industry & Geopolitical Research",
        "color": "#f97316",
        "glow": "#fb923c",
        "shape": "cloud",
        "x": 0.0,
    },
    "market_activity": {
        "order": 4,
        "code": "DIV 4",
        "short_label": "Market Activity",
        "title": "Division 4 — Market Activity & Ownership",
        "color": "#10b981",
        "glow": "#34d399",
        "shape": "squircle",
        "x": 6.0,
    },
    "research_review": {
        "order": 5,
        "code": "DIV 5",
        "short_label": "Review Gate",
        "title": "Division 5 — Independent Research Review",
        "color": "#cbd5e1",
        "glow": "#f1f5f9",
        "shape": "triangle",
        "x": 12.6,
    },
}

_DIVISION_COLUMNS = [
    "market_news",
    "equity_research",
    "industry_geopolitics",
    "market_activity",
    "research_review",
]


def _safe_json_for_script(payload: Any) -> str:
    """Serialize Python object to JSON safely embeddable inside an HTML <script> tag."""
    raw = json.dumps(payload, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _compact_label(name: str, tier: str) -> str:
    if tier == "chief":
        return "Chief Market Intelligence Officer"
    return (
        name.replace("Head of ", "")
        .replace("Intelligence Analyst", "Intel Analyst")
        .replace("Research Analyst", "Research Analyst")
    )


def _build_topology_payload() -> Dict[str, Any]:
    """Build 3D node positions, edges, and rich metadata from AGENT_REGISTRY."""
    by_parent: Dict[str, List[AgentSpec]] = {}
    chief_spec: AgentSpec | None = None
    lead_by_div: Dict[str, AgentSpec] = {}

    for spec in AGENT_REGISTRY:
        if spec.tier == "chief":
            chief_spec = spec
        elif spec.tier == "lead":
            lead_by_div[spec.division] = spec
        else:
            if spec.parent_id:
                by_parent.setdefault(spec.parent_id, []).append(spec)

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    if chief_spec is not None:
        meta = DIVISION_META["executive"]
        nodes.append(
            {
                "agent_id": chief_spec.agent_id,
                "name": chief_spec.name,
                "label": _compact_label(chief_spec.name, chief_spec.tier),
                "tier": chief_spec.tier,
                "tier_badge": "TIER 1 · CHIEF ORCHESTRATOR",
                "division": chief_spec.division,
                "division_code": meta["code"],
                "division_title": meta["title"],
                "parent_id": None,
                "color": meta["color"],
                "glow": meta["glow"],
                "shape": meta["shape"],
                "class_name": chief_spec.class_name,
                "module_path": chief_spec.module_path,
                "implementation_path": f"{chief_spec.module_path} :: {chief_spec.class_name}",
                "responsibility": chief_spec.responsibility,
                "owned_inputs": list(chief_spec.owned_inputs),
                "excluded_scope": list(chief_spec.excluded_scope),
                "reused_modules": list(chief_spec.reused_modules),
                "x": 0.0,
                "y": 7.4,
                "z": 0.0,
                "scale": 1.32,
            }
        )

    lead_y = 3.55
    specialist_start_y = 0.45
    specialist_step_y = 2.75

    for div_key in _DIVISION_COLUMNS:
        lead = lead_by_div.get(div_key)
        if lead is None:
            continue
        meta = DIVISION_META[div_key]
        col_x = float(meta["x"])

        nodes.append(
            {
                "agent_id": lead.agent_id,
                "name": lead.name,
                "label": _compact_label(lead.name, lead.tier),
                "tier": lead.tier,
                "tier_badge": f"TIER 2 · {meta['code']} LEAD",
                "division": lead.division,
                "division_code": meta["code"],
                "division_title": meta["title"],
                "parent_id": lead.parent_id,
                "color": meta["color"],
                "glow": meta["glow"],
                "shape": meta["shape"],
                "class_name": lead.class_name,
                "module_path": lead.module_path,
                "implementation_path": f"{lead.module_path} :: {lead.class_name}",
                "responsibility": lead.responsibility,
                "owned_inputs": list(lead.owned_inputs),
                "excluded_scope": list(lead.excluded_scope),
                "reused_modules": list(lead.reused_modules),
                "x": col_x,
                "y": lead_y,
                "z": 0.0,
                "scale": 1.0,
            }
        )

        if chief_spec is not None:
            edges.append(
                {
                    "from": chief_spec.agent_id,
                    "to": lead.agent_id,
                    "kind": "review_gate" if div_key == "research_review" else "dispatch",
                    "division": div_key,
                    "color": meta["color"],
                }
            )

        specialists = by_parent.get(lead.agent_id, [])
        for idx, sp in enumerate(specialists):
            sp_y = round(specialist_start_y - idx * specialist_step_y, 2)
            nodes.append(
                {
                    "agent_id": sp.agent_id,
                    "name": sp.name,
                    "label": _compact_label(sp.name, sp.tier),
                    "tier": sp.tier,
                    "tier_badge": f"TIER 3 · {meta['code']} SPECIALIST",
                    "division": sp.division,
                    "division_code": meta["code"],
                    "division_title": meta["title"],
                    "parent_id": sp.parent_id,
                    "color": meta["color"],
                    "glow": meta["glow"],
                    "shape": meta["shape"],
                    "class_name": sp.class_name,
                    "module_path": sp.module_path,
                    "implementation_path": f"{sp.module_path} :: {sp.class_name}",
                    "responsibility": sp.responsibility,
                    "owned_inputs": list(sp.owned_inputs),
                    "excluded_scope": list(sp.excluded_scope),
                    "reused_modules": list(sp.reused_modules),
                    "x": col_x,
                    "y": sp_y,
                    "z": 0.0,
                    "scale": 0.78,
                }
            )
            edges.append(
                {
                    "from": lead.agent_id,
                    "to": sp.agent_id,
                    "kind": "review_branch" if div_key == "research_review" else "branch",
                    "division": div_key,
                    "color": meta["color"],
                }
            )

    counts = {
        "total": len(nodes),
        "chief": sum(1 for n in nodes if n["tier"] == "chief"),
        "leads": sum(1 for n in nodes if n["tier"] == "lead"),
        "specialists": sum(1 for n in nodes if n["tier"] == "specialist"),
    }

    return {
        "nodes": nodes,
        "edges": edges,
        "counts": counts,
        "chief_id": chief_spec.agent_id if chief_spec else "",
        "review_lead_id": lead_by_div["research_review"].agent_id if "research_review" in lead_by_div else "",
        "firewall_x": 9.3,
        "bus_y": 5.55,
        "divisions": [
            {
                "key": k,
                "code": DIVISION_META[k]["code"],
                "short_label": DIVISION_META[k]["short_label"],
                "color": DIVISION_META[k]["color"],
                "x": DIVISION_META[k]["x"],
            }
            for k in _DIVISION_COLUMNS
        ],
    }


def render_interactive_3d_workflow(height: int = 620) -> str:
    """Returns standalone HTML string containing the Three.js 3D AI Agent Bot org chart."""
    topology_json = _safe_json_for_script(_build_topology_payload())
    safe_height = max(420, int(height))

    html_template = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Meridian 3D AI Agent Bot Hierarchy</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; user-select: none; }
    body {
      background: radial-gradient(circle at 50% 24%, #111927 0%, #090d14 55%, #05070b 100%);
      color: #e5ecf4;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      overflow: hidden;
      width: 100vw;
      height: __HEIGHT__px;
      position: relative;
    }
    #canvas3d { width: 100%; height: 100%; display: block; cursor: grab; }
    #canvas3d:active { cursor: grabbing; }

    /* Top HUD Header */
    .hud-header {
      position: absolute;
      top: 14px;
      left: 18px;
      z-index: 12;
      pointer-events: none;
    }
    .hud-title {
      font-size: 14px;
      font-weight: 800;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: #f8fafc;
      display: flex;
      align-items: center;
      gap: 8px;
      text-shadow: 0 0 14px rgba(248, 250, 252, 0.25);
    }
    .hud-title::before {
      content: '';
      display: inline-block;
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #10b981;
      box-shadow: 0 0 10px #10b981;
      animation: livePulse 2.2s infinite ease-in-out;
    }
    @keyframes livePulse {
      0%, 100% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.45; transform: scale(0.8); }
    }
    .hud-sub {
      font-size: 11px;
      color: #94a3b8;
      margin-top: 3px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }

    /* Toolbar */
    .toolbar {
      position: absolute;
      top: 14px;
      right: 18px;
      z-index: 12;
      display: flex;
      gap: 7px;
      align-items: center;
      flex-wrap: wrap;
      justify-content: flex-end;
    }
    .btn {
      background: rgba(15, 23, 42, 0.86);
      border: 1px solid rgba(148, 163, 184, 0.28);
      color: #e2e8f0;
      padding: 6px 12px;
      border-radius: 7px;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      transition: all 0.16s ease;
      backdrop-filter: blur(8px);
    }
    .btn:hover {
      background: rgba(30, 41, 59, 0.96);
      border-color: rgba(248, 250, 252, 0.55);
      color: #ffffff;
      transform: translateY(-1px);
    }
    .btn.active-view {
      border-color: #38bdf8;
      color: #f8fafc;
      box-shadow: 0 0 12px rgba(56, 189, 248, 0.22);
    }
    .btn-primary {
      background: linear-gradient(135deg, #f8fafc 0%, #cbd5e1 100%);
      border-color: #f8fafc;
      color: #0b1120;
      font-weight: 700;
      box-shadow: 0 0 16px rgba(248, 250, 252, 0.18);
    }
    .btn-primary:hover {
      background: linear-gradient(135deg, #ffffff 0%, #e2e8f0 100%);
      color: #020617;
    }
    .btn-primary:disabled {
      opacity: 0.65;
      cursor: default;
      transform: none;
    }

    /* Legend */
    .legend {
      position: absolute;
      top: 56px;
      left: 18px;
      background: rgba(9, 14, 24, 0.78);
      border: 1px solid rgba(148, 163, 184, 0.18);
      border-radius: 7px;
      padding: 6px 11px;
      font-size: 10.5px;
      display: flex;
      gap: 11px;
      flex-wrap: wrap;
      z-index: 10;
      pointer-events: none;
      backdrop-filter: blur(6px);
    }
    .legend-item { display: flex; align-items: center; gap: 5px; color: #cbd5e1; font-weight: 500; }
    .legend-dot { width: 9px; height: 9px; display: inline-block; }
    .shape-octagon { border-radius: 2px; transform: rotate(45deg); }
    .shape-sphere { border-radius: 50%; }
    .shape-cloud { border-radius: 50% 50% 45% 45%; width: 12px; height: 8px; }
    .shape-squircle { border-radius: 3px; }
    .shape-triangle {
      width: 0 !important;
      height: 0 !important;
      border-left: 5px solid transparent;
      border-right: 5px solid transparent;
      border-bottom: 9px solid #cbd5e1;
      background: transparent !important;
    }

    /* Inspection Detail Card */
    .detail-card {
      position: absolute;
      bottom: 14px;
      left: 18px;
      width: 390px;
      max-width: calc(100vw - 36px);
      max-height: calc(__HEIGHT__px - 115px);
      overflow-y: auto;
      background: rgba(10, 15, 25, 0.93);
      border: 1px solid rgba(148, 163, 184, 0.28);
      border-left: 3px solid #f8fafc;
      border-radius: 10px;
      padding: 13px 15px;
      box-shadow: 0 14px 36px rgba(0, 0, 0, 0.55);
      backdrop-filter: blur(12px);
      z-index: 14;
      transition: opacity 0.18s ease, transform 0.18s ease;
    }
    .detail-card.collapsed {
      width: auto;
      padding: 7px 12px;
      overflow: hidden;
    }
    .detail-card.collapsed .card-body { display: none; }
    .card-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .detail-tag {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 9.5px;
      font-weight: 800;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid rgba(255, 255, 255, 0.25);
      background: rgba(255, 255, 255, 0.08);
      color: #f8fafc;
    }
    .card-toggle {
      background: transparent;
      border: 1px solid rgba(148, 163, 184, 0.25);
      color: #94a3b8;
      border-radius: 5px;
      font-size: 11px;
      padding: 2px 7px;
      cursor: pointer;
      line-height: 1.2;
    }
    .card-toggle:hover { color: #ffffff; border-color: rgba(248, 250, 252, 0.5); }
    .detail-title {
      font-size: 14.5px;
      font-weight: 700;
      color: #f8fafc;
      margin-top: 7px;
      margin-bottom: 3px;
      overflow-wrap: anywhere;
    }
    .detail-div {
      font-size: 10.5px;
      color: #94a3b8;
      margin-bottom: 7px;
      font-weight: 600;
    }
    .detail-desc {
      font-size: 11.5px;
      color: #cbd5e1;
      line-height: 1.45;
      margin-bottom: 9px;
    }
    .detail-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 6px;
      margin-bottom: 7px;
    }
    .detail-box {
      background: rgba(255, 255, 255, 0.035);
      border: 1px solid rgba(148, 163, 184, 0.16);
      padding: 6px 8px;
      border-radius: 6px;
    }
    .detail-box.full { grid-column: span 2; }
    .detail-box-label {
      color: #7c8fa6;
      font-size: 9px;
      font-weight: 700;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      margin-bottom: 2px;
    }
    .detail-box-val {
      color: #e2e8f0;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 10px;
      line-height: 1.38;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .detail-code {
      font-size: 10px;
      color: #94a3b8;
      border-top: 1px solid rgba(148, 163, 184, 0.16);
      padding-top: 6px;
      margin-top: 4px;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .detail-code code {
      background: rgba(0, 0, 0, 0.36);
      padding: 3px 6px;
      border-radius: 4px;
      color: #e2e8f0;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 9.8px;
      overflow-wrap: anywhere;
      word-break: break-word;
    }

    /* Simulation Status HUD */
    .sim-status {
      position: absolute;
      bottom: 14px;
      right: 18px;
      max-width: 470px;
      background: rgba(10, 15, 25, 0.92);
      border: 1px solid rgba(148, 163, 184, 0.25);
      border-radius: 9px;
      padding: 9px 13px;
      z-index: 12;
      font-size: 11px;
      display: flex;
      flex-direction: column;
      gap: 5px;
      backdrop-filter: blur(10px);
    }
    .sim-row {
      display: flex;
      align-items: center;
      gap: 8px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      color: #e2e8f0;
    }
    .status-dot { width: 8px; height: 8px; border-radius: 50%; background: #10b981; flex-shrink: 0; }
    .phase-pills {
      display: flex;
      gap: 4px;
      align-items: center;
    }
    .phase-pill {
      font-size: 9px;
      font-weight: 700;
      padding: 2px 6px;
      border-radius: 4px;
      background: rgba(148, 163, 184, 0.12);
      color: #64748b;
      letter-spacing: 0.04em;
    }
    .phase-pill.active {
      background: rgba(56, 189, 248, 0.22);
      color: #38bdf8;
      border: 1px solid rgba(56, 189, 248, 0.5);
    }
    .phase-pill.done {
      background: rgba(16, 185, 129, 0.2);
      color: #34d399;
    }

    /* Responsive narrow-viewport HUD (prevents overlaps at ~640px-960px) */
    @media (max-width: 960px) {
      .hud-header {
        top: 10px;
        left: 12px;
        right: 12px;
      }
      .hud-title {
        font-size: 12px;
        letter-spacing: 0.05em;
      }
      .hud-sub {
        font-size: 9.5px;
      }
      .toolbar {
        top: 52px;
        left: 12px;
        right: 12px;
        justify-content: flex-start;
        gap: 5px;
      }
      .btn {
        padding: 5px 8px;
        font-size: 10px;
      }
      .legend {
        top: 88px;
        left: 12px;
        right: 12px;
        padding: 4px 8px;
        font-size: 9.5px;
        gap: 8px;
      }
      .sim-status {
        left: 12px;
        right: 12px;
        bottom: 10px;
        max-width: none;
        padding: 7px 10px;
        font-size: 10px;
      }
      .phase-pills {
        flex-wrap: wrap;
      }
      .detail-card {
        left: 12px;
        right: 12px;
        bottom: 72px;
        width: auto;
        max-width: none;
        max-height: calc(__HEIGHT__px - 210px);
        padding: 10px 12px;
      }
      .detail-card.collapsed {
        right: auto;
        width: auto;
        bottom: 72px;
      }
      .detail-grid {
        grid-template-columns: 1fr;
      }
      .detail-box.full {
        grid-column: span 1;
      }
    }

    @media (max-width: 560px) {
      .hud-sub { display: none; }
      .toolbar { top: 38px; }
      .legend { top: 74px; }
    }
  </style>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/controls/OrbitControls.js"></script>
</head>
<body>

  <div class="hud-header">
    <div class="hud-title">23-Agent Market Intelligence Bot Hierarchy</div>
    <div class="hud-sub">1 Chief · 5 Division Leads · 17 Specialists · Fetch-Once Hub · Hard Review Firewall</div>
  </div>

  <div class="toolbar">
    <button class="btn btn-primary" id="btnSimulate">▶ Run Live Flow Simulation</button>
    <button class="btn active-view" id="btnFrontView">⊞ Front Org View</button>
    <button class="btn" id="btnOrbitView">⟲ 3D Orbit View</button>
  </div>

  <div class="legend">
    <div class="legend-item"><span class="legend-dot shape-octagon" style="background:#f8fafc"></span>Chief</div>
    <div class="legend-item"><span class="legend-dot shape-sphere" style="background:#ff2d55"></span>Div 1 News</div>
    <div class="legend-item"><span class="legend-dot shape-sphere" style="background:#2563eb"></span>Div 2 Equity</div>
    <div class="legend-item"><span class="legend-dot shape-cloud" style="background:#f97316"></span>Div 3 Industry &amp; Geo</div>
    <div class="legend-item"><span class="legend-dot shape-squircle" style="background:#10b981"></span>Div 4 Activity</div>
    <div class="legend-item"><span class="legend-dot shape-triangle"></span>Div 5 Review Firewall</div>
  </div>

  <div class="detail-card collapsed" id="detailCard">
    <div class="card-top">
      <div class="detail-tag" id="cardTag">TIER 1 · CHIEF ORCHESTRATOR</div>
      <button class="card-toggle" id="btnToggleCard" title="Expand / collapse">Details ▾</button>
    </div>
    <div class="card-body">
      <div class="detail-title" id="cardTitle">Chief Market Intelligence Officer</div>
      <div class="detail-div" id="cardDiv">Executive Orchestration</div>
      <div class="detail-desc" id="cardDesc"></div>
      <div class="detail-grid">
        <div class="detail-box">
          <div class="detail-box-label">Owned Data Slice</div>
          <div class="detail-box-val" id="cardOwned"></div>
        </div>
        <div class="detail-box">
          <div class="detail-box-label">Excluded Scope</div>
          <div class="detail-box-val" id="cardExcluded"></div>
        </div>
        <div class="detail-box full">
          <div class="detail-box-label">Reused Modules / Filings</div>
          <div class="detail-box-val" id="cardReused"></div>
        </div>
      </div>
      <div class="detail-code">
        <span>Implementation Path:</span>
        <code id="cardImpl"></code>
      </div>
    </div>
  </div>

  <div class="sim-status" id="simStatus">
    <div class="phase-pills">
      <span class="phase-pill" id="phase1Pill">P1 Dispatch</span>
      <span class="phase-pill" id="phase2Pill">P2 Synthesis</span>
      <span class="phase-pill" id="phase3Pill">P3 Firewall</span>
      <span class="phase-pill" id="phase4Pill">P4 Verify</span>
    </div>
    <div class="sim-row">
      <div class="status-dot" id="statusDot"></div>
      <span id="statusText">23 AI Agent Bots Ready · Click any bot to inspect · Drag to orbit</span>
    </div>
  </div>

  <canvas id="canvas3d"></canvas>

  <script>
    // --- DYNAMIC TOPOLOGY INJECTED FROM AGENT_REGISTRY ---
    const TOPOLOGY = __TOPOLOGY_JSON__;

    const NODES = TOPOLOGY.nodes;
    const EDGES = TOPOLOGY.edges;

    // --- THREE.JS SCENE SETUP ---
    const canvas = document.getElementById("canvas3d");
    const scene = new THREE.Scene();
    scene.fog = new THREE.FogExp2(0x070b12, 0.011);

    const viewW = window.innerWidth;
    const viewH = window.innerHeight;
    const camera = new THREE.PerspectiveCamera(40, viewW / viewH, 0.1, 220);

    const FRONT_CAM_TARGET = new THREE.Vector3(0, -1.55, 0);
    const ORBIT_CAM_TARGET = new THREE.Vector3(0.4, -1.6, 0);

    // Compute camera distance from container aspect ratio so all 5 columns stay in frame
    function computeFrontCameraPos(width, height) {
      const aspect = Math.max(0.4, width / Math.max(1, height));
      const vFovRad = THREE.MathUtils.degToRad(camera.fov);
      const halfTanV = Math.tan(vFovRad / 2);
      const halfTanH = halfTanV * aspect;
      // Full horizontal span covers Div 1 (-12) to Div 5 (+12.6) plus labels/verify arc
      const requiredHalfW = 17.6;
      const requiredHalfH = 12.2;
      const distW = requiredHalfW / halfTanH;
      const distH = requiredHalfH / halfTanV;
      const dist = Math.max(34.5, distW, distH);
      return new THREE.Vector3(0.2, -1.35, Math.min(82, dist));
    }

    function computeOrbitCameraPos(width, height) {
      const aspect = Math.max(0.4, width / Math.max(1, height));
      const scale = aspect < 1.25 ? Math.min(1.65, 1.25 / aspect) : 1.0;
      return new THREE.Vector3(-19.5 * scale, 9.2 * scale, 30.5 * scale);
    }

    let FRONT_CAM_POS = computeFrontCameraPos(viewW, viewH);
    let ORBIT_CAM_POS = computeOrbitCameraPos(viewW, viewH);
    let activeViewMode = "front";

    camera.position.copy(FRONT_CAM_POS);

    const renderer = new THREE.WebGLRenderer({ canvas: canvas, antialias: true, alpha: true });
    renderer.setSize(viewW, viewH);
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.outputEncoding = THREE.sRGBEncoding;

    const controls = new THREE.OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.06;
    controls.maxDistance = 95;
    controls.minDistance = 8;
    controls.target.copy(FRONT_CAM_TARGET);
    controls.update();

    // Smooth camera lerp state
    let camLerpActive = false;
    let camTargetPos = FRONT_CAM_POS.clone();
    let camTargetLook = FRONT_CAM_TARGET.clone();

    function moveCameraTo(pos, look) {
      camTargetPos = pos.clone();
      camTargetLook = look.clone();
      camLerpActive = true;
    }

    // Lighting — crisp rim + studio key for glossy AI agent bot silhouettes
    scene.add(new THREE.AmbientLight(0xdbeafe, 0.72));

    const keyLight = new THREE.DirectionalLight(0xffffff, 1.05);
    keyLight.position.set(12, 22, 26);
    scene.add(keyLight);

    const fillLight = new THREE.DirectionalLight(0x93c5fd, 0.55);
    fillLight.position.set(-18, 6, 18);
    scene.add(fillLight);

    const rimLight = new THREE.DirectionalLight(0xe2e8f0, 0.45);
    rimLight.position.set(0, -14, -18);
    scene.add(rimLight);

    // Subtle deep-grid floor far below for 3D depth perception
    const grid = new THREE.GridHelper(56, 28, 0x1e293b, 0x0f172a);
    grid.position.y = -12.6;
    grid.material.transparent = true;
    grid.material.opacity = 0.45;
    scene.add(grid);

    // Subtle starfield dust for spatial atmosphere
    const dustCount = 140;
    const dustPos = new Float32Array(dustCount * 3);
    for (let i = 0; i < dustCount; i++) {
      dustPos[i * 3] = (Math.random() - 0.5) * 62;
      dustPos[i * 3 + 1] = (Math.random() - 0.5) * 34;
      dustPos[i * 3 + 2] = -6 - Math.random() * 18;
    }
    const dustGeom = new THREE.BufferGeometry();
    dustGeom.setAttribute("position", new THREE.BufferAttribute(dustPos, 3));
    const dustMat = new THREE.PointsMaterial({ color: 0x64748b, size: 0.14, transparent: true, opacity: 0.45 });
    scene.add(new THREE.Points(dustGeom, dustMat));

    // --- HELPER: GLOW HALO SPRITE ---
    function makeHaloTexture(hexColor) {
      const c = document.createElement("canvas");
      c.width = 128;
      c.height = 128;
      const ctx = c.getContext("2d");
      const g = ctx.createRadialGradient(64, 64, 10, 64, 64, 62);
      g.addColorStop(0.0, hexColor + "aa");
      g.addColorStop(0.45, hexColor + "40");
      g.addColorStop(1.0, hexColor + "00");
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, 128, 128);
      const tex = new THREE.CanvasTexture(c);
      return tex;
    }

    // --- HELPER: CANVAS LABEL SPRITE ---
    function makeLabelSprite(text, hexColor, tier) {
      const c = document.createElement("canvas");
      c.width = 512;
      c.height = 112;
      const ctx = c.getContext("2d");
      ctx.clearRect(0, 0, c.width, c.height);

      const fontSize = tier === "chief" ? 29 : tier === "lead" ? 26 : 25;
      const fontWeight = "700";
      ctx.font = fontWeight + " " + fontSize + "px -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";

      // Wrap long labels cleanly into max 2 lines
      const words = String(text || "").split(" ");
      const lines = [];
      let current = "";
      const maxWidth = 450;
      for (let i = 0; i < words.length; i++) {
        const test = current ? current + " " + words[i] : words[i];
        if (ctx.measureText(test).width > maxWidth && current) {
          lines.push(current);
          current = words[i];
        } else {
          current = test;
        }
      }
      if (current) lines.push(current);
      const finalLines = lines.slice(0, 2);

      // Pill backdrop for crisp legibility
      let widest = 0;
      finalLines.forEach((ln) => {
        widest = Math.max(widest, ctx.measureText(ln).width);
      });
      const padX = 22;
      const lineH = fontSize + 6;
      const pillW = Math.min(496, widest + padX * 2);
      const pillH = finalLines.length * lineH + 14;
      const pillX = (c.width - pillW) / 2;
      const pillY = (c.height - pillH) / 2;
      const rr = 14;

      ctx.beginPath();
      ctx.moveTo(pillX + rr, pillY);
      ctx.lineTo(pillX + pillW - rr, pillY);
      ctx.quadraticCurveTo(pillX + pillW, pillY, pillX + pillW, pillY + rr);
      ctx.lineTo(pillX + pillW, pillY + pillH - rr);
      ctx.quadraticCurveTo(pillX + pillW, pillY + pillH, pillX + pillW - rr, pillY + pillH);
      ctx.lineTo(pillX + rr, pillY + pillH);
      ctx.quadraticCurveTo(pillX, pillY + pillH, pillX, pillY + pillH - rr);
      ctx.lineTo(pillX, pillY + rr);
      ctx.quadraticCurveTo(pillX, pillY, pillX + rr, pillY);
      ctx.closePath();

      ctx.fillStyle = tier === "chief" ? "rgba(15, 23, 42, 0.90)" : "rgba(8, 12, 20, 0.80)";
      ctx.fill();
      ctx.lineWidth = tier === "chief" ? 2.5 : 1.5;
      ctx.strokeStyle = tier === "specialist" ? hexColor + "66" : hexColor + "cc";
      ctx.stroke();

      ctx.fillStyle = tier === "specialist" ? "#e2e8f0" : "#f8fafc";
      const startY = c.height / 2 - ((finalLines.length - 1) * lineH) / 2;
      finalLines.forEach((ln, idx) => {
        ctx.fillText(ln, c.width / 2, startY + idx * lineH);
      });

      const tex = new THREE.CanvasTexture(c);
      tex.minFilter = THREE.LinearFilter;
      const mat = new THREE.SpriteMaterial({ map: tex, transparent: true, depthTest: false });
      const sprite = new THREE.Sprite(mat);
      const sw = tier === "chief" ? 5.3 : tier === "lead" ? 4.45 : 4.25;
      sprite.scale.set(sw, sw * (112 / 512), 1);
      sprite.renderOrder = 6;
      return sprite;
    }

    // --- HELPER: VERTICAL DARK CAPSULE / PILL EYES (r128 compatible) ---
    function createBotEyes(opts) {
      const eyeGroup = new THREE.Group();
      const radius = opts.radius || 0.115;
      const cylLen = opts.cylLen || 0.24;
      const spacing = opts.spacing || 0.26;
      const eyeY = opts.y || 0.04;
      const eyeZ = opts.z || 0.68;

      const eyeMat = new THREE.MeshStandardMaterial({
        color: 0x0b0f19,
        roughness: 0.15,
        metalness: 0.3,
        emissive: 0x020617,
        emissiveIntensity: 0.25,
      });
      const glintMat = new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0.72 });

      [-spacing, spacing].forEach((ex) => {
        const oneEye = new THREE.Group();
        oneEye.position.set(ex, eyeY, eyeZ);

        const body = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, cylLen, 14), eyeMat);
        oneEye.add(body);

        const capTop = new THREE.Mesh(new THREE.SphereGeometry(radius, 12, 10), eyeMat);
        capTop.position.y = cylLen / 2;
        oneEye.add(capTop);

        const capBot = new THREE.Mesh(new THREE.SphereGeometry(radius, 12, 10), eyeMat);
        capBot.position.y = -cylLen / 2;
        oneEye.add(capBot);

        // Crisp subtle catchlight dot on upper-left of each dark capsule eye
        const glint = new THREE.Mesh(new THREE.SphereGeometry(radius * 0.26, 8, 8), glintMat);
        glint.position.set(-radius * 0.25, cylLen * 0.28, radius * 0.85);
        oneEye.add(glint);

        eyeGroup.add(oneEye);
      });

      return eyeGroup;
    }

    // --- HELPER: EXTRUDED BEVELED POLYGON SHAPES ---
    function makeRoundedOctagonGeometry(radius, depth) {
      const shape = new THREE.Shape();
      const sides = 8;
      const angleOffset = Math.PI / 8;
      for (let i = 0; i < sides; i++) {
        const a = (i / sides) * Math.PI * 2 + angleOffset;
        const x = Math.cos(a) * radius;
        const y = Math.sin(a) * radius;
        if (i === 0) shape.moveTo(x, y);
        else shape.lineTo(x, y);
      }
      shape.closePath();
      const g = new THREE.ExtrudeGeometry(shape, {
        depth: depth,
        bevelEnabled: true,
        bevelThickness: 0.14,
        bevelSize: 0.12,
        bevelSegments: 4,
      });
      g.center();
      return g;
    }

    function makeSquircleGeometry(halfSize, cornerR, depth) {
      const s = new THREE.Shape();
      const w = halfSize;
      const h = halfSize * 0.96;
      const r = cornerR;
      s.moveTo(-w + r, -h);
      s.lineTo(w - r, -h);
      s.quadraticCurveTo(w, -h, w, -h + r);
      s.lineTo(w, h - r);
      s.quadraticCurveTo(w, h, w - r, h);
      s.lineTo(-w + r, h);
      s.quadraticCurveTo(-w, h, -w, h - r);
      s.lineTo(-w, -h + r);
      s.quadraticCurveTo(-w, -h, -w + r, -h);
      const g = new THREE.ExtrudeGeometry(s, {
        depth: depth,
        bevelEnabled: true,
        bevelThickness: 0.14,
        bevelSize: 0.1,
        bevelSegments: 4,
      });
      g.center();
      return g;
    }

    function makeRoundedTriangleGeometry(size, depth) {
      const s = new THREE.Shape();
      const pTop = new THREE.Vector2(0, size * 0.98);
      const pLeft = new THREE.Vector2(-size * 0.96, -size * 0.72);
      const pRight = new THREE.Vector2(size * 0.96, -size * 0.72);
      const blend = 0.22;

      function lerpV(a, b, t) {
        return new THREE.Vector2(a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t);
      }

      const tL1 = lerpV(pTop, pLeft, blend);
      const tL2 = lerpV(pLeft, pTop, blend);
      const lR1 = lerpV(pLeft, pRight, blend);
      const lR2 = lerpV(pRight, pLeft, blend);
      const rT1 = lerpV(pRight, pTop, blend);
      const rT2 = lerpV(pTop, pRight, blend);

      s.moveTo(tL1.x, tL1.y);
      s.lineTo(tL2.x, tL2.y);
      s.quadraticCurveTo(pLeft.x, pLeft.y, lR1.x, lR1.y);
      s.lineTo(lR2.x, lR2.y);
      s.quadraticCurveTo(pRight.x, pRight.y, rT1.x, rT1.y);
      s.lineTo(rT2.x, rT2.y);
      s.quadraticCurveTo(pTop.x, pTop.y, tL1.x, tL1.y);

      const g = new THREE.ExtrudeGeometry(s, {
        depth: depth,
        bevelEnabled: true,
        bevelThickness: 0.14,
        bevelSize: 0.09,
        bevelSegments: 4,
      });
      g.center();
      return g;
    }

    // --- SHARED BOT GEOMETRIES ---
    const geomOctagon = makeRoundedOctagonGeometry(0.92, 0.56);
    const geomSphere = new THREE.SphereGeometry(0.92, 28, 22);
    const geomSquircle = makeSquircleGeometry(0.76, 0.28, 0.58);
    const geomTriangle = makeRoundedTriangleGeometry(0.94, 0.56);

    const haloCache = {};
    function getHaloTexture(hex) {
      if (!haloCache[hex]) haloCache[hex] = makeHaloTexture(hex);
      return haloCache[hex];
    }

    // --- BUILD 23 AI AGENT BOT MESHES ---
    const botGroups = [];
    const botMap = {};
    const raycastTargets = [];

    NODES.forEach((node, idx) => {
      const group = new THREE.Group();
      group.position.set(node.x, node.y, node.z);
      group.userData = {
        agentId: node.agent_id,
        data: node,
        baseY: node.y,
        baseScale: node.scale,
        bobOffset: idx * 0.63,
        nextBlinkAt: 2.0 + Math.random() * 5.0,
        blinkTimer: 0.0,
        pulseBoost: 0.0,
      };

      const hexColor = new THREE.Color(node.color);
      const isChief = node.tier === "chief";
      const bodyMat = new THREE.MeshStandardMaterial({
        color: hexColor,
        roughness: isChief ? 0.18 : 0.26,
        metalness: node.shape === "triangle" ? 0.35 : isChief ? 0.22 : 0.14,
        emissive: hexColor,
        emissiveIntensity: isChief ? 0.28 : 0.22,
      });

      const bodyGroup = new THREE.Group();
      let eyeCfg = { radius: 0.115, cylLen: 0.24, spacing: 0.26, y: 0.03, z: 0.62 };

      if (node.shape === "octagon") {
        const octMesh = new THREE.Mesh(geomOctagon, bodyMat);
        bodyGroup.add(octMesh);
        // Subtle platinum outer halo ring around Chief bot
        const ringGeom = new THREE.RingGeometry(1.16, 1.24, 32);
        const ringMat = new THREE.MeshBasicMaterial({
          color: 0xffffff,
          transparent: true,
          opacity: 0.35,
          side: THREE.DoubleSide,
        });
        const ring = new THREE.Mesh(ringGeom, ringMat);
        ring.position.z = -0.05;
        bodyGroup.add(ring);
        eyeCfg = { radius: 0.11, cylLen: 0.28, spacing: 0.27, y: 0.02, z: 0.44 };
      } else if (node.shape === "sphere") {
        // Rounded disc/sphere AI bot head
        const sphereMesh = new THREE.Mesh(geomSphere, bodyMat);
        sphereMesh.scale.set(1.06, 0.96, 0.72);
        bodyGroup.add(sphereMesh);
        eyeCfg = { radius: 0.115, cylLen: 0.25, spacing: 0.27, y: 0.04, z: 0.64 };
      } else if (node.shape === "cloud") {
        // Multi-lobe orange cloud/blob AI bot
        const lobes = [
          { x: 0.0, y: -0.06, z: 0.0, r: 0.66 },
          { x: -0.52, y: -0.14, z: -0.04, r: 0.44 },
          { x: 0.52, y: -0.14, z: -0.04, r: 0.44 },
          { x: -0.26, y: 0.36, z: -0.02, r: 0.46 },
          { x: 0.28, y: 0.32, z: -0.02, r: 0.42 },
        ];
        lobes.forEach((l) => {
          const lobe = new THREE.Mesh(new THREE.SphereGeometry(l.r, 18, 14), bodyMat);
          lobe.scale.set(1.0, 0.95, 0.76);
          lobe.position.set(l.x, l.y, l.z);
          bodyGroup.add(lobe);
        });
        eyeCfg = { radius: 0.108, cylLen: 0.24, spacing: 0.25, y: -0.02, z: 0.51 };
      } else if (node.shape === "squircle") {
        // Emerald green rounded-cube/squircle AI bot
        const sqMesh = new THREE.Mesh(geomSquircle, bodyMat);
        bodyGroup.add(sqMesh);
        eyeCfg = { radius: 0.11, cylLen: 0.26, spacing: 0.26, y: 0.03, z: 0.45 };
      } else if (node.shape === "triangle") {
        // Silver-white rounded triangular prism / wedge AI bot
        const triMesh = new THREE.Mesh(geomTriangle, bodyMat);
        bodyGroup.add(triMesh);
        eyeCfg = { radius: 0.095, cylLen: 0.22, spacing: 0.21, y: -0.18, z: 0.43 };
      }

      bodyGroup.scale.setScalar(node.scale);
      const eyes = createBotEyes(eyeCfg);
      bodyGroup.add(eyes);

      // Soft ambient glow sprite behind bot
      const haloMat = new THREE.SpriteMaterial({
        map: getHaloTexture(node.color),
        transparent: true,
        opacity: isChief ? 0.65 : 0.48,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
      });
      const halo = new THREE.Sprite(haloMat);
      halo.scale.set(3.2 * node.scale, 3.2 * node.scale, 1);
      halo.position.z = -0.35;
      group.add(halo);

      // Crisp selection ring (shown when selected)
      const selRingGeom = new THREE.RingGeometry(1.18 * node.scale, 1.32 * node.scale, 40);
      const selRingMat = new THREE.MeshBasicMaterial({
        color: 0xffffff,
        transparent: true,
        opacity: 0.0,
        side: THREE.DoubleSide,
      });
      const selRing = new THREE.Mesh(selRingGeom, selRingMat);
      selRing.position.z = 0.02;
      group.add(selRing);

      // Floating canvas label below the bot
      const labelSprite = makeLabelSprite(node.label, node.color, node.tier);
      const labelOffsetY = isChief ? -1.85 : node.tier === "lead" ? -1.35 : -1.16;
      labelSprite.position.set(0, labelOffsetY, 0.2);
      group.add(labelSprite);

      group.add(bodyGroup);
      scene.add(group);

      // Tag children so raycasting resolves straight to the bot group
      bodyGroup.traverse((child) => {
        if (child.isMesh) {
          child.userData.botGroup = group;
          raycastTargets.push(child);
        }
      });

      group.userData.bodyMat = bodyMat;
      group.userData.bodyGroup = bodyGroup;
      group.userData.eyes = eyes;
      group.userData.halo = halo;
      group.userData.selRing = selRing;

      botGroups.push(group);
      botMap[node.agent_id] = group;
    });

    // --- HARD FIREWALL DIVIDER BETWEEN DIV 4 AND DIV 5 ---
    const fwX = TOPOLOGY.firewall_x;
    const fwLineGeom = new THREE.BufferGeometry().setFromPoints([
      new THREE.Vector3(fwX, 4.9, -0.2),
      new THREE.Vector3(fwX, -10.8, -0.2),
    ]);
    const fwLineMat = new THREE.LineDashedMaterial({
      color: 0x94a3b8,
      dashSize: 0.35,
      gapSize: 0.28,
      transparent: true,
      opacity: 0.55,
    });
    const fwLine = new THREE.Line(fwLineGeom, fwLineMat);
    fwLine.computeLineDistances();
    scene.add(fwLine);

    const fwPlaneGeom = new THREE.PlaneGeometry(0.16, 15.8);
    const fwPlaneMat = new THREE.MeshBasicMaterial({
      color: 0xcbd5e1,
      transparent: true,
      opacity: 0.08,
      side: THREE.DoubleSide,
    });
    const fwPlane = new THREE.Mesh(fwPlaneGeom, fwPlaneMat);
    fwPlane.position.set(fwX, -2.95, -0.35);
    scene.add(fwPlane);

    function makeFirewallBadge() {
      const c = document.createElement("canvas");
      c.width = 256;
      c.height = 56;
      const ctx = c.getContext("2d");
      ctx.fillStyle = "rgba(15, 23, 42, 0.88)";
      ctx.strokeStyle = "rgba(203, 213, 225, 0.55)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.roundRect ? ctx.roundRect(10, 8, 236, 40, 10) : ctx.rect(10, 8, 236, 40);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = "#e2e8f0";
      ctx.font = "700 18px ui-monospace, SFMono-Regular, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("HARD FIREWALL", 128, 28);
      const tex = new THREE.CanvasTexture(c);
      const mat = new THREE.SpriteMaterial({ map: tex, transparent: true, depthTest: false });
      const sp = new THREE.Sprite(mat);
      sp.scale.set(2.8, 0.62, 1);
      sp.position.set(fwX, 5.05, 0.2);
      return sp;
    }
    scene.add(makeFirewallBadge());

    // --- HIERARCHICAL CONDUITS & ANIMATION CURVES ---
    const conduits = [];
    const chiefGroup = botMap[TOPOLOGY.chief_id];
    const busY = TOPOLOGY.bus_y;

    function addTubeCurve(curve, colorHex, radius, opacity) {
      const geom = new THREE.TubeGeometry(curve, 24, radius, 8, false);
      const mat = new THREE.MeshBasicMaterial({
        color: new THREE.Color(colorHex),
        transparent: true,
        opacity: opacity,
      });
      const mesh = new THREE.Mesh(geom, mat);
      scene.add(mesh);
      return mesh;
    }

    EDGES.forEach((edge) => {
      const src = botMap[edge.from];
      const dst = botMap[edge.to];
      if (!src || !dst) return;

      const p1 = src.position.clone();
      const p2 = dst.position.clone();

      let curve;
      if (edge.kind === "dispatch" || edge.kind === "review_gate") {
        // Sleek orthogonal-feeling cubic curve routed via horizontal org-chart bus bar
        const c1 = new THREE.Vector3(p1.x, busY, -0.32);
        const c2 = new THREE.Vector3(p2.x, busY, -0.32);
        curve = new THREE.CubicBezierCurve3(
          new THREE.Vector3(p1.x, p1.y - 0.6, -0.32),
          c1,
          c2,
          new THREE.Vector3(p2.x, p2.y + 0.5, -0.32)
        );
        const mesh = addTubeCurve(curve, edge.color, 0.048, 0.42);
        conduits.push({ edge: edge, curve: curve, mesh: mesh });
      } else {
        // Clean vertical spine rail running just behind specialist bots
        curve = new THREE.LineCurve3(
          new THREE.Vector3(p1.x, p1.y, -0.52),
          new THREE.Vector3(p2.x, p2.y, -0.52)
        );
        const mesh = addTubeCurve(curve, edge.color, 0.036, 0.36);
        conduits.push({ edge: edge, curve: curve, mesh: mesh });
      }
    });

    // Subtle return arc for Phase 4 Verification Loop (Validation Analyst -> Chief)
    const validationNode = botMap["research_validation_analyst"];
    let verifyLoopCurve = null;
    if (validationNode && chiefGroup) {
      const vp1 = new THREE.Vector3(validationNode.position.x + 1.15, validationNode.position.y, -0.15);
      const vpMid1 = new THREE.Vector3(16.0, -1.5, 0.4);
      const vpMid2 = new THREE.Vector3(14.5, 7.6, 0.4);
      const vp2 = new THREE.Vector3(chiefGroup.position.x + 1.45, chiefGroup.position.y, -0.15);
      verifyLoopCurve = new THREE.CubicBezierCurve3(vp1, vpMid1, vpMid2, vp2);
      const loopMesh = addTubeCurve(verifyLoopCurve, "#34d399", 0.032, 0.24);
      loopMesh.userData.isVerifyLoop = true;
    }

    // --- PACKET PARTICLE POOL ---
    const activePackets = [];
    const packetGeom = new THREE.SphereGeometry(0.16, 12, 12);

    function spawnPacket(curve, colorHex, speed, reverse) {
      const mat = new THREE.MeshBasicMaterial({ color: new THREE.Color(colorHex) });
      const mesh = new THREE.Mesh(packetGeom, mat);
      const glow = new THREE.Sprite(
        new THREE.SpriteMaterial({
          map: getHaloTexture(colorHex),
          transparent: true,
          opacity: 0.9,
          blending: THREE.AdditiveBlending,
          depthWrite: false,
        })
      );
      glow.scale.set(0.95, 0.95, 1);
      mesh.add(glow);
      scene.add(mesh);
      activePackets.push({
        mesh: mesh,
        curve: curve,
        t: reverse ? 1.0 : 0.0,
        speed: speed,
        reverse: !!reverse,
      });
    }

    function clearPackets() {
      while (activePackets.length > 0) {
        const p = activePackets.pop();
        scene.remove(p.mesh);
      }
    }

    // --- INTERACTION: DETAIL CARD & RAYCASTING ---
    const detailCard = document.getElementById("detailCard");
    const btnToggleCard = document.getElementById("btnToggleCard");
    let selectedBot = null;

    function formatList(items) {
      if (!items || items.length === 0) return "None";
      return items.join(", ");
    }

    function selectBot(botGroup, expandCard) {
      if (selectedBot && selectedBot.userData.selRing) {
        selectedBot.userData.selRing.material.opacity = 0.0;
      }
      selectedBot = botGroup;
      const d = botGroup.userData.data;

      if (botGroup.userData.selRing) {
        botGroup.userData.selRing.material.color.set(d.color);
        botGroup.userData.selRing.material.opacity = 0.85;
      }

      detailCard.style.borderLeftColor = d.color;
      document.getElementById("cardTag").textContent = d.tier_badge;
      document.getElementById("cardTag").style.borderColor = d.color + "88";
      document.getElementById("cardTag").style.color = d.color;
      document.getElementById("cardTitle").textContent = d.name;
      document.getElementById("cardDiv").textContent = d.division_title;
      document.getElementById("cardDesc").textContent = d.responsibility;
      document.getElementById("cardOwned").textContent = formatList(d.owned_inputs);
      document.getElementById("cardExcluded").textContent = formatList(d.excluded_scope);
      document.getElementById("cardReused").textContent = formatList(d.reused_modules);
      document.getElementById("cardImpl").textContent = d.implementation_path;
      document.getElementById("statusDot").style.background = d.color;

      if (expandCard) {
        detailCard.classList.remove("collapsed");
        btnToggleCard.textContent = "Hide ▴";
        document.getElementById("statusText").textContent = "Inspecting: " + d.name + " (" + d.division_code + ")";
      }
    }

    btnToggleCard.addEventListener("click", (e) => {
      e.stopPropagation();
      const isCollapsed = detailCard.classList.toggle("collapsed");
      btnToggleCard.textContent = isCollapsed ? "Details ▾" : "Hide ▴";
    });

    // Default selection: Chief (starts compact so all 5 columns shine immediately)
    if (chiefGroup) selectBot(chiefGroup, false);

    // Click vs drag detection so orbiting doesn't accidentally switch selected bot
    const raycaster = new THREE.Raycaster();
    const pointer = new THREE.Vector2();
    let downX = 0;
    let downY = 0;

    canvas.addEventListener("pointerdown", (e) => {
      downX = e.clientX;
      downY = e.clientY;
      camLerpActive = false;
    });

    canvas.addEventListener("pointerup", (e) => {
      const dist = Math.hypot(e.clientX - downX, e.clientY - downY);
      if (dist > 6) return;
      const rect = canvas.getBoundingClientRect();
      pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(raycastTargets, false);
      if (hits.length > 0 && hits[0].object.userData.botGroup) {
        const bg = hits[0].object.userData.botGroup;
        bg.userData.pulseBoost = 1.0;
        selectBot(bg, true);
      }
    });

    // Subtle pointer hover cursor
    canvas.addEventListener("pointermove", (e) => {
      const rect = canvas.getBoundingClientRect();
      pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObjects(raycastTargets, false);
      canvas.style.cursor = hits.length > 0 ? "pointer" : "grab";
    });

    // --- VIEW BUTTONS ---
    const btnFrontView = document.getElementById("btnFrontView");
    const btnOrbitView = document.getElementById("btnOrbitView");

    btnFrontView.addEventListener("click", () => {
      activeViewMode = "front";
      FRONT_CAM_POS = computeFrontCameraPos(window.innerWidth, window.innerHeight);
      btnFrontView.classList.add("active-view");
      btnOrbitView.classList.remove("active-view");
      moveCameraTo(FRONT_CAM_POS, FRONT_CAM_TARGET);
      document.getElementById("statusText").textContent = "Front Org Chart View · Click any of the 23 AI bots";
    });

    btnOrbitView.addEventListener("click", () => {
      activeViewMode = "orbit";
      ORBIT_CAM_POS = computeOrbitCameraPos(window.innerWidth, window.innerHeight);
      btnOrbitView.classList.add("active-view");
      btnFrontView.classList.remove("active-view");
      moveCameraTo(ORBIT_CAM_POS, ORBIT_CAM_TARGET);
      document.getElementById("statusText").textContent = "3D Orbit View · Drag to rotate, scroll to zoom";
    });

    // --- 4-PHASE LIVE FLOW SIMULATION ---
    let isSimulating = false;
    const btnSimulate = document.getElementById("btnSimulate");
    const phasePills = [
      document.getElementById("phase1Pill"),
      document.getElementById("phase2Pill"),
      document.getElementById("phase3Pill"),
      document.getElementById("phase4Pill"),
    ];

    function setPhaseIndicator(activeIdx) {
      phasePills.forEach((pill, i) => {
        pill.classList.remove("active", "done");
        if (activeIdx >= 0 && i < activeIdx) pill.classList.add("done");
        else if (i === activeIdx) pill.classList.add("active");
      });
    }

    function pulseDivision(divKey) {
      botGroups.forEach((g) => {
        if (g.userData.data.division === divKey) {
          g.userData.pulseBoost = 1.0;
        }
      });
    }

    function runSimulation() {
      if (isSimulating) return;
      isSimulating = true;
      btnSimulate.disabled = true;
      clearPackets();

      // Phase 1: Parallel dispatch — Chief -> Div 1-4 Leads -> 14 Specialists
      setPhaseIndicator(0);
      document.getElementById("statusDot").style.background = "#38bdf8";
      document.getElementById("statusText").textContent =
        "Phase 1/4: Parallel Dispatch — Chief -> Divisions 1-4 Leads -> 14 Specialists";
      if (chiefGroup) chiefGroup.userData.pulseBoost = 1.0;

      conduits.forEach((c) => {
        if (c.edge.kind === "dispatch") {
          spawnPacket(c.curve, c.edge.color, 0.017, false);
        }
      });
      setTimeout(() => {
        conduits.forEach((c) => {
          if (c.edge.kind === "branch") {
            spawnPacket(c.curve, c.edge.color, 0.021, false);
          }
        });
        ["market_news", "equity_research", "industry_geopolitics", "market_activity"].forEach(pulseDivision);
      }, 900);

      // Phase 2: Synthesis — Specialists -> Leads 1-4 -> Chief (frozen dossiers)
      setTimeout(() => {
        setPhaseIndicator(1);
        document.getElementById("statusDot").style.background = "#f59e0b";
        document.getElementById("statusText").textContent =
          "Phase 2/4: Synthesis — 14 Specialists -> Leads 1-4 -> Chief (frozen dossiers)";
        conduits.forEach((c) => {
          if (c.edge.kind === "branch") {
            spawnPacket(c.curve, "#fbbf24", 0.02, true);
          }
        });
      }, 2500);

      setTimeout(() => {
        conduits.forEach((c) => {
          if (c.edge.kind === "dispatch") {
            spawnPacket(c.curve, "#fbbf24", 0.018, true);
          }
        });
        if (chiefGroup) chiefGroup.userData.pulseBoost = 1.0;
      }, 3400);

      // Phase 3: Hard-Firewall Independent Review — Chief -> Div 5 Lead -> Bull, Bear, Validation
      setTimeout(() => {
        setPhaseIndicator(2);
        document.getElementById("statusDot").style.background = "#cbd5e1";
        document.getElementById("statusText").textContent =
          "Phase 3/4: Hard-Firewall Review — Chief -> Div 5 Lead -> Bull, Bear, Validation Bots";
        fwPlane.material.opacity = 0.28;
        fwLineMat.opacity = 0.95;
        conduits.forEach((c) => {
          if (c.edge.kind === "review_gate") {
            spawnPacket(c.curve, "#f8fafc", 0.019, false);
          }
        });
      }, 5000);

      setTimeout(() => {
        conduits.forEach((c) => {
          if (c.edge.kind === "review_branch") {
            spawnPacket(c.curve, "#e2e8f0", 0.021, false);
          }
        });
        pulseDivision("research_review");
      }, 5900);

      // Phase 4: Verification Loop & Final Verdict — Validation -> Chief (HMAC Provenance Verified)
      setTimeout(() => {
        setPhaseIndicator(3);
        document.getElementById("statusDot").style.background = "#10b981";
        document.getElementById("statusText").textContent =
          "Phase 4/4: Verification Loop — Validation -> Chief (HMAC Provenance Verified)";
        if (verifyLoopCurve) {
          spawnPacket(verifyLoopCurve, "#34d399", 0.016, false);
          setTimeout(() => spawnPacket(verifyLoopCurve, "#a7f3d0", 0.018, false), 350);
        }
        if (validationNode) validationNode.userData.pulseBoost = 1.0;
        if (chiefGroup) chiefGroup.userData.pulseBoost = 1.0;
      }, 7400);

      // Complete
      setTimeout(() => {
        setPhaseIndicator(4);
        fwPlane.material.opacity = 0.08;
        fwLineMat.opacity = 0.55;
        document.getElementById("statusDot").style.background = "#10b981";
        document.getElementById("statusText").textContent =
          "PASS · All 23 AI Agent Bots completed · HMAC-SHA256 Provenance Verified";
        clearPackets();
        isSimulating = false;
        btnSimulate.disabled = false;
      }, 9600);
    }

    btnSimulate.addEventListener("click", runSimulation);

    // --- RESIZE HANDLER ---
    window.addEventListener("resize", () => {
      const w = window.innerWidth;
      const h = window.innerHeight;
      camera.aspect = w / Math.max(1, h);
      camera.updateProjectionMatrix();
      renderer.setSize(w, h);
      FRONT_CAM_POS = computeFrontCameraPos(w, h);
      ORBIT_CAM_POS = computeOrbitCameraPos(w, h);
      if (activeViewMode === "front") {
        moveCameraTo(FRONT_CAM_POS, FRONT_CAM_TARGET);
      } else {
        moveCameraTo(ORBIT_CAM_POS, ORBIT_CAM_TARGET);
      }
    });

    // --- RENDER LOOP ---
    const clock = new THREE.Clock();

    function animate() {
      requestAnimationFrame(animate);
      const dt = Math.min(clock.getDelta(), 0.05);
      const t = clock.elapsedTime;

      // Subtle camera transition when switching between Front Org View & 3D Orbit View
      if (camLerpActive) {
        camera.position.lerp(camTargetPos, 0.08);
        controls.target.lerp(camTargetLook, 0.08);
        if (camera.position.distanceTo(camTargetPos) < 0.08) {
          camLerpActive = false;
        }
      }

      // Animate all 23 AI agent bots: floating bob, gentle eye blink, selection glow & pulse
      botGroups.forEach((g) => {
        const u = g.userData;
        g.position.y = u.baseY + Math.sin(t * 1.4 + u.bobOffset) * 0.085;

        // Gentle eye blink
        if (t > u.nextBlinkAt) {
          u.blinkTimer = 0.16;
          u.nextBlinkAt = t + 3.2 + Math.random() * 5.0;
        }
        if (u.blinkTimer > 0) {
          u.blinkTimer = Math.max(0, u.blinkTimer - dt);
          const phase = Math.sin((u.blinkTimer / 0.16) * Math.PI);
          u.eyes.scale.y = Math.max(0.12, 1.0 - phase * 0.88);
        } else {
          u.eyes.scale.y = 1.0;
        }

        // Subtle pulse boost on click or simulation step
        if (u.pulseBoost > 0.005) {
          u.pulseBoost *= 0.92;
          const sc = u.baseScale * (1.0 + u.pulseBoost * 0.24);
          u.bodyGroup.scale.setScalar(sc);
          u.bodyMat.emissiveIntensity = 0.24 + u.pulseBoost * 0.65;
          u.halo.material.opacity = 0.5 + u.pulseBoost * 0.45;
        } else {
          u.pulseBoost = 0;
          u.bodyGroup.scale.setScalar(u.baseScale);
          u.bodyMat.emissiveIntensity = u.data.tier === "chief" ? 0.28 : 0.22;
          u.halo.material.opacity = u.data.tier === "chief" ? 0.65 : 0.48;
        }
      });

      // Update flowing data packets
      for (let i = activePackets.length - 1; i >= 0; i--) {
        const p = activePackets[i];
        p.t += p.reverse ? -p.speed : p.speed;
        if (p.t < 0.0 || p.t > 1.0) {
          scene.remove(p.mesh);
          activePackets.splice(i, 1);
          continue;
        }
        p.mesh.position.copy(p.curve.getPoint(p.t));
      }

      controls.update();
      renderer.render(scene, camera);
    }

    animate();
  </script>
</body>
</html>
"""
    return (
        html_template.replace("__HEIGHT__", str(safe_height))
        .replace("__TOPOLOGY_JSON__", topology_json)
    )
