"""
views/styles.py
Meridian Institutional Design System CSS styles for dashboard.py.
Human-crafted matte graphite palette, humanist sans tabular numerals,
zero GPU-heavy backdrop blurs, and calm hairline borders.
"""

from __future__ import annotations

import streamlit as st


def apply_dashboard_styles() -> None:
    """Inject Meridian matte graphite theme and component styling."""
    st.markdown("""
    <style>
        /* -------------------------------------------------------------
           MERIDIAN INSTITUTIONAL DESIGN SYSTEM (Human-Crafted Graphite)
           Matte graphite surfaces, hairline borders, humanist sans
           with tabular numerals, and zero GPU-heavy backdrop blurs.
           ------------------------------------------------------------- */
        :root {
            color-scheme: dark;
            --bg-base: #111317;
            --bg-sidebar: #14171C;
            --bg-card: #16191F;
            --bg-elevated: #1B1F26;
            --bg-subtle: #1D2129;
            --border-subtle: #242830;
            --border-strong: #2E3440;
            --text-primary: #EAECEF;
            --text-secondary: #9CA3AF;
            --text-muted: #7E8694;
            --accent-blue: #93C5FD;
            --accent-blue-hover: #60A5FA;
            --accent-blue-subtle: rgba(147, 197, 253, 0.12);
            --status-green: #34D399;
            --status-green-subtle: rgba(52, 211, 153, 0.12);
            --status-red: #F87171;
            --status-red-subtle: rgba(248, 113, 113, 0.12);
            --status-amber: #FBBF24;
            --status-amber-subtle: rgba(251, 191, 36, 0.12);
            --radius-sm: 6px;
            --radius-md: 8px;
            --radius-lg: 10px;
            --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", Roboto, sans-serif;
            --font-mono: "JetBrains Mono", "SF Mono", Menlo, Consolas, monospace;
        }

        /* Global Typography & Canvas */
        html, body, [class*="css"], .stApp {
            font-family: var(--font-sans) !important;
            background-color: var(--bg-base) !important;
            color: var(--text-primary) !important;
            font-variant-numeric: tabular-nums !important;
            -webkit-font-smoothing: antialiased;
        }

        [data-testid="stAppViewContainer"], [data-testid="stMain"] {
            background-color: var(--bg-base) !important;
            color: var(--text-primary) !important;
        }

        [data-testid="stHeader"] {
            background: var(--bg-sidebar) !important;
            border-bottom: 1px solid var(--border-subtle) !important;
        }

        .main .block-container {
            max-width: 100% !important;
            padding: 0.75rem 1.25rem 2rem !important;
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
            color: #FFFFFF !important;
            font-weight: 600 !important;
            letter-spacing: -0.02em !important;
        }

        .header-style {
            font-size: 1.55rem !important;
            font-weight: 600 !important;
            color: #FFFFFF !important;
            letter-spacing: -0.02em !important;
            margin: 0 0 0.25rem 0 !important;
            line-height: 1.25 !important;
        }

        .meridian-intro {
            color: var(--text-secondary) !important;
            font-size: 0.88rem !important;
            line-height: 1.5 !important;
            max-width: 920px !important;
            margin-bottom: 1rem !important;
        }

        /* =========================================================================
           CLEAN HUMAN SIDEBAR NAVIGATION
           ========================================================================= */
        section[data-testid="stSidebar"] {
            background-color: var(--bg-sidebar) !important;
            border-right: 1px solid var(--border-subtle) !important;
        }

        section[data-testid="stSidebar"] > div {
            background-color: var(--bg-sidebar) !important;
            padding: 1rem 0.75rem 1.5rem 0.75rem !important;
        }

        section[data-testid="stSidebar"] [data-testid="stRadio"] > div,
        section[data-testid="stSidebar"] [role="radiogroup"],
        section[data-testid="stSidebar"] .e1dm8mpf0 {
            display: flex !important;
            flex-direction: column !important;
            gap: 2px !important;
        }

        /* Option item / row */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"],
        section[data-testid="stSidebar"] [role="radiogroup"] label {
            display: flex !important;
            align-items: center !important;
            padding: 6px 10px !important;
            border-radius: 6px !important;
            background: transparent !important;
            border: 1px solid transparent !important;
            cursor: pointer !important;
            transition: background-color 0.12s ease, color 0.12s ease !important;
            margin-bottom: 1px !important;
            width: 100% !important;
            box-sizing: border-box !important;
        }

        /* Keep flex layout on Streamlit 1.68 inner row wrapper */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"] > div {
            display: flex !important;
            align-items: center !important;
            gap: 10px !important;
            width: 100% !important;
        }

        /* Unselected Label Text */
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] p,
        section[data-testid="stSidebar"] [data-testid="stRadioOption"] span,
        section[data-testid="stSidebar"] [role="radiogroup"] label div[data-testid="stMarkdownContainer"] p,
        section[data-testid="stSidebar"] [role="radiogroup"] label span {
            color: var(--text-secondary) !important;
            font-size: 0.83rem !important;
            font-weight: 400 !important;
            margin: 0 !important;
            line-height: 1.35 !important;
        }

        /* Hover state for unselected */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:hover,
        section[data-testid="stSidebar"] [role="radiogroup"] label:hover {
            background: var(--bg-elevated) !important;
        }

        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:hover p,
        section[data-testid="stSidebar"] [role="radiogroup"] label:hover div[data-testid="stMarkdownContainer"] p {
            color: #FFFFFF !important;
        }

        /* Single Hollow Circle for Unselected */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"] > div > div:first-child {
            border: 1.5px solid var(--border-strong) !important;
            background-color: transparent !important;
            width: 12px !important;
            height: 12px !important;
            min-width: 12px !important;
            max-width: 12px !important;
            border-radius: 50% !important;
            box-shadow: none !important;
            transition: border-color 0.12s ease, background-color 0.12s ease !important;
            margin: 0 !important;
            padding: 0 !important;
            flex-shrink: 0 !important;
            box-sizing: border-box !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
            position: relative !important;
        }

        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:hover > div > div:first-child {
            border-color: rgba(255, 255, 255, 0.55) !important;
        }

        /* Reset and hide inner dot when unselected */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"] > div > div:first-child > div {
            display: none !important;
            width: 0 !important;
            height: 0 !important;
            border: none !important;
            margin: 0 !important;
            padding: 0 !important;
            background: transparent !important;
            box-shadow: none !important;
        }

        /* ACTIVE / SELECTED ROW */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:has(input:checked),
        section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked),
        section[data-testid="stSidebar"] .meridian-active-nav {
            background: var(--bg-subtle) !important;
            border: 1px solid var(--border-strong) !important;
            border-radius: 6px !important;
        }

        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:has(input:checked) p,
        section[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) div[data-testid="stMarkdownContainer"] p,
        section[data-testid="stSidebar"] .meridian-active-nav p {
            color: #FFFFFF !important;
            font-weight: 600 !important;
        }

        /* ACTIVE Radio Circle */
        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:has(input:checked) > div > div:first-child {
            border-color: var(--status-green) !important;
            background-color: var(--status-green) !important;
        }

        section[data-testid="stSidebar"] label[data-testid="stRadioOption"]:has(input:checked) > div > div:first-child > div {
            display: block !important;
            width: 5px !important;
            height: 5px !important;
            min-width: 5px !important;
            min-height: 5px !important;
            border-radius: 50% !important;
            background: #FFFFFF !important;
        }
        section[data-testid="stSidebar"] hr {
            border-color: var(--border-subtle) !important;
            margin: 0.75rem 0 !important;
        }

        /* Clean Matte Graphite Panels (Zero Backdrop Blur, Zero Fake Dots) */
        .mac-dots {
            display: none !important;
        }

        .mac-window, .meridian-card, .stats-card {
            background: var(--bg-card) !important;
            border: 1px solid var(--border-subtle) !important;
            border-radius: var(--radius-md) !important;
            padding: 1rem 1.15rem !important;
            position: relative !important;
            transition: border-color 0.15s ease !important;
        }

        .mac-window:hover, .meridian-card:hover, .stats-card:hover {
            border-color: var(--border-strong) !important;
        }

        .meridian-card-label {
            color: var(--text-muted);
            font-size: 0.75rem;
            font-weight: 500;
        }

        .meridian-card-value {
            color: #FFFFFF;
            font-size: 1.6rem;
            font-weight: 600;
            letter-spacing: -0.02em;
            margin: 0.25rem 0 0.15rem;
            font-variant-numeric: tabular-nums;
        }

        .meridian-card-note {
            color: var(--text-secondary);
            font-size: 0.78rem;
            line-height: 1.45;
        }

        .header-gradient {
            color: #FFFFFF !important;
        }

        .hero-badge {
            display: inline-flex !important;
            align-items: center !important;
            gap: 6px !important;
            padding: 2px 10px !important;
            border-radius: 6px !important;
            background: var(--bg-elevated) !important;
            border: 1px solid var(--border-subtle) !important;
            color: var(--text-secondary) !important;
            font-size: 0.75rem !important;
            font-weight: 500 !important;
            margin-bottom: 0.65rem !important;
        }

        .hero-badge-dot {
            width: 6px !important;
            height: 6px !important;
            border-radius: 50% !important;
            background: var(--status-green) !important;
        }

        /* Global Metric Styling (Humanist Sans + Tabular Numerals) */
        div[data-testid="stMetric"] {
            background: var(--bg-card) !important;
            padding: 0.7rem 0.9rem !important;
            border-radius: var(--radius-md) !important;
            border: 1px solid var(--border-subtle) !important;
            overflow: visible !important;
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
            color: var(--text-muted) !important;
            margin-bottom: 0.15rem !important;
            white-space: nowrap !important;
        }

        div[data-testid="stMetricValue"] > div {
            font-size: clamp(1rem, 1.4vw, 1.35rem) !important;
            font-weight: 600 !important;
            font-family: var(--font-sans) !important;
            color: #FFFFFF !important;
            font-variant-numeric: tabular-nums !important;
            white-space: nowrap !important;
        }

        div[data-testid="stMetricDelta"] {
            font-size: 0.76rem !important;
            font-weight: 500 !important;
        }

        /* Badge Tags */
        .badge {
            display: inline-block;
            font-size: 0.72rem;
            font-weight: 500;
            padding: 0.2rem 0.55rem;
            border-radius: 6px;
            margin-right: 0.35rem;
        }

        .badge-audited {
            background: var(--status-green-subtle);
            color: var(--status-green);
            border: 1px solid rgba(52, 211, 153, 0.25);
        }

        .badge-assumption {
            background: var(--status-amber-subtle);
            color: var(--status-amber);
            border: 1px solid rgba(251, 191, 36, 0.25);
        }

        .badge-estimated {
            background: var(--accent-blue-subtle);
            color: var(--accent-blue);
            border: 1px solid rgba(147, 197, 253, 0.25);
        }

        /* Streamlit Native Bordered Containers */
        [data-testid="stVerticalBlockBorderWrapper"] > div {
            background: var(--bg-card) !important;
            border: 1px solid var(--border-subtle) !important;
            border-radius: var(--radius-md) !important;
        }

        /* Clean Segmented Tabs */
        .stTabs [data-baseweb="tab-list"] {
            background: var(--bg-sidebar) !important;
            border-radius: 8px !important;
            padding: 3px !important;
            border: 1px solid var(--border-subtle) !important;
            gap: 4px !important;
            margin-bottom: 1rem !important;
        }

        .stTabs [data-baseweb="tab"] {
            height: 32px !important;
            background: transparent !important;
            border-radius: 6px !important;
            color: var(--text-secondary) !important;
            font-weight: 500 !important;
            font-size: 0.82rem !important;
            padding: 0 14px !important;
            border-bottom: none !important;
        }

        .stTabs [data-baseweb="tab"]:hover {
            color: #FFFFFF !important;
        }

        .stTabs [aria-selected="true"] {
            background: var(--bg-subtle) !important;
            color: #FFFFFF !important;
            border: 1px solid var(--border-strong) !important;
            font-weight: 600 !important;
        }

        /* Form Inputs */
        [data-testid="stTextInput"] input,
        [data-testid="stNumberInput"] input,
        [data-testid="stTextArea"] textarea,
        [data-baseweb="select"] > div {
            background-color: var(--bg-base) !important;
            border: 1px solid var(--border-subtle) !important;
            color: var(--text-primary) !important;
            border-radius: var(--radius-sm) !important;
            font-size: 0.85rem !important;
        }

        [data-testid="stTextInput"] input:focus,
        [data-testid="stNumberInput"] input:focus,
        [data-testid="stTextArea"] textarea:focus,
        [data-baseweb="select"] > div:focus-within {
            border-color: var(--accent-blue-hover) !important;
            box-shadow: 0 0 0 1px var(--accent-blue-hover) !important;
        }

        /* Buttons */
        div.stButton > button, [data-testid="stDownloadButton"] button {
            min-height: 2.2rem !important;
            border-radius: var(--radius-sm) !important;
            font-weight: 500 !important;
            font-size: 0.82rem !important;
            background: var(--bg-elevated) !important;
            border: 1px solid var(--border-strong) !important;
            color: var(--text-primary) !important;
            transition: background-color 0.12s ease, border-color 0.12s ease !important;
        }

        div.stButton > button:hover, [data-testid="stDownloadButton"] button:hover {
            background: #232832 !important;
            border-color: #3E4656 !important;
            color: #FFFFFF !important;
        }

        div.stButton > button[kind="primary"], [data-testid="stFormSubmitButton"] > button {
            background: #EAECEF !important;
            border: 1px solid #EAECEF !important;
            color: #111317 !important;
            font-weight: 600 !important;
        }

        div.stButton > button[kind="primary"]:hover, [data-testid="stFormSubmitButton"] > button:hover {
            background: #FFFFFF !important;
            border-color: #FFFFFF !important;
            color: #111317 !important;
        }

        /* Popover */
        [data-testid="stPopoverBody"] {
            background-color: var(--bg-card) !important;
            border: 1px solid var(--border-strong) !important;
            color: var(--text-primary) !important;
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
            font-size: 0.95rem;
            font-weight: 600;
            color: var(--accent-blue);
            margin-bottom: 0.35rem;
        }

        /* Quiet Top Command Strip & Citation Chips */
        .meridian-cmd-strip {
            background: var(--bg-sidebar);
            border: 1px solid var(--border-subtle);
            border-radius: var(--radius-md);
            padding: 8px 14px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 10px;
            font-size: 0.82rem;
            font-variant-numeric: tabular-nums;
        }

        .meridian-cite-chip {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 6px;
            background: var(--bg-elevated);
            border: 1px solid var(--border-strong);
            color: var(--accent-blue);
            font-size: 0.76rem;
            font-weight: 500;
            margin-right: 4px;
        }

        /* Standalone Floating Right-Side Voice Mic Icon Button */
        .st-key-floating_voice_dock {
            position: fixed !important;
            right: 22px !important;
            bottom: 22px !important;
            width: 54px !important;
            height: 54px !important;
            z-index: 99990 !important;
            background: #14171C !important;
            border: 1.5px solid #3B4454 !important;
            border-radius: 999px !important;
            padding: 0 !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
            overflow: hidden !important;
            box-shadow: 0 10px 26px rgba(0, 0, 0, 0.62) !important;
            transition: border-color 0.15s ease, box-shadow 0.15s ease !important;
        }
        .st-key-floating_voice_dock:hover {
            border-color: #60A5FA !important;
            box-shadow: 0 10px 28px rgba(59, 130, 246, 0.28) !important;
        }
        .st-key-floating_voice_dock.meridian-listening {
            border-color: #F59E0B !important;
            box-shadow: 0 0 0 4px rgba(245, 158, 11, 0.28) !important;
        }
        .st-key-floating_voice_dock [data-testid="stVerticalBlock"],
        .st-key-floating_voice_dock [data-testid="stElementContainer"],
        .st-key-floating_voice_dock [data-testid="stAudioInput"],
        .st-key-floating_voice_dock [data-testid="stAudioInput"] > div {
            position: static !important;
            width: 100% !important;
            min-width: 0 !important;
            height: 100% !important;
            min-height: 0 !important;
            gap: 0 !important;
            margin: 0 !important;
            padding: 0 !important;
            background: transparent !important;
            border: none !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
        }
        .st-key-floating_voice_dock [data-testid="stAudioInput"] label,
        .st-key-floating_voice_dock [data-testid="stAudioInputWaveForm"],
        .st-key-floating_voice_dock [data-testid="stAudioInputWaveformTimeCode"],
        .st-key-floating_voice_dock [data-testid="stAudioInput"] time,
        .st-key-floating_voice_dock [data-testid="stAudioInput"] canvas,
        .st-key-floating_voice_dock [data-testid="stAudioInput"] [data-testid="stElementToolbar"],
        .st-key-floating_voice_dock [data-testid="stAudioInput"] > div > div:has(canvas),
        .st-key-floating_voice_dock [data-testid="stAudioInput"] > div > div:has(time) {
            display: none !important;
        }
        .st-key-floating_voice_dock [data-testid="stAudioInputActionButton"] {
            position: absolute !important;
            top: 50% !important;
            left: 50% !important;
            transform: translate(-50%, -50%) !important;
            width: 44px !important;
            height: 44px !important;
            min-width: 44px !important;
            min-height: 44px !important;
            border-radius: 999px !important;
            margin: 0 !important;
            padding: 0 !important;
            background: #1D222B !important;
            color: #F3F4F6 !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
        }
        .st-key-floating_voice_dock [data-testid="stAudioInputActionButton"] svg {
            width: 20px !important;
            height: 20px !important;
            margin: 0 !important;
            fill: currentColor !important;
            color: #F3F4F6 !important;
            display: block !important;
            opacity: 1 !important;
            visibility: visible !important;
        }
        .meridian-voice-target-flash {
            outline: 2px solid #60A5FA !important;
            outline-offset: 2px !important;
            transition: outline-color 0.22s ease !important;
        }
        @media (max-width: 720px) {
            .st-key-floating_voice_dock {
                right: 14px !important;
                bottom: 14px !important;
            }
        }
    </style>
    """, unsafe_allow_html=True)
