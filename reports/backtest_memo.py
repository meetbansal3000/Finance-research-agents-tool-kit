"""
reports/backtest_memo.py - Signal Backtesting CSV & fpdf2 Attribution Summary PDF Exporter
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Optional

from fpdf import FPDF

from analytics.backtest_engine import BacktestSummary
from reports.memo_builder import _fmt_num, _pdf_safe


def build_backtest_csv(summary: BacktestSummary) -> str:
    """Serialize all SignalOutcome audit records into CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Signal Date",
            "Ticker",
            "Demo",
            "Aligned Entry Date",
            "Entry Price",
            "Conviction Score",
            "Stance",
            "Specialist Sentiment",
            "Retail Sentiment",
            "Divergence Spread",
            "Divergence Regime",
            "7d Velocity",
            "7d Return %",
            "7d Bench %",
            "7d Alpha %",
            "7d Status",
            "30d Return %",
            "30d Bench %",
            "30d Alpha %",
            "30d Max Drawdown %",
            "30d Status",
        ]
    )
    for o in summary.outcomes:
        writer.writerow(
            [
                o.signal_date,
                o.ticker,
                o.is_demo,
                o.entry_date_aligned or "",
                o.entry_price if o.entry_price is not None else "",
                o.conviction_score,
                o.stance,
                o.specialist_sentiment,
                o.retail_sentiment,
                o.divergence_spread,
                o.divergence_regime,
                o.sentiment_velocity_7d,
                o.return_7d_pct if o.return_7d_pct is not None else "",
                o.benchmark_7d_pct if o.benchmark_7d_pct is not None else "",
                o.alpha_7d_pct if o.alpha_7d_pct is not None else "",
                o.status_7d,
                o.return_30d_pct if o.return_30d_pct is not None else "",
                o.benchmark_30d_pct if o.benchmark_30d_pct is not None else "",
                o.alpha_30d_pct if o.alpha_30d_pct is not None else "",
                o.max_drawdown_30d_pct if o.max_drawdown_30d_pct is not None else "",
                o.status_30d,
            ]
        )
    return buf.getvalue()


class _BacktestPDF(FPDF):
    def __init__(self, bench: str, horizon_label: str):
        super().__init__(orientation="L", unit="mm", format="A4")
        self.bench = bench
        self.horizon_label = horizon_label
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
                f"Signal Backtesting & Alpha Attribution | Benchmark: {self.bench} | Horizon: {self.horizon_label} | Page {self.page_no()}/{{nb}}"
            ),
            align="C",
        )


