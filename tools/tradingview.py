"""
tools/tradingview.py - TradingView Integration Engine
Generates embeddable, responsive TradingView widgets for Streamlit:
1. Advanced Real-Time Interactive Candlestick Charts (drawing tools, indicators, live quotes)
2. Technical Analysis Speedometer / Consensus Gauge (Oscillators & Moving Averages)
3. Fundamental Financials & Valuation Ratios
4. Company Profile & Market Overview
"""

import html as html_lib
import json
import os
import re
import subprocess
from typing import Any
from urllib.parse import quote

_TV_SYMBOL_RE = re.compile(r"^[A-Z0-9:._!-]{1,40}$")
_TV_INTERVAL_RE = re.compile(r"^[0-9A-Za-z]{1,6}$")


def _safe_tv_symbol(raw: str) -> str:
    """Validate and normalize a TradingView symbol, falling back to NASDAQ:AAPL."""
    cleaned = (raw or "").strip().upper()
    if _TV_SYMBOL_RE.match(cleaned):
        return cleaned
    return "NASDAQ:AAPL"


def _safe_tv_interval(raw: str, default: str = "D") -> str:
    """Validate a TradingView chart/technical interval string."""
    cleaned = (raw or "").strip()
    if _TV_INTERVAL_RE.match(cleaned):
        return cleaned
    return default


def _safe_tv_height(raw: Any, default: int = 500, minimum: int = 100, maximum: int = 2000) -> int:
    """Coerce widget height to a bounded integer."""
    if isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, val))


def _safe_json_for_script(obj: Any) -> str:
    """Serialize config to JSON safe for embedding inside HTML <script> tags."""
    return json.dumps(obj, indent=2).replace("</", "<\\/")


def launch_tradingview_desktop() -> bool:
    """Launch installed TradingView Desktop application on Windows."""
    # 1. Check known executable locations on Drive D and C
    candidate_paths = [
        r"D:\TradingView.exe",
        r"D:\TradingView\TradingView.exe",
        r"D:\Program Files\TradingView\TradingView.exe",
        r"D:\Apps\TradingView\TradingView.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\TradingView\TradingView.exe"),
        os.path.expandvars(r"%PROGRAMFILES%\TradingView\TradingView.exe"),
        os.path.expandvars(r"%PROGRAMFILES(X86)%\TradingView\TradingView.exe"),
    ]
    for p in candidate_paths:
        if os.path.isfile(p):
            try:
                subprocess.Popen([p])
                return True
            except Exception:
                pass

    # 2. Try Windows Store AppX URI
    try:
        subprocess.Popen(["explorer.exe", "shell:AppsFolder\\TradingView.Desktop_n534cwy3pjxzj!TradingView.Desktop"])
        return True
    except Exception:
        pass

    # 3. Try custom URI protocol
    try:
        os.startfile("tradingview://")
        return True
    except Exception:
        pass

    return False


def get_tradingview_web_url(symbol: str) -> str:
    """Generate official TradingView web chart URL for any global symbol."""
    tv_symbol = _safe_tv_symbol(format_tradingview_symbol(symbol))
    # Preserve ':' (RFC 3986 safe query pchar) so existing NSE:TCS URL contract holds.
    encoded = quote(tv_symbol, safe=":")
    return f"https://www.tradingview.com/chart/?symbol={encoded}"



def format_tradingview_symbol(ticker: str) -> str:
    """
    Format any ticker symbol into a TradingView-compatible symbol format.
    Handles US equities, Indian NSE/BSE, UK LSE, European exchanges, and Crypto.
    """
    clean = (ticker or "").strip().upper()
    if not clean:
        return "NASDAQ:AAPL"

    if clean.endswith(".NS"):
        return f"NSE:{clean[:-3]}"
    elif clean.endswith(".BO"):
        return f"BSE:{clean[:-3]}"
    elif clean.endswith(".L"):
        return f"LSE:{clean[:-2]}"
    elif clean.endswith(".DE"):
        return f"XETR:{clean[:-3]}"
    elif clean.endswith(".PA"):
        return f"EURONEXT:{clean[:-3]}"
    elif clean.endswith(".TO"):
        return f"TSX:{clean[:-3]}"
    elif clean.endswith(".AX"):
        return f"ASX:{clean[:-3]}"
    elif clean.endswith(".T"):
        return f"TSE:{clean[:-2]}"
    elif clean == "BTC-USD":
        return "BINANCE:BTCUSDT"
    elif clean == "ETH-USD":
        return "BINANCE:ETHUSDT"

    # Default US & general symbol
    return _safe_tv_symbol(clean)


