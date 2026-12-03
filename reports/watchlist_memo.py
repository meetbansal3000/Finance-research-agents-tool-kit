"""
reports/watchlist_memo.py - Batch Watchlist CSV & fpdf2 Executive Comparison PDF Exporter
Generates pure-Python institutional comparison reports (zero GTK/Cairo binaries required)
reusing Latin-1 safe sanitization from `reports.memo_builder`.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import List, Optional

from fpdf import FPDF

from agents.conviction_pipeline import ConvictionReport
from agents.watchlist_screener import WatchlistBatchResult, WatchlistRow
from reports.memo_builder import _fmt_num, _pdf_safe


def build_watchlist_csv(result: WatchlistBatchResult) -> str:
    """Serialize all WatchlistRow sentiment, divergence, and fundamental columns to CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Rank",
            "Ticker",
            "Company",
            "Stance",
            "Conviction Score",
            "Alpha Rank Score",
            "Specialist Sentiment",
            "Retail Sentiment",
            "Divergence (Spec - Ret)",
            "7d Velocity",
            "Divergence Regime",
            "Price",
            "Forward P/E",
            "1M Return %",
            "Post Volume",
            "Cache Hit",
            "Status",
            "Error",
        ]
    )
    for idx, r in enumerate(result.rows, start=1):
        writer.writerow(
            [
                idx,
                r.ticker,
                r.company_name,
                r.stance,
                r.conviction_score,
                r.alpha_rank_score,
                r.specialist_sentiment,
                r.retail_sentiment,
                r.divergence_spread,
                r.sentiment_velocity_7d,
                r.divergence_regime,
                r.current_price if r.current_price is not None else "",
                r.forward_pe if r.forward_pe is not None else "",
                r.return_1m_pct if r.return_1m_pct is not None else "",
                r.post_volume,
                r.cache_hit,
                r.status,
                r.error_message or "",
            ]
        )
    return buf.getvalue()


class _WatchlistComparisonPDF(FPDF):
    def __init__(self, preset_name: str):
        super().__init__(orientation="L", unit="mm", format="A4")
        self.preset_name = preset_name
        self.alias_nb_pages()
        self.set_auto_page_break(auto=True, margin=14)

    def footer(self):
        self.set_y(-11)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(100, 116, 139)
        self.cell(
            0,
            6,
            _pdf_safe(
                f"Watchlist Screener & Divergence Ranker ({self.preset_name}) | Educational & Research Support Only | Page {self.page_no()}/{{nb}}"
            ),
            align="C",
        )