def build_backtest_pdf(
    summary: BacktestSummary,
    output_path: Optional[str | Path] = None,
) -> bytes:
    """Build a landscape fpdf2 executive backtesting & attribution PDF report."""
    pdf = _BacktestPDF(summary.benchmark_ticker, summary.horizon_label)
    pdf.add_page()

    # Header Banner
    pdf.set_fill_color(15, 23, 42)
    pdf.rect(10, 10, 277, 22, style="F")
    pdf.set_xy(14, 13)
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(248, 250, 252)
    pdf.cell(200, 7, _pdf_safe(f"Signal Backtesting & Alpha Attribution Report ({summary.horizon_label})"))
    pdf.set_xy(14, 21)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(203, 213, 225)
    pdf.cell(
        265,
        6,
        _pdf_safe(
            f"Generated: {summary.generated_at[:10]} | Benchmark: {summary.benchmark_ticker} | Matured: {summary.matured_count} / {summary.total_signals} | Pending: {summary.pending_count} | Demo Signals: {summary.demo_signals_count}"
        ),
    )

    pdf.set_y(36)

    # KPI Summary Strip
    ic_active = summary.ic_conviction_30d if summary.horizon_days >= 21 else summary.ic_conviction_7d
    kpis = [
        ("Matured / Total", f"{summary.matured_count} / {summary.total_signals}"),
        ("Smart-Money Avg Alpha", _fmt_num(summary.smart_money_avg_alpha_pct, "%")),
        ("High-Conv Beat Bench%", _fmt_num(summary.high_conviction_beat_rate_pct, "%", digits=1)),
        ("Conviction Spearman IC", f"{ic_active:+.3f}" if ic_active is not None else "N/A (<5 matured)"),
    ]
    y0 = pdf.get_y()
    for idx, (lbl, val) in enumerate(kpis):
        x = 10.0 + idx * 69.5
        pdf.set_fill_color(248, 250, 252)
        pdf.set_draw_color(203, 213, 225)
        pdf.rect(x, y0, 67.5, 13, style="DF")
        pdf.set_xy(x + 2, y0 + 1.5)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(63, 4, lbl)
        pdf.set_xy(x + 2, y0 + 6.5)
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(63, 5, _pdf_safe(val))
    pdf.set_y(y0 + 17)

    def _draw_stats_table(title: str, stats_list) -> None:
        pdf.set_font("Helvetica", "B", 10.5)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 6.5, _pdf_safe(title), new_x="LMARGIN", new_y="NEXT")
        cols = [
            ("Bucket / Regime", 70),
            ("Signals", 22),
            ("Matured", 22),
            ("Mean Return %", 34),
            ("Mean Alpha %", 34),
            ("Win Rate %", 30),
            ("Beat Bench %", 32),
            ("Avg MaxDD 30d%", 33),
        ]
        pdf.set_font("Helvetica", "B", 8)
        pdf.set_fill_color(226, 232, 240)
        for h, w in cols:
            pdf.cell(w, 6, h, border=1, fill=True, align="C")
        pdf.ln()
        pdf.set_font("Helvetica", "", 8)
        for rs in stats_list:
            vals = [
                rs.group_name,
                str(rs.signal_count),
                str(rs.matured_count),
                _fmt_num(rs.mean_raw_return_pct, "%"),
                _fmt_num(rs.mean_alpha_pct, "%"),
                _fmt_num(rs.win_rate_pct, "%", digits=1),
                _fmt_num(rs.beat_benchmark_rate_pct, "%", digits=1),
                _fmt_num(rs.avg_max_drawdown_30d_pct, "%"),
            ]
            for (_, w), val in zip(cols, vals):
                pdf.cell(w, 5.8, _pdf_safe(val), border=1, align="L" if w >= 60 else "C")
            pdf.ln()
        pdf.ln(3)

    _draw_stats_table("1. Divergence Regime Attribution", summary.regime_stats)
    _draw_stats_table("2. Conviction Tier Attribution", summary.conviction_tier_stats)

    # Top Audit Ledger Sample (first 15 rows)
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6.5, "3. Signal Audit Ledger (Latest 15 Signals)", new_x="LMARGIN", new_y="NEXT")
    acols = [
        ("Date", 24),
        ("Ticker", 18),
        ("Conv.", 16),
        ("Regime", 52),
        ("Entry $", 22),
        ("7d Ret%", 22),
        ("7d Alpha%", 22),
        ("30d Ret%", 24),
        ("30d Alpha%", 25),
        ("MaxDD 30d", 26),
        ("Status", 26),
    ]
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(226, 232, 240)
    for h, w in acols:
        pdf.cell(w, 6, h, border=1, fill=True, align="C")
    pdf.ln()
    pdf.set_font("Helvetica", "", 8)
    for o in summary.outcomes[:15]:
        status_str = o.status_30d if summary.horizon_days >= 21 else o.status_7d
        if o.is_demo:
            status_str = f"{status_str} (Demo)"
        avals = [
            o.signal_date,
            o.ticker,
            str(o.conviction_score),
            o.divergence_regime[:26],
            _fmt_num(o.entry_price, prefix="$"),
            _fmt_num(o.return_7d_pct, "%"),
            _fmt_num(o.alpha_7d_pct, "%"),
            _fmt_num(o.return_30d_pct, "%"),
            _fmt_num(o.alpha_30d_pct, "%"),
            _fmt_num(o.max_drawdown_30d_pct, "%"),
            status_str,
        ]
        for (_, w), val in zip(acols, avals):
            pdf.cell(w, 5.5, _pdf_safe(val), border=1, align="L" if w >= 40 else "C")
        pdf.ln()

    pdf_bytes = bytes(pdf.output())
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(pdf_bytes)
    return pdf_bytes
