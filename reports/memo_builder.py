"""
reports/memo_builder.py - Pure-Python Institutional Markdown & PDF Investment Memo Generator
Uses `fpdf2` (zero GTK/Cairo binaries required) so exports work identically on Windows 11
and Streamlit Community Cloud.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Optional

from fpdf import FPDF

from agents.conviction_pipeline import ConvictionReport


_UNICODE_REPLACEMENTS = {
    "\u2014": "--",   # em dash
    "\u2013": "-",    # en dash
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2022": "*",    # bullet
    "\u2026": "...",  # ellipsis
    "\u2192": "->",
    "\u2190": "<-",
    "\u2265": ">=",
    "\u2264": "<=",
    "\u00b7": "|",
    "\u20b9": "INR ",
    "\u20ac": "EUR ",
    "\u00a3": "GBP ",
}


def _pdf_safe(text: object) -> str:
    """Sanitize arbitrary social/Unicode strings to clean Latin-1 text for fpdf2 standard fonts."""
    s = str(text or "")
    for src, dst in _UNICODE_REPLACEMENTS.items():
        s = s.replace(src, dst)
    # Strip characters outside latin-1 (e.g., emojis in social posts) safely
    return s.encode("latin-1", errors="ignore").decode("latin-1").strip()


def _fmt_num(val: Optional[float], suffix: str = "", prefix: str = "", digits: int = 2) -> str:
    if val is None:
        return "N/A"
    return f"{prefix}{val:,.{digits}f}{suffix}"


def build_markdown_memo(report: ConvictionReport) -> str:
    """Build a structured institutional Markdown equity research memo."""
    f = report.fundamentals
    s = report.sentiment
    v = report.verdict
    d = report.debate
    date_disp = report.generated_at[:10]

    lines = [
        f"# Institutional Equity Conviction Memo: {report.company_name} ({report.ticker})",
        f"**Date:** {date_disp} | **Stance:** {v.stance} | **Conviction Score:** {v.conviction_score}/100 | **Model:** {report.llm_model_used}",
        "",
        "---",
        "## 1. Executive Thesis & Sentiment Telemetry",
        "",
        "### Executive Thesis",
    ]
    for bullet in v.executive_thesis:
        lines.append(f"- {bullet}")

    lines.extend(
        [
            "",
            "### Dual-Lens Sentiment Telemetry",
            "| Metric | Value | Interpretation |",
            "| :--- | :--- | :--- |",
            f"| **Retail Sentiment** | {s.retail_sentiment:+.1f} / 100 | {s.retail_count} retail social signals |",
            f"| **Specialist FinTwit & Wire Sentiment** | {s.specialist_sentiment:+.1f} / 100 | {s.specialist_count} curated analyst/news signals |",
            f"| **7-Day Sentiment Velocity** | {s.sentiment_velocity_7d:+.1f} pts | Composite delta vs. prior baseline |",
            f"| **Divergence Signal** | **{s.divergence_flag}** | Retail vs. Specialist alignment |",
            f"| **Total Signals Ingested** | {s.post_volume} | {'6h Cache Hit' if report.cache_hit else 'Live Parallel Fetch'} |",
            "",
            "---",
            "## 2. Deterministic Fundamental Reality Check (`quant_compute.py`)",
            "| Fundamental Metric | Observed Value | Momentum & Valuation Metric | Observed Value |",
            "| :--- | :--- | :--- | :--- |",
            f"| **Current Price ({f.currency})** | {_fmt_num(f.current_price, prefix='$')} | **Market Cap** | {f.market_cap_fmt or 'N/A'} |",
            f"| **1M / 3M Return** | {_fmt_num(f.return_1m_pct, '%')} / {_fmt_num(f.return_3m_pct, '%')} | **Forward P/E** | {_fmt_num(f.forward_pe, 'x')} |",
            f"| **1Y Return** | {_fmt_num(f.return_1y_pct, '%')} | **Trailing P/E** | {_fmt_num(f.trailing_pe, 'x')} |",
            f"| **52W Range (Low - High)** | {_fmt_num(f.low_52w, prefix='$')} - {_fmt_num(f.high_52w, prefix='$')} | **EV / EBITDA** | {_fmt_num(f.ev_to_ebitda, 'x')} |",
            f"| **YoY Revenue Growth** | {_fmt_num(f.yoy_revenue_growth_pct, '%')} | **Price / Sales** | {_fmt_num(f.price_to_sales, 'x')} |",
            f"| **Operating Margin** | {_fmt_num(f.operating_margin_pct, '%')} | **Debt / Equity** | {_fmt_num(f.debt_to_equity, 'x')} |",
            f"| **Free Cash Flow Margin** | {_fmt_num(f.fcf_margin_pct, '%')} | **Return on Equity (ROE)** | {_fmt_num(f.roe_pct, '%')} |",
            "",
            "---",
            "## 3. Key Narrative Catalysts & Citations",
            f"*Dominant Narrative:* {report.catalysts.dominant_narrative}",
            "",
        ]
    )

    for cat in report.catalysts.catalysts:
        lines.append(f"- **[{cat.category} | {cat.sentiment_impact}] {cat.headline}** — {cat.summary} *(Source: {cat.citation})*")

    lines.extend(
        [
            "",
            "---",
            "## 4. Probability-Weighted Bull vs. Bear Red-Team Debate",
            f"*Narrative vs. Fundamentals Reality Check:* {d.narrative_vs_fundamentals_gap}",
            "",
            f"### Bull Case (Probability: {v.bull_case.probability_pct}%)",
        ]
    )
    for arg in v.bull_case.arguments:
        lines.append(f"- {arg}")

    lines.extend(
        [
            "",
            f"### Bear Case (Probability: {v.bear_case.probability_pct}%)",
        ]
    )
    for arg in v.bear_case.arguments:
        lines.append(f"- {arg}")

    if d.valuation_reality_checks:
        lines.extend(["", "### Valuation Cross-Checks"])
        for chk in d.valuation_reality_checks:
            lines.append(f"- {chk}")

    lines.extend(
        [
            "",
            "---",
            "## 5. Concrete Invalidation Triggers & Source Citations",
            "### Thesis Invalidation Thresholds",
        ]
    )
    for trig in v.invalidation_triggers:
        lines.append(f"- {trig}")

    lines.extend(["", "### Referenced Citations"])
    for cit in v.citations:
        lines.append(f"- {cit}")

    lines.extend(
        [
            "",
            "---",
            "*Institutional Research Disclaimer: Generated for educational and quantitative decision-support purposes only. All fundamental ratios are computed deterministically from public market data; nothing herein constitutes personalized financial advice.*",
        ]
    )
    return "\n".join(lines)


class _ConvictionPDF(FPDF):
    """Custom FPDF layout with subtle institutional footer & page numbering."""

    def __init__(self, ticker: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.ticker = ticker
        self.alias_nb_pages()
        self.set_auto_page_break(auto=True, margin=16)

    def footer(self):
        self.set_y(-12)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(100, 116, 139)
        self.cell(
            0,
            6,
            f"Public Sentiment & Investment Conviction Agent | {self.ticker} | Educational & Research Use Only | Page {self.page_no()}/{{nb}}",
            align="C",
        )


def _section_heading(pdf: _ConvictionPDF, title: str) -> None:
    pdf.ln(3)
    pdf.set_fill_color(241, 245, 249)
    pdf.set_text_color(15, 23, 42)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 7.5, f"  {_pdf_safe(title)}", fill=True, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)


def build_pdf_memo(
    report: ConvictionReport,
    output_path: Optional[str | Path] = None,
) -> bytes:
    """
    Generate an institutional-style PDF Investment Memo cleanly via pure-Python fpdf2.
    Optionally writes to `output_path` and returns raw PDF bytes for download buttons.
    """
    f = report.fundamentals
    s = report.sentiment
    v = report.verdict
    d = report.debate
    date_disp = report.generated_at[:10]

    pdf = _ConvictionPDF(report.ticker)
    pdf.add_page()

    # 1. Header Banner
    pdf.set_fill_color(15, 23, 42)  # Slate 900
    pdf.rect(10, 10, 190, 26, style="F")
    pdf.set_xy(14, 13)
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(248, 250, 252)
    pdf.cell(125, 7, _pdf_safe(f"{report.company_name} ({report.ticker})"))

    # Stance color badge
    if "Buy" in v.stance or "Accumulate" in v.stance:
        pdf.set_fill_color(16, 185, 129)
    elif "Avoid" in v.stance:
        pdf.set_fill_color(239, 68, 68)
    else:
        pdf.set_fill_color(245, 158, 11)
    pdf.set_xy(142, 13)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(54, 7, _pdf_safe(f"{v.stance} ({v.conviction_score}/100)"), fill=True, align="C")

    pdf.set_xy(14, 22)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(203, 213, 225)
    pdf.cell(
        180,
        6,
        _pdf_safe(
            f"Equity Research & Conviction Memo | Date: {date_disp} | Price: {_fmt_num(f.current_price, prefix='$')} | Model: {report.llm_model_used}"
        ),
    )

    pdf.set_y(40)

    # 2. Sentiment Telemetry Strip
    _section_heading(pdf, "1. Executive Thesis & Dual-Lens Sentiment Telemetry")
    kpis = [
        ("Retail Sentiment", f"{s.retail_sentiment:+.1f} ({s.retail_count} posts)"),
        ("Specialist Sentiment", f"{s.specialist_sentiment:+.1f} ({s.specialist_count} signals)"),
        ("7-Day Velocity", f"{s.sentiment_velocity_7d:+.1f} pts"),
        ("Divergence Signal", _pdf_safe(s.divergence_flag)),
    ]
    start_x = 10.0
    box_w = 46.0
    y_box = pdf.get_y()
    for idx, (label, val) in enumerate(kpis):
        x = start_x + idx * (box_w + 2.0)
        pdf.set_fill_color(248, 250, 252)
        pdf.set_draw_color(203, 213, 225)
        pdf.rect(x, y_box, box_w, 13, style="DF")
        pdf.set_xy(x + 2, y_box + 1.5)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(box_w - 4, 4, label)
        pdf.set_xy(x + 2, y_box + 6)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(box_w - 4, 5, _pdf_safe(val))
    pdf.set_y(y_box + 16)

    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(30, 41, 59)
    for bullet in v.executive_thesis:
        pdf.set_x(12)
        pdf.multi_cell(186, 5, _pdf_safe(f"* {bullet}"))
        pdf.ln(0.8)

    # 3. Fundamental Reality Check Table
    _section_heading(pdf, "2. Deterministic Fundamental Reality Check")
    rows = [
        ("Current Price", _fmt_num(f.current_price, prefix="$"), "Market Cap", f.market_cap_fmt or "N/A"),
        ("1M / 3M Return", f"{_fmt_num(f.return_1m_pct, '%')} / {_fmt_num(f.return_3m_pct, '%')}", "Forward P/E", _fmt_num(f.forward_pe, "x")),
        ("1Y Return", _fmt_num(f.return_1y_pct, "%"), "Trailing P/E", _fmt_num(f.trailing_pe, "x")),
        ("52W Range", f"{_fmt_num(f.low_52w, prefix='$')} - {_fmt_num(f.high_52w, prefix='$')}", "EV / EBITDA", _fmt_num(f.ev_to_ebitda, "x")),
        ("YoY Rev Growth", _fmt_num(f.yoy_revenue_growth_pct, "%"), "Price / Sales", _fmt_num(f.price_to_sales, "x")),
        ("Operating Margin", _fmt_num(f.operating_margin_pct, "%"), "Debt / Equity", _fmt_num(f.debt_to_equity, "x")),
        ("FCF Margin", _fmt_num(f.fcf_margin_pct, "%"), "ROE", _fmt_num(f.roe_pct, "%")),
    ]
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_fill_color(226, 232, 240)
    pdf.cell(45, 6, "Metric", border=1, fill=True)
    pdf.cell(50, 6, "Value", border=1, fill=True)
    pdf.cell(45, 6, "Valuation / Ratio", border=1, fill=True)
    pdf.cell(50, 6, "Value", border=1, fill=True, new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "", 8.5)
    for k1, v1, k2, v2 in rows:
        pdf.cell(45, 5.8, _pdf_safe(k1), border=1)
        pdf.cell(50, 5.8, _pdf_safe(v1), border=1)
        pdf.cell(45, 5.8, _pdf_safe(k2), border=1)
        pdf.cell(50, 5.8, _pdf_safe(v2), border=1, new_x="LMARGIN", new_y="NEXT")

    # 4. Key Narrative Catalysts
    _section_heading(pdf, "3. Key Narrative Catalysts & Source Citations")
    pdf.set_font("Helvetica", "I", 9)
    pdf.set_text_color(71, 85, 105)
    pdf.multi_cell(190, 4.8, _pdf_safe(f"Dominant Narrative: {report.catalysts.dominant_narrative}"))
    pdf.ln(1)

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(30, 41, 59)
    for cat in report.catalysts.catalysts:
        pdf.set_font("Helvetica", "B", 9)
        pdf.multi_cell(190, 4.8, _pdf_safe(f"[{cat.category} | {cat.sentiment_impact}] {cat.headline}"))
        pdf.set_font("Helvetica", "", 8.5)
        pdf.multi_cell(190, 4.5, _pdf_safe(f"{cat.summary} (Source: {cat.citation})"))
        pdf.ln(1.2)

    # 5. Bull vs Bear Debate
    _section_heading(pdf, "4. Probability-Weighted Bull vs. Bear Debate")
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(16, 125, 85)
    pdf.cell(0, 5.5, _pdf_safe(f"Bull Case (Probability: {v.bull_case.probability_pct}%)"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(30, 41, 59)
    for arg in v.bull_case.arguments:
        pdf.set_x(12)
        pdf.multi_cell(186, 4.8, _pdf_safe(f"+ {arg}"))

    pdf.ln(1.5)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(185, 28, 28)
    pdf.cell(0, 5.5, _pdf_safe(f"Bear Case (Probability: {v.bear_case.probability_pct}%)"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(30, 41, 59)
    for arg in v.bear_case.arguments:
        pdf.set_x(12)
        pdf.multi_cell(186, 4.8, _pdf_safe(f"- {arg}"))

    # 6. Invalidation Triggers & Citations
    _section_heading(pdf, "5. Invalidation Triggers & Research Disclaimer")
    pdf.set_font("Helvetica", "", 9)
    for trig in v.invalidation_triggers:
        pdf.set_x(12)
        pdf.multi_cell(186, 4.8, _pdf_safe(f"* {trig}"))
    pdf.ln(1.5)

    if v.citations:
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.cell(0, 5, "Referenced Citations:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(71, 85, 105)
        pdf.multi_cell(190, 4.4, _pdf_safe(" | ".join(v.citations)))

    pdf_bytes = bytes(pdf.output())
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(pdf_bytes)
    return pdf_bytes