def render_tradingview_advanced_chart(
    symbol: str,
    theme: str = "light",
    interval: str = "D",
    height: int = 650
) -> str:
    """
    Generate responsive TradingView Advanced Real-Time Chart widget HTML.
    Includes full institutional indicator suite, drawing tools, and live market quotes.
    """
    tv_symbol = _safe_tv_symbol(format_tradingview_symbol(symbol))
    interval_val = _safe_tv_interval(interval, default="D")
    height_val = _safe_tv_height(height, default=650)
    theme_val = "dark" if str(theme).lower() == "dark" else "light"
    safe_sym_attr = html_lib.escape(quote(tv_symbol, safe=":"), quote=True)
    safe_sym_text = html_lib.escape(tv_symbol, quote=True)
    widget_cfg = {
        "autosize": True,
        "symbol": tv_symbol,
        "interval": interval_val,
        "timezone": "Etc/UTC",
        "theme": theme_val,
        "style": "1",
        "locale": "en",
        "toolbar_bg": "#f1f3f6",
        "enable_publishing": False,
        "allow_symbol_change": True,
        "container_id": "tradingview_chart_widget",
        "hide_side_toolbar": False,
        "withdateranges": True,
        "studies": ["STD;SMA", "STD;RSI", "STD;MACD"],
    }
    widget_json = _safe_json_for_script(widget_cfg)

    html = f"""
    <div class="tradingview-widget-container" style="height:{height_val}px;width:100%;">
      <div id="tradingview_chart_widget" style="height:calc(100% - 32px);width:100%;"></div>
      <div class="tradingview-widget-copyright" style="font-size:12px;color:#888;padding:4px 0;">
        <a href="https://www.tradingview.com/symbols/{safe_sym_attr}/" rel="noopener noreferrer" target="_blank" style="color:#2962FF;text-decoration:none;">
          <span style="color:#2962FF;">{safe_sym_text} Chart</span>
        </a> by TradingView
      </div>
      <script type="text/javascript" src="https://s3.tradingview.com/tv.js"></script>
      <script type="text/javascript">
      new TradingView.widget({widget_json});
      </script>
    </div>
    """
    return html


def render_tradingview_technical_analysis(
    symbol: str,
    theme: str = "light",
    interval: str = "1D",
    height: int = 460
) -> str:
    """
    Generate TradingView Technical Analysis Speedometer / Consensus Gauge widget HTML.
    Aggregates 26 technical indicators across Oscillators and Moving Averages.
    """
    tv_symbol = _safe_tv_symbol(format_tradingview_symbol(symbol))
    interval_val = _safe_tv_interval(interval, default="1D")
    height_val = _safe_tv_height(height, default=460)
    theme_val = "dark" if str(theme).lower() == "dark" else "light"
    widget_json = _safe_json_for_script({
        "interval": interval_val,
        "width": "100%",
        "isTransparent": False,
        "height": str(height_val),
        "symbol": tv_symbol,
        "showIntervalTabs": True,
        "displayMode": "single",
        "locale": "en",
        "colorTheme": theme_val,
    })

    html = f"""
    <div class="tradingview-widget-container" style="height:{height_val}px;width:100%;">
      <div class="tradingview-widget-container__widget"></div>
      <script type="text/javascript" src="https://s3.tradingview.com/external-embedding/embed-widget-technical-analysis.js" async>
      {widget_json}
      </script>
    </div>
    """
    return html


def render_tradingview_financials(
    symbol: str,
    theme: str = "light",
    height: int = 550
) -> str:
    """
    Generate TradingView Financials & Valuation Multiples widget HTML.
    Displays Income Statement, Balance Sheet, and Cash Flow statements.
    """
    tv_symbol = _safe_tv_symbol(format_tradingview_symbol(symbol))
    height_val = _safe_tv_height(height, default=550)
    theme_val = "dark" if str(theme).lower() == "dark" else "light"
    widget_json = _safe_json_for_script({
        "isTransparent": False,
        "largeChartUrl": "",
        "displayMode": "regular",
        "width": "100%",
        "height": str(height_val),
        "colorTheme": theme_val,
        "symbol": tv_symbol,
        "locale": "en",
    })

    html = f"""
    <div class="tradingview-widget-container" style="height:{height_val}px;width:100%;">
      <div class="tradingview-widget-container__widget"></div>
      <script type="text/javascript" src="https://s3.tradingview.com/external-embedding/embed-widget-financials.js" async>
      {widget_json}
      </script>
    </div>
    """
    return html


def render_tradingview_company_profile(
    symbol: str,
    theme: str = "light",
    height: int = 400
) -> str:
    """
    Generate TradingView Company Profile widget HTML.
    Shows company description, sector, industry, and corporate overview.
    """
    tv_symbol = _safe_tv_symbol(format_tradingview_symbol(symbol))
    height_val = _safe_tv_height(height, default=400)
    theme_val = "dark" if str(theme).lower() == "dark" else "light"
    widget_json = _safe_json_for_script({
        "width": "100%",
        "height": str(height_val),
        "colorTheme": theme_val,
        "isTransparent": False,
        "symbol": tv_symbol,
        "locale": "en",
    })

    html = f"""
    <div class="tradingview-widget-container" style="height:{height_val}px;width:100%;">
      <div class="tradingview-widget-container__widget"></div>
      <script type="text/javascript" src="https://s3.tradingview.com/external-embedding/embed-widget-symbol-profile.js" async>
      {widget_json}
      </script>
    </div>
    """
    return html
