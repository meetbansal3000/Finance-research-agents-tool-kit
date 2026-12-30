"""Generate the institutional Meridian User Guide PDF (docs/Meridian_User_Guide.pdf)."""

from __future__ import annotations

from pathlib import Path
from fpdf import FPDF

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PDF = PROJECT_ROOT / "docs" / "Meridian_User_Guide.pdf"


class MeridianGuidePDF(FPDF):
    def header(self) -> None:
        self.set_fill_color(11, 17, 32)
        self.rect(0, 0, 210, 18, style="F")
        self.set_y(5)
        self.set_font("Helvetica", "B", 11)
        self.set_text_color(16, 185, 129)
        self.cell(0, 8, "MERIDIAN  |  Institutional Research & Live Terminal User Guide", align="L")
        self.ln(15)

    def footer(self) -> None:
        self.set_y(-14)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(120, 130, 145)
        self.cell(0, 8, f"Meridian Workstation  -  Confidential User Onboarding Guide  |  Page {self.page_no()}", align="C")

    def section_title(self, title: str) -> None:
        self.ln(3)
        self.set_font("Helvetica", "B", 13)
        self.set_text_color(15, 23, 42)
        self.cell(0, 8, title, new_x="LMARGIN", new_y="NEXT")
        self.set_draw_color(16, 185, 129)
        self.set_line_width(0.6)
        self.line(10, self.get_y(), 200, self.get_y())
        self.ln(3)

    def body_text(self, text: str) -> None:
        self.set_font("Helvetica", "", 10)
        self.set_text_color(30, 41, 59)
        self.multi_cell(0, 5.5, text)
        self.ln(1.5)

    def bullet(self, lead: str, text: str) -> None:
        self.set_x(13)
        self.set_font("Helvetica", "B", 9.5)
        self.set_text_color(15, 23, 42)
        self.write(5.2, f"- {lead}: ")
        self.set_font("Helvetica", "", 9.5)
        self.set_text_color(51, 65, 85)
        self.multi_cell(0, 5.2, text)
        self.ln(0.8)


