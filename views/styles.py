"""
views/styles.py
Meridian Institutional Design System CSS styles for dashboard.py.
"""

from __future__ import annotations

import streamlit as st


def apply_dashboard_styles() -> None:
    """Inject Meridian dark theme and component styling."""
    st.markdown("""
    <style>
        /* -------------------------------------------------------------
           INSTITUTIONAL DESIGN SYSTEM (Meridian Redesign)
           Deep obsidian canvas, frosted glass luminescence, Apple blue/green
           status accents, and precision tabular numerals.
           ------------------------------------------------------------- */
        :root {
            color-scheme: dark;
            --bg-base: #000000;
            --bg-sidebar: #08080A;
            --bg-card: #0E0E12;
            --bg-elevated: #16161C;
            --bg-subtle: #1C1C24;
            --border-subtle: rgba(255, 255, 255, 0.08);
            --border-strong: rgba(255, 255, 255, 0.16);
            --text-primary: #FFFFFF;
            --text-secondary: #86868B;
            --text-muted: #6E6E73;
            --accent-blue: #2997FF;
            --accent-blue-hover: #0077ED;
            --accent-blue-subtle: rgba(41, 151, 255, 0.14);
            --status-green: #30D158;
            --status-green-subtle: rgba(48, 209, 88, 0.14);
            --status-red: #FF453A;
            --status-red-subtle: rgba(255, 69, 58, 0.14);
            --status-amber: #FF9F0A;
            --status-amber-subtle: rgba(255, 159, 10, 0.14);
            --radius-sm: 8px;
            --radius-md: 16px;
            --radius-lg: 24px;
            --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Plus Jakarta Sans", "Inter", -apple-system, sans-serif;
            --font-mono: "JetBrains Mono", "SF Mono", Menlo, Consolas, monospace;
        }

        /* Global Typography & Canvas */
        html, body, [class*="css"], .stApp {
            font-family: var(--font-sans) !important;
            background-color: var(--bg-base) !important;
            color: var(--text-primary) !important;
            -webkit-font-smoothing: antialiased;
            letter-spacing: -0.015em;
        }

        [data-testid="stAppViewContainer"], [data-testid="stMain"] {
            background-color: var(--bg-base) !important;
            color: var(--text-primary) !important;
        }

        [data-testid="stHeader"] {
            background: rgba(8, 8, 10, 0.78) !important;
            backdrop-filter: blur(28px) !important;
            -webkit-backdrop-filter: blur(28px) !important;
            border-bottom: 1px solid var(--border-subtle) !important;
        }

        .main .block-container {
            max-width: 100% !important;
            padding: 0.25rem 0.5rem 2rem !important;
        }

        header[data-testid="stHeader"] {
            background: transparent !important;
            border-bottom: none !important;
        }

        footer { display: none !important; }
        #MainMenu { visibility: hidden !important; }

        iframe {
            border: none !important;
            overflow: hidden !important;
        }

        /* Headings */
        h1, h2, h3, h4, h5, h6 {
            font-family: var(--font-sans) !important;
            color: var(--text-primary) !important;
            font-weight: 700 !important;
            letter-spacing: -0.025em !important;
        }

        .header-style {
            font-size: 1.85rem !important;
            font-weight: 700 !important;
            color: #FFFFFF !important;
            letter-spacing: -0.03em !important;
            margin: 0 0 0.35rem 0 !important;
            line-height: 1.2 !important;
        }

        .meridian-intro {
            color: var(--text-secondary) !important;
            font-size: 0.92rem !important;
            line-height: 1.55 !important;
            max-width: 980px !important;
            margin-bottom: 1.25rem !important;
        }

        /* =========================================================================
           RESPONSIVE SIDEBAR HIERARCHY (Collapsible on <768px so stMain never overlaps)
           ========================================================================= */
        section[data-testid="stSidebar"] {
            background-color: #070B12 !important;
            border-right: 1px solid rgba(255, 255, 255, 0.08) !important;
        }

        section[data-testid="stSidebar"] > div {
            background-color: #070B12 !important;
            padding: 1.25rem 0.85rem 2rem 0.85rem !important;
        }

        /* Native CSS active-nav highlight without JS setInterval polling */
        section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) {
            background: #111827 !important;
            border-left: 3.5px solid #10B981 !important;
            border-radius: 8px !important;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.45) !important;
        }
        section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) p,
        section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) span {
            color: #FFFFFF !important;
            font-weight: 600 !important;
        }

        /* Ambient Spotlight Background Glow */
        .stApp::before {
            content: "" !important;
            position: fixed !important;
            top: 0 !important;
            left: 50% !important;
            transform: translateX(-50%) !important;
            width: 1200px !important;
            height: 600px !important;
            background: radial-gradient(ellipse 65% 45% at 50% 0%, rgba(41, 151, 255, 0.16), rgba(0, 0, 0, 0) 75%) !important;
            pointer-events: none !important;
            z-index: 0 !important;
        }

        /* macOS Window Chrome and StatsCard Hover Physics */
        .mac-window {
            background: rgba(14, 14, 18, 0.78) !important;
            border: 1px solid rgba(255, 255, 255, 0.08) !important;
            border-radius: 1.25rem !important;
            padding: 1.35rem 1.5rem !important;
            backdrop-filter: blur(20px) !important;
            -webkit-backdrop-filter: blur(20px) !important;
            position: relative !important;
            overflow: hidden !important;
            transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease !important;
        }
        .mac-window:hover {
            transform: translateY(-5px) !important;
            border-color: rgba(41, 151, 255, 0.35) !important;
            box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(41, 151, 255, 0.12) !important;
        }
        .mac-dots {
            display: flex !important;
            align-items: center !important;
            gap: 6px !important;
        }
        .mac-dot {
            width: 10px !important;
            height: 10px !important;
            border-radius: 50% !important;
            display: inline-block !important;
        }
        .mac-dot-red { background: #FF5F56 !important; }
        .mac-dot-yellow { background: #FFBD2E !important; }
        .mac-dot-green { background: #27C93F !important; }

        /* Gradient Typography & Badges */
        .header-gradient {
            background: linear-gradient(135deg, #2997FF 0%, #A855F7 50%, #FFFFFF 100%) !important;
            -webkit-background-clip: text !important;
            -webkit-text-fill-color: transparent !important;
        }
        .hero-badge {
            display: inline-flex !important;
            align-items: center !important;
            gap: 7px !important;
            padding: 4px 13px !important;
            border-radius: 9999px !important;
            background: rgba(41, 151, 255, 0.10) !important;
            border: 1px solid rgba(41, 151, 255, 0.25) !important;
            color: #2997FF !important;
            font-size: 0.75rem !important;
            font-family: var(--font-mono) !important;
            font-weight: 600 !important;
            margin-bottom: 0.85rem !important;
        }
        .hero-badge-dot {
            width: 6px !important;
            height: 6px !important;
            border-radius: 50% !important;
            background: #2997FF !important;
            box-shadow: 0 0 8px #2997FF !important;
        }

        /* Zero double scrollbars */
        ::-webkit-scrollbar {
            display: none !important;
            width: 0px !important;
            height: 0px !important;
        }
        html, body, .stApp {
            scrollbar-width: none !important;
            -ms-overflow-style: none !important;
        }

        /* Style the radiogroup container */
        section[data-testid="stSidebar"] [data-testid="stRadio"] > div,
        section[data-testid="stSidebar"] [role="radiogroup"],
        section[data-testid="stSidebar"] .e1dm8mpf0 {
            display: flex !important;
            flex-direction: column !important;
            gap: 4px !important;
        }

        /* Option item / row */
        section[data-testid="stSidebar"] [data-testid="stRadioOption"],
        section[data-testid="stSidebar"] .e1dm8mpf1,
        section[data-testid="stSidebar"] .e1dm8mpf2,
        section[data-testid="stSidebar"] [role="radiogroup"] label {
            display: flex !important;
            align-items: center !important;
            padding: 8px 12px !important;
            border-radius: 8px !important;
            background: transparent !important;
            border: 1px solid transparent !important;
            border-left: 3.5px solid transparent !important;
            cursor: pointer !important;
            transition: all 0.15s ease-in-out !important;
            margin-bottom: 2px !important;
            width: 100% !important;
            box-sizing: border-box !important;
        }

        /* Unselected Label Text */
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] p,
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] span,
        section[data-testid="stSidebar"] .e1dm8mpf2 p,
        section[data-testid="stSidebar"] [role="radiogroup"] label div[data-testid="stMarkdownContainer"] p,
        section[data-testid="stSidebar"] [role="radiogroup"] label span {
            color: #8E9BAE !important;
            font-size: 0.85rem !important;
            font-weight: 500 !important;
            letter-spacing: -0.01em !important;
            margin: 0 !important;
            line-height: 1.35 !important;
            transition: color 0.15s ease !important;
        }

        /* Hover state for unselected */
        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover,
        section[data-testid="stSidebar"] .e1dm8mpf2:hover,
        section[data-testid="stSidebar"] [role="radiogroup"] label:hover {
            background: rgba(255, 255, 255, 0.04) !important;
        }
        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover p,
        section[data-testid="stSidebar"] .e1dm8mpf2:hover p,
        section[data-testid="stSidebar"] [role="radiogroup"] label:hover div[data-testid="stMarkdownContainer"] p {
            color: #FFFFFF !important;
        }

        /* Hollow Circle for Unselected (Matches media_1792025956452_a11213e0.png) */
        section[data-testid="stSidebar"] .e1dm8mpf4,
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] div:first-child > div:first-child,
        section[data-testid="stSidebar"] [role="radiogroup"] label div[data-testid="stWidgetSelection"] > div,
        section[data-testid="stSidebar"] [role="radiogroup"] label > div:first-child > div {
            border-color: rgba(255, 255, 255, 0.28) !important;
            background-color: transparent !important;
            width: 14px !important;
            height: 14px !important;
            min-width: 14px !important;
            max-width: 14px !important;
            border-radius: 50% !important;
            border-width: 1.5px !important;
            border-style: solid !important;
            box-shadow: none !important;
            transition: all 0.15s ease !important;
            margin-right: 11px !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
        }

        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover .e1dm8mpf4,
        section[data-testid="stSidebar"] [role="radiogroup"] label:hover div[data-testid="stWidgetSelection"] > div {
            border-color: rgba(255, 255, 255, 0.55) !important;
        }

        /* Hide inner dot when unselected */
        section[data-testid="stSidebar"] .e1dm8mpf5 {
            display: none !important;
        }

        /* ACTIVE / SELECTED ROW (Matches media_1792025956452_a11213e0.png) */
        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked),
        section[data-testid="stSidebar"] .e1dm8mpf1:has(input:checked),
        section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked),
        section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked),
        section[data-testid="stSidebar"] .meridian-active-nav {
            background: #111827 !important;
            border: 1px solid rgba(255, 255, 255, 0.08) !important;
            border-left: 3.5px solid #10B981 !important;
            border-radius: 8px !important;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.5) !important;
        }

        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) p,
        section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked) p,
        section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) div[data-testid="stMarkdownContainer"] p,
        section[data-testid="stSidebar"] .meridian-active-nav p {
            color: #FFFFFF !important;
            font-weight: 600 !important;
        }

        /* ACTIVE Radio Circle (Glowing green circle with white inner dot) */
        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) .e1dm8mpf4,
        section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked) .e1dm8mpf4,
        section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) div[data-testid="stWidgetSelection"] > div,
        section[data-testid="stSidebar"] .meridian-active-nav .e1dm8mpf4 {
            border-color: #10B981 !important;
            background-color: #10B981 !important;
            box-shadow: 0 0 10px rgba(16, 185, 129, 0.6) !important;
            position: relative !important;
        }

        section[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:checked) .e1dm8mpf5,
        section[data-testid="stSidebar"] .e1dm8mpf2:has(input:checked) .e1dm8mpf5,
        section[data-testid="stSidebar"] .meridian-active-nav .e1dm8mpf5 {
            display: block !important;
            width: 4px !important;
            height: 4px !important;
            border-radius: 50% !important;
            background: #FFFFFF !important;
            position: absolute !important;
            top: 50% !important;
            left: 50% !important;
            transform: translate(-50%, -50%) !important;
        }

        section[data-testid="stSidebar"] hr {
            border-color: var(--border-subtle) !important;
            margin: 1rem 0 !important;
        }

        /* Cards & Unboxed Surfaces */
        .meridian-card {
            background: rgba(14, 14, 18, 0.78);
            border: 1px solid rgba(255, 255, 255, 0.08);
            border-radius: 1.25rem;
            padding: 1.5rem;
            height: 100%;
            transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease;
            backdrop-filter: blur(20px);
            -webkit-backdrop-filter: blur(20px);
            position: relative;
        }

        .meridian-card:hover {
            transform: translateY(-5px);
            border-color: rgba(41, 151, 255, 0.35);
            box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(41, 151, 255, 0.12);
        }

        .meridian-card-label {
            color: var(--text-secondary);
            font-size: 0.72rem;
            font-weight: 600;
            letter-spacing: 0.06em;
            text-transform: uppercase;
        }

        .meridian-card-value {
            color: #FFFFFF;
            font-size: 1.85rem;
            font-weight: 700;
            letter-spacing: -0.03em;
            margin: 0.35rem 0 0.15rem;
            font-variant-numeric: tabular-nums;
        }

        .meridian-card-note {
            color: var(--text-muted);
            font-size: 0.80rem;
            line-height: 1.45;
        }

        /* Global Metric Styling & Clean Tabular Display */
        div[data-testid="stMetric"] {
            background: var(--bg-card) !important;
            padding: 0.75rem 0.95rem !important;
            border-radius: var(--radius-md) !important;
            border: 1px solid var(--border-subtle) !important;
            overflow: visible !important;
            transition: border-color 0.2s ease !important;
        }

        div[data-testid="stMetric"]:hover {
            border-color: var(--border-strong) !important;
        }

        div[data-testid="stMetricLabel"] {
            overflow: visible !important;
            white-space: normal !important;
        }

        div[data-testid="stMetricLabel"] p {
            font-size: 0.75rem !important;
            font-weight: 500 !important;
            color: var(--text-secondary) !important;
            text-transform: uppercase !important;
            letter-spacing: 0.04em !important;
            margin-bottom: 0.2rem !important;
            overflow: visible !important;
            white-space: nowrap !important;
        }

        div[data-testid="stMetricValue"] {
            overflow: visible !important;
            white-space: nowrap !important;
            text-overflow: clip !important;
        }

        div[data-testid="stMetricValue"] > div {
            font-size: clamp(0.95rem, 1.35vw, 1.30rem) !important;
            font-weight: 700 !important;
            font-family: var(--font-mono) !important;
            color: #FFFFFF !important;
            font-variant-numeric: tabular-nums !important;
            overflow: visible !important;
            text-overflow: clip !important;
            white-space: nowrap !important;
        }

        div[data-testid="stMetricDelta"] {
            font-size: 0.78rem !important;
            font-weight: 600 !important;
        }

        /* Badge Tags */
        .badge {
            display: inline-block;
            font-size: 0.68rem;
            font-weight: 600;
            letter-spacing: 0.04em;
            text-transform: uppercase;
            padding: 0.25rem 0.65rem;
            border-radius: 9999px;
            margin-right: 0.4rem;
        }

        .badge-audited {
            background: var(--status-green-subtle);
            color: var(--status-green);
            border: 1px solid rgba(48, 209, 88, 0.3);
        }

        .badge-assumption {
            background: var(--status-amber-subtle);
            color: var(--status-amber);
            border: 1px solid rgba(255, 159, 10, 0.3);
        }

        .badge-estimated {
            background: var(--accent-blue-subtle);
            color: var(--accent-blue);
            border: 1px solid rgba(41, 151, 255, 0.3);
        }

        /* Streamlit Native Bordered Containers */
        [data-testid="stVerticalBlockBorderWrapper"] > div {
            background: var(--bg-card) !important;
            border: 1px solid var(--border-subtle) !important;
            border-radius: var(--radius-md) !important;
        }

        /* Apple Segmented Control Tabs */
        .stTabs [data-baseweb="tab-list"] {
            background: #141418 !important;
            border-radius: 9999px !important;
            padding: 4px !important;
            border: 1px solid var(--border-subtle) !important;
            gap: 4px !important;
            margin-bottom: 1.25rem !important;
        }

        .stTabs [data-baseweb="tab"] {
            height: 34px !important;
            background: transparent !important;
            border-radius: 9999px !important;
            color: var(--text-secondary) !important;
            font-weight: 500 !important;
            font-size: 0.84rem !important;
            padding: 0 18px !important;
            border-bottom: none !important;
            transition: all 0.15s ease !important;
        }

        .stTabs [data-baseweb="tab"]:hover {
            color: #FFFFFF !important;
        }

        .stTabs [aria-selected="true"] {
            background: #FFFFFF !important;
            color: #000000 !important;
            border-bottom: none !important;
            font-weight: 600 !important;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.4) !important;
        }

        /* Form Inputs */
        [data-testid="stTextInput"] input,
        [data-testid="stNumberInput"] input,
        [data-testid="stTextArea"] textarea,
        [data-baseweb="select"] > div {
            background-color: #0A0A0C !important;
            border: 1px solid var(--border-subtle) !important;
            color: var(--text-primary) !important;
            border-radius: var(--radius-sm) !important;
            font-size: 0.88rem !important;
        }

        [data-testid="stTextInput"] input:focus,
        [data-testid="stNumberInput"] input:focus,
        [data-testid="stTextArea"] textarea:focus,
        [data-baseweb="select"] > div:focus-within {
            border-color: var(--accent-blue) !important;
            box-shadow: 0 0 0 1px var(--accent-blue) !important;
        }

        /* Apple Tactile Buttons */
        div.stButton > button, [data-testid="stDownloadButton"] button {
            min-height: 2.35rem !important;
            border-radius: 9999px !important;
            font-weight: 500 !important;
            font-size: 0.85rem !important;
            background: rgba(255, 255, 255, 0.07) !important;
            border: 1px solid rgba(255, 255, 255, 0.10) !important;
            color: #FFFFFF !important;
            transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1) !important;
        }

        div.stButton > button:hover, [data-testid="stDownloadButton"] button:hover {
            background: rgba(255, 255, 255, 0.14) !important;
            border-color: rgba(255, 255, 255, 0.20) !important;
            color: #FFFFFF !important;
            transform: scale(1.01) !important;
        }

        div.stButton > button[kind="primary"], [data-testid="stFormSubmitButton"] > button {
            background: #FFFFFF !important;
            border: 1px solid #FFFFFF !important;
            color: #000000 !important;
            font-weight: 600 !important;
            border-radius: 9999px !important;
        }

        div.stButton > button[kind="primary"]:hover, [data-testid="stFormSubmitButton"] > button:hover {
            background: #E5E5EA !important;
            border-color: #E5E5EA !important;
            color: #000000 !important;
            transform: scale(1.02) !important;
        }

        /* Popover */
        [data-testid="stPopoverBody"] {
            background-color: #121216 !important;
            border: 1px solid var(--border-strong) !important;
            color: var(--text-primary) !important;
            box-shadow: 0 16px 40px rgba(0, 0, 0, 0.8) !important;
            border-radius: var(--radius-md) !important;
        }

        /* Dataframe & Tables */
        [data-testid="stDataFrame"], [data-testid="stTable"] {
            border: 1px solid var(--border-subtle) !important;
            border-radius: var(--radius-md) !important;
            background: var(--bg-card) !important;
        }

        .info-header {
            display: flex;
            align-items: center;
            gap: 6px;
            font-size: 0.98rem;
            font-weight: 700;
            color: var(--accent-blue);
            margin-bottom: 0.4rem;
        }

        /* StatsCard Component with Hover Lift Physics (media_1793211276027_741cac94.jpg) */
        .stats-card {
            background: rgba(14, 14, 18, 0.78) !important;
            border: 1px solid rgba(255, 255, 255, 0.08) !important;
            border-radius: 1.25rem !important;
            padding: 1.35rem 1.45rem !important;
            transition: transform 0.24s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.24s ease, box-shadow 0.24s ease !important;
            backdrop-filter: blur(20px) !important;
            -webkit-backdrop-filter: blur(20px) !important;
            position: relative !important;
            overflow: hidden !important;
        }
        .stats-card:hover {
            transform: translateY(-5px) !important;
            border-color: rgba(41, 151, 255, 0.35) !important;
            box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(41, 151, 255, 0.12) !important;
        }
    </style>
    """, unsafe_allow_html=True)