def build_watchlist_pdf(
    result: WatchlistBatchResult,
    output_path: Optional[str | Path] = None,
) -> bytes:
    """
    Build a 1-2 page landscape executive Watchlist Comparison PDF (`fpdf2`) with:
      1. Header Banner & Batch Telemetry
      2. Ranked Summary Table (Conviction, Specialist, Retail, Divergence, Regime, Fwd P/E, 1M Return)
      3. Top 3 Highest-Conviction Picks with concise 2-line theses
      4. Flagged Crowded Retail Euphoria Risk Warnings.
    """
    pdf = _WatchlistComparisonPDF(result.preset_name)
    pdf.add_page()

    # 1. Header Banner (277mm printable width on A4 Landscape)
    pdf.set_fill_color(15, 23, 42)
    pdf.rect(10, 10, 277, 22, style="F")
    pdf.set_xy(14, 13)
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(248, 250, 252)
    pdf.cell(200, 7, _pdf_safe(f"Watchlist Screener & Divergence Comparison ({result.preset_name})"))
    pdf.set_xy(14, 21)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(203, 213, 225)
    ok_cnt = sum(1 for r in result.rows if r.status == "OK")
    pdf.cell(
        265,
        6,
        _pdf_safe(
            f"Date: {result.generated_at[:10]} | Tickers Evaluated: {ok_cnt}/{len(result.tickers_requested)} | Runtime: {result.elapsed_seconds:.1f}s | Sorted by Composite Alpha Rank"
        ),
    )

    pdf.set_y(36)

    # 2. Ranked Summary Table
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6.5, "1. Ranked Sentiment & Divergence Leaderboard", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)

    headers = [
        ("Rank", 11),
        ("Ticker", 18),
        ("Stance", 42),
        ("Conv.", 14),
        ("Spec.", 16),
        ("Retail", 16),
        ("Div.", 16),
        ("7d Vel.", 16),
        ("Divergence Regime", 54),
        ("Fwd P/E", 20),
        ("1M Ret%", 20),
        ("Alpha", 18),
        ("Status", 16),
    ]
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(226, 232, 240)
    for title, width in headers:
        pdf.cell(width, 6.5, title, border=1, fill=True, align="C")
    pdf.ln()

    pdf.set_font("Helvetica", "", 8)
    for idx, r in enumerate(result.rows, start=1):
        vals = [
            str(idx),
            r.ticker,
            r.stance[:22],
            f"{r.conviction_score}",
            f"{r.specialist_sentiment:+.0f}",
            f"{r.retail_sentiment:+.0f}",
            f"{r.divergence_spread:+.0f}",
            f"{r.sentiment_velocity_7d:+.0f}",
            r.divergence_regime,
            _fmt_num(r.forward_pe, "x", digits=1),
            _fmt_num(r.return_1m_pct, "%", digits=1),
            f"{r.alpha_rank_score:.1f}",
            r.status,
        ]
        # Subtle tint for Smart-Money or Crowded Risk rows
        if r.divergence_regime == "Smart-Money Accumulation":
            pdf.set_fill_color(236, 253, 245)
            fill_row = True
        elif r.divergence_regime == "Crowded Retail Euphoria":
            pdf.set_fill_color(254, 242, 242)
            fill_row = True
        else:
            fill_row = False

        for (_, width), val in zip(headers, vals):
            pdf.cell(width, 5.8, _pdf_safe(val), border=1, fill=fill_row, align="C" if width <= 22 else "L")
        pdf.ln()

    # 3. Top 3 Highest-Conviction Picks with 2-Line Theses
    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6.5, "2. Top 3 Highest-Conviction Picks", new_x="LMARGIN", new_y="NEXT")

    healthy_sorted = sorted(
        [r for r in result.rows if r.status == "OK"],
        key=lambda x: (x.conviction_score, x.alpha_rank_score),
        reverse=True,
    )[:3]

    if not healthy_sorted:
        pdf.set_font("Helvetica", "I", 9)
        pdf.cell(0, 6, "No successful ticker runs available in this batch.", new_x="LMARGIN", new_y="NEXT")
    else:
        for r in healthy_sorted:
            thesis_lines: List[str] = []
            if r.report_json:
                try:
                    rep = ConvictionReport.model_validate_json(r.report_json)
                    thesis_lines = rep.verdict.executive_thesis[:2]
                except Exception:
                    thesis_lines = []
            if not thesis_lines:
                thesis_lines = [
                    f"{r.ticker} ranks at Conviction {r.conviction_score}/100 ({r.stance}) with {r.divergence_regime} signal (Spread {r.divergence_spread:+.1f})."
                ]

            pdf.set_font("Helvetica", "B", 9.5)
            pdf.set_text_color(16, 125, 85)
            pdf.cell(
                0,
                5.5,
                _pdf_safe(
                    f"{r.ticker} ({r.company_name}) -- Conviction {r.conviction_score}/100 | {r.stance} | Spread {r.divergence_spread:+.1f} ({r.divergence_regime})"
                ),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.set_font("Helvetica", "", 8.5)
            pdf.set_text_color(30, 41, 59)
            for tl in thesis_lines[:2]:
                pdf.set_x(14)
                pdf.multi_cell(270, 4.5, _pdf_safe(f"* {tl}"))
            pdf.ln(1)

    # 4. Crowded Retail Euphoria Warnings
    euphoria_rows = [r for r in result.rows if r.divergence_regime == "Crowded Retail Euphoria" and r.status == "OK"]
    if euphoria_rows:
        pdf.ln(2)
        pdf.set_font("Helvetica", "B", 10.5)
        pdf.set_text_color(185, 28, 28)
        pdf.cell(0, 6.5, "3. Flagged Crowded Retail Euphoria Risk Warnings", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 8.5)
        pdf.set_text_color(30, 41, 59)
        for er in euphoria_rows:
            pdf.set_x(14)
            pdf.multi_cell(
                270,
                4.8,
                _pdf_safe(
                    f"! {er.ticker}: Retail sentiment ({er.retail_sentiment:+.1f}) exceeds Specialist FinTwit/Wire ({er.specialist_sentiment:+.1f}) with spread {er.divergence_spread:+.1f}. Elevated reversal/crowding risk if fundamental execution stalls (Fwd P/E {_fmt_num(er.forward_pe, 'x', digits=1)})."
                ),
            )

    pdf_bytes = bytes(pdf.output())
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(pdf_bytes)
    return pdf_bytes