def generate_pdf(output_path: Path = OUTPUT_PDF) -> Path:
    pdf = MeridianGuidePDF()
    pdf.set_auto_page_break(auto=True, margin=18)

    # Page 1: Welcome & Quick Start
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 10, "Welcome to Meridian Workstation", new_x="LMARGIN", new_y="NEXT")
    pdf.body_text(
        "Meridian is an autonomous equity research, multi-asset analytics, and live market terminal suite. "
        "Your account unlocks both the Streamlit Research Dashboard and the Meridian V3 HTML5 Live Terminal "
        "through a single secure sign-in."
    )

    pdf.section_title("1. Signing In & First Steps")
    pdf.bullet("Step 1 - Sign In", "Enter the User ID and Password provided to you on the login screen.")
    pdf.bullet("Step 2 - Single-Login Access", "Signing into the Dashboard automatically unlocks the embedded Live Terminal tab and its 'Open Full Screen' view via a short-lived signed session token.")
    pdf.bullet("Step 3 - Add Your Own API Keys", "Open 'My API Keys' in the left sidebar to paste your free or personal API keys. Keys are encrypted strictly for your account and saved so you do not have to re-enter them.")
    pdf.bullet("Step 4 - Safety Defaults", "Trading is locked to Paper Mode (Alpaca) and Dry-Run/Read-Only (Indian Kite) by default so you can explore without placing live orders.")

    pdf.section_title("2. Navigating the 4 Core Domains")
    pdf.bullet("Market Intelligence & Screening", "Executive Summary, Coverage Scorecard, Watchlist Screener, and TradingView / Live Terminal integration.")
    pdf.bullet("Fundamental Research & Valuation", "SEC EDGAR 10-K/10-Q/20-F extraction, Interactive DCF & Reverse DCF, Financial Copilot Q&A, and the 15-agent AI Research Committee (Analyst, Verifier, Skeptic, Note Extractor, NVIDIA NIM).")
    pdf.bullet("Quantitative Risk & Multi-Asset Desk", "Portfolio QP optimization (Markowitz / GMV), Monte Carlo simulations, Options Greeks (1st & 2nd order), Futures & Commodities, Fixed Income Macro, Crypto Derivatives, and Cross-Asset VaR/CVaR stress testing.")
    pdf.bullet("Indian Markets & Live Terminal (V3)", "24/7 Hybrid Indian Market coverage (NSE/BSE/NFO/MCX via Kite + yfinance .NS/.BO fallback) and the real-time HTML5 Terminal.")

    # Page 2: Live Terminal Navigation & Shortcuts
    pdf.add_page()
    pdf.section_title("3. Meridian V3 Live Terminal Shortcuts")
    pdf.body_text(
        "Open the 'Live Terminal' tab inside the Dashboard or click 'Open Full Screen' to launch the dedicated "
        "FastAPI + Lightweight Charts v5 terminal."
    )
    pdf.bullet("Command Palette", "Press Ctrl+K or / anywhere inside the Terminal to jump to any ticker or desk view.")
    pdf.bullet("Workspace Views (Keys 1-5)", "Switch rapidly between Charting, Desk Risk Telemetry, Macro & Yield Curves, Filings/News, and Indian Markets.")
    pdf.bullet("Quick Commands", "Try 'NVDA GP' (chart), 'DESK' (risk state), 'MACRO' (FRED rates & curves), or toggle between 'US / ALPACA' and 'IN / KITE'.")

    pdf.section_title("4. Adding & Managing Your Private API Keys (BYOK)")
    pdf.body_text(
        "Meridian works out of the box with free yfinance prices, but adding your own free-tier API keys unlocks "
        "all 15 AI research agents, live US WebSocket feeds, official SEC filings, and FRED macro series."
    )
    pdf.bullet("Where to Add Keys", "Sign in -> Left Sidebar -> Expand 'My API Keys' -> Paste each key -> Click 'Save My Keys'.")
    pdf.bullet("Persistence", "Your keys are encrypted per-user (keyed to your User ID) and stored in Supabase (or encrypted vault), so they remain saved across browser closes and restarts.")
    pdf.bullet("Privacy Guarantee", "No other user can view, decrypt, or overwrite your keys. Input boxes never display raw keys after saving - only a masked suffix like '....1234'. Click 'Clear All' anytime to wipe them.")
    pdf.bullet("Data Isolation", "Your Supabase research records, trade ledgers, and snapshots are automatically scoped to your User ID (tenant_id).")

    # Page 3: Complete API Key Directory with Signup URLs
    pdf.add_page()
    pdf.section_title("5. API Keys Directory & Direct Signup URLs")
    pdf.body_text("Create a free account at any provider below, copy your API key, and paste it into 'My API Keys':")

    providers = [
        ("NVIDIA NIM (Free tier)", "NVIDIA_API_KEY", "https://build.nvidia.com", "Primary AI agents (Nemotron, Vision-LLM)"),
        ("Google Gemini (Free tier)", "GEMINI_API_KEY", "https://aistudio.google.com/apikey", "Financial Copilot & backup AI reasoning"),
        ("Alpaca Paper (Free)", "APCA_API_KEY_ID / SECRET", "https://app.alpaca.markets/signup", "Live US WebSocket bars & paper trading"),
        ("Finnhub (Free tier)", "FINNHUB_API_KEY", "https://finnhub.io/register", "Backup quotes, earnings & market news"),
        ("FRED Macro (Free)", "FRED_API_KEY", "https://fredaccount.stlouisfed.org/apikeys", "Treasury yield curves & macro indicators"),
        ("SEC EDGAR (No signup)", "SEC_EDGAR_USER_AGENT", "Enter: YourName you@email.com", "Official 10-K / 10-Q / 20-F filings"),
        ("OpenRouter (Optional)", "OPENROUTER_API_KEY", "https://openrouter.ai/keys", "Free/paid multi-model LLM fallback"),
        ("Vercel AI Gateway ($0)", "AI_GATEWAY_API_KEY", "https://vercel.com/ai-gateway", "Zero-cost fallback model routing"),
        ("OpenAI (Optional)", "OPENAI_API_KEY", "https://platform.openai.com/api-keys", "Optional GPT-4o-mini fallback"),
        ("Massive / Polygon (Opt.)", "MASSIVE_API_KEY", "https://massive.com", "Optional Terminal market data feed"),
    ]

    pdf.set_fill_color(241, 245, 249)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(42, 7, "Provider", border=1, fill=True)
    pdf.cell(44, 7, "Key Name", border=1, fill=True)
    pdf.cell(54, 7, "Signup URL", border=1, fill=True)
    pdf.cell(50, 7, "Unlocks", border=1, fill=True, new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "", 7.8)
    for name, key_name, url, desc in providers:
        pdf.set_text_color(15, 23, 42)
        pdf.cell(42, 6.5, name, border=1)
        pdf.cell(44, 6.5, key_name, border=1)
        pdf.set_text_color(2, 132, 199)
        pdf.cell(54, 6.5, url, border=1, link=url if url.startswith("http") else "")
        pdf.set_text_color(51, 65, 85)
        pdf.cell(50, 6.5, desc, border=1, new_x="LMARGIN", new_y="NEXT")

    pdf.ln(5)
    pdf.section_title("6. Tips & Troubleshooting")
    pdf.bullet("Terminal Shows Offline?", "Click the 'Sync' button inside the Live Terminal tab or refresh the page.")
    pdf.bullet("Indian Stocks", "Use '.NS' (NSE) or '.BO' (BSE) suffixes such as TCS.NS, RELIANCE.NS, or INFY.NS in the Dashboard, or toggle 'IN / KITE' in the Terminal.")
    pdf.bullet("Sign Out on Shared Computers", "Always click 'Sign Out' in the left sidebar when finished; this clears your active session and cached handoff token immediately.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(output_path))
    return output_path


if __name__ == "__main__":
    out = generate_pdf()
    print(f"Generated: {out} ({out.stat().st_size} bytes)")
