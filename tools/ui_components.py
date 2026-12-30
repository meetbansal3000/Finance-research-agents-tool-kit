"""
Institutional UI Components for Meridian Terminal
=================================================
Provides sanitized, human-crafted matte graphite component renderers
with tabular sans-serif numerals and zero decorative chrome clutter.
"""

import html


def render_stat_card(
    title: str,
    value: str,
    change: str,
    icon: str = "",
    is_positive: bool = True,
    gradient: str = "",
    note: str = "",
) -> str:
    """
    Render a clean matte-graphite metric card with humanist tabular numerals.
    All user-supplied text is sanitized via html.escape.
    """
    safe_title = html.escape(str(title))
    safe_value = html.escape(str(value))
    safe_change = html.escape(str(change))
    safe_note = html.escape(str(note)) if note else ""

    change_color = "#34D399" if is_positive else "#F87171"
    arrow = "+" if is_positive else ""
    note_html = (
        f'\n<span style="font-size:0.75rem; color:#7E8694;">{safe_note}</span>'
        if safe_note
        else ""
    )

    return (
        '<div class="stats-card">\n'
        f'<div style="font-size:0.78rem; font-weight:500; color:#8C94A4;">{safe_title}</div>\n'
        '<div style="font-size:1.55rem; font-weight:600; color:#FFFFFF; font-family:var(--font-sans); font-variant-numeric:tabular-nums; letter-spacing:-0.02em; margin:4px 0;">'
        f'{safe_value}</div>\n'
        '<div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-top:4px;">\n'
        f'<span style="font-size:0.78rem; font-weight:500; color:{change_color};">{arrow}{safe_change}</span>'
        f'{note_html}\n'
        '</div>\n'
        '</div>'
    )


def render_mac_window_header(title: str, tag: str = "panel") -> str:
    """
    Render a clean matte-graphite panel header (kept under the legacy symbol name
    for backwards compatibility across callers).
    """
    safe_title = html.escape(str(title))
    safe_tag = html.escape(str(tag))

    return f"""
    <div style="background:#16191F; border:1px solid #242830; padding:0.55rem 0.9rem; display:flex; align-items:center; justify-content:space-between; border-radius:8px 8px 0 0; margin-bottom:0.65rem;">
        <span style="font-size:0.84rem; font-weight:600; color:#EAECEF;">{safe_title}</span>
        <span style="background:#1B1F26; border:1px solid #2E3440; color:#8C94A4; font-size:0.70rem; padding:2px 7px; border-radius:5px;">
            {safe_tag}
        </span>
    </div>
    """
