"""
tools/auto_portfolio_chat.py
Conversational Portfolio Manager & Real-Time Diagnostics Advisor.

Backed by:
  - AutoPortfolioManager & Fast Risk Daemon telemetry (journal/auto_pilot_log.jsonl, fast_daemon_status.json)
  - AIPortfolioCommittee (CrossAssetRiskOfficer VaR/CVaR, OptionsGreekStrategist, journal/ai_committee_cache.json)
  - PaperTradingEngine & RiskBudgetEngine (journal/paper_portfolio.json, journal/blocked_trades.jsonl)
  - ProvenanceLedger & SEC EDGAR dossiers (reports/)
  - Reasoning LLMs (NVIDIA NIM Nemotron / Vercel AI Gateway) with instant deterministic fallback
"""

from __future__ import annotations

import json
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional

from tools.ai_portfolio_committee import DEFAULT_AI_CACHE_PATH, load_ai_committee_cache
from tools.auto_portfolio_manager import (
    DEFAULT_DAEMON_STATUS_PATH,
    DEFAULT_LOG_PATH,
    PROJECT_DIR,
    load_fast_daemon_status,
    read_recent_auto_logs,
)
from tools.broker_client import is_kill_switch_active
from tools.paper_trading import PaperTradingEngine, get_paper_trading_engine
from tools.risk_budget import DEFAULT_BLOCKED_TRADES_LOG_PATH


_NEGATIVE_VERDICT_TERMS = (
    "HIGH LEVERAGE",
    "SELL",
    "AVOID",
    "WEAK",
    "RISK",
    "DANGER",
    "ALERT",
    "DISTRESSED",
    "BEARISH",
    "UNDERPERFORM",
    "VETO",
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Convert value to a finite float, rejecting booleans and non-finite inputs."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _parse_positive_finite(value: Any) -> Optional[float]:
    """Return a strictly positive finite float, or None if invalid."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def _read_jsonl_tail(path: str, limit: int = 10) -> List[Dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return []
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return rows[-limit:]


def _latest_dossier_summary(project_dir: str, ticker: str) -> Dict[str, Any]:
    reports_dir = os.path.join(project_dir, "reports")
    clean_sym = "".join(ch for ch in str(ticker or "").upper() if ch.isalnum() or ch in "._-")
    if not clean_sym or not os.path.isdir(reports_dir):
        return {"found": False, "ticker": clean_sym or "NVDA"}

    matches: List[os.DirEntry] = []
    try:
        for entry in os.scandir(reports_dir):
            if entry.is_dir() and (entry.name.upper().startswith(f"{clean_sym}_") or entry.name.upper() == clean_sym):
                if os.path.isfile(os.path.join(entry.path, "final_report.md")):
                    matches.append(entry)
    except OSError:
        return {"found": False, "ticker": clean_sym}

    if not matches:
        return {"found": False, "ticker": clean_sym}

    matches.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    latest = matches[0]
    snippet = ""
    try:
        with open(os.path.join(latest.path, "final_report.md"), "r", encoding="utf-8", errors="replace") as f:
            snippet = f.read(600).strip()
    except OSError:
        snippet = ""

    return {
        "found": True,
        "ticker": clean_sym,
        "folder": latest.name,
        "snippet": snippet,
    }


def collect_system_diagnostics(
    project_dir: Optional[str] = None,
    active_ticker: str = "NVDA",
    *,
    daemon_status_path: Optional[str] = None,
    auto_log_path: Optional[str] = None,
    blocked_trades_path: Optional[str] = None,
    committee_cache_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Gather grounded portfolio, risk, daemon, blocked-trade, and integration diagnostics."""
    root = project_dir or PROJECT_DIR
    d_path = daemon_status_path or (
        os.path.join(root, "journal", "fast_daemon_status.json")
        if project_dir
        else DEFAULT_DAEMON_STATUS_PATH
    )
    l_path = auto_log_path or (
        os.path.join(root, "journal", "auto_pilot_log.jsonl")
        if project_dir
        else DEFAULT_LOG_PATH
    )
    b_path = blocked_trades_path or (
        os.path.join(root, "journal", "blocked_trades.jsonl")
        if project_dir
        else DEFAULT_BLOCKED_TRADES_LOG_PATH
    )
    c_path = committee_cache_path or (
        os.path.join(root, "journal", "ai_committee_cache.json")
        if project_dir
        else DEFAULT_AI_CACHE_PATH
    )

    is_custom_project_dir = bool(project_dir) and os.path.abspath(project_dir) != os.path.abspath(PROJECT_DIR)
    try:
        if is_custom_project_dir:
            pf_path = os.path.join(root, "journal", "paper_portfolio.json")
            if os.path.isfile(pf_path):
                portfolio = PaperTradingEngine(portfolio_file=pf_path).load_portfolio()
            else:
                portfolio = {"positions": [], "total_equity": 0.0}
        else:
            portfolio = get_paper_trading_engine().load_portfolio()
    except Exception as exc:
        portfolio = {"error": str(exc), "positions": [], "total_equity": 0.0}

    daemon_status = load_fast_daemon_status(d_path)
    recent_logs = read_recent_auto_logs(limit=8, log_path=l_path)
    blocked_trades = _read_jsonl_tail(b_path, limit=8)
    committee_cache = load_ai_committee_cache(c_path)
    dossier = _latest_dossier_summary(root, active_ticker)

    keys_status = {
        "nvidia_nim": bool(os.getenv("NVIDIA_API_KEY") or os.getenv("NVIDIA_API_KEYS") or os.getenv("NVAPI_KEY")),
        "alpaca_paper": bool(
            (os.getenv("APCA_API_KEY_ID") or os.getenv("ALPACA_API_KEY"))
            and (os.getenv("APCA_API_SECRET_KEY") or os.getenv("ALPACA_SECRET_KEY"))
        ),
        "vercel_gateway": bool(os.getenv("AI_GATEWAY_API_KEY") or os.getenv("VERCEL_AI_GATEWAY_API_KEY")),
        "sec_edgar": bool(os.getenv("SEC_EDGAR_USER_AGENT")),
    }

    issues: List[str] = []
    actions: List[str] = []

    if portfolio.get("error"):
        issues.append(f"Paper portfolio load error: {portfolio['error']}")
        actions.append("Inspect journal/paper_portfolio.json for malformed JSON or file lock contention.")

    if daemon_status.get("last_error"):
        issues.append(f"Fast Risk Daemon error: {daemon_status['last_error']}")
        actions.append("Check journal/fast_daemon_status.json and restart the background Fast Risk Daemon.")
    elif not daemon_status.get("running"):
        issues.append("Fast Risk Daemon is not currently running (manual/on-demand cycle mode active).")
        actions.append("Start the Fast Risk Daemon from the Auto Pilot tab if you want continuous background monitoring.")

    for row in recent_logs:
        err = row.get("error") or row.get("last_error")
        if err:
            issues.append(f"Auto-Pilot cycle error ({str(row.get('timestamp_et', ''))[:19]}): {err}")

    if blocked_trades:
        latest_bt = blocked_trades[-1]
        issues.append(
            f"Latest blocked trade: {latest_bt.get('symbol', '?')} {latest_bt.get('side', '')} "
            f"[{latest_bt.get('rule', 'RISK_GATE')}] — {latest_bt.get('rejection_reason', 'gate rejected')}"
        )
        actions.append(
            f"Review Risk Budget & Desk V2 rules before overriding {latest_bt.get('symbol', 'the blocked ticker')}."
        )

    pos_verdicts = committee_cache.get("position_verdicts") or {}
    flagged = [
        f"{sym} ({info.get('verdict') or info.get('action')})"
        for sym, info in pos_verdicts.items()
        if isinstance(info, dict) and str(info.get("verdict") or info.get("action") or "").upper() in ("TRIM", "EXIT", "VETO", "REDUCE", "WARNING")
    ]
    if flagged:
        issues.append(f"AI Committee flagged open positions: {', '.join(flagged)}")
        actions.append(f"Inspect flagged holdings ({', '.join(flagged)}) in Auto Pilot or Portfolio & Positions.")

    if not keys_status["nvidia_nim"] and not keys_status["vercel_gateway"]:
        issues.append("No NVIDIA NIM or Vercel AI Gateway API key detected; running in deterministic local mode.")
        actions.append("Set NVIDIA_API_KEY, AI_GATEWAY_API_KEY, or VERCEL_AI_GATEWAY_API_KEY in .env to enable live LLM synthesis.")

    if not dossier.get("found"):
        actions.append(f"Run Autonomous Research Studio on {dossier.get('ticker', active_ticker)} to generate a verified 10-K dossier.")

    if not actions:
        actions.append("System healthy: review open positions, watch DCF Margin of Safety, or run a committee rebalance dry-run.")

    return {
        "active_ticker": str(active_ticker or "NVDA").strip().upper(),
        "portfolio": {
            "total_equity": _safe_float(portfolio.get("total_equity")),
            "cash_balance": _safe_float(portfolio.get("cash_balance")),
            "buying_power": _safe_float(portfolio.get("buying_power") if portfolio.get("buying_power") is not None else portfolio.get("cash_balance")),
            "reserved_cash": _safe_float(portfolio.get("reserved_cash")),
            "total_invested": _safe_float(portfolio.get("total_invested")),
            "total_open_value": _safe_float(portfolio.get("total_open_value")),
            "gross_exposure": _safe_float(portfolio.get("gross_exposure")),
            "net_exposure": _safe_float(portfolio.get("net_exposure")),
            "leverage_ratio": _safe_float(portfolio.get("leverage_ratio")),
            "max_leverage": _safe_float(portfolio.get("max_leverage"), 1.0),
            "return_pct": _safe_float(portfolio.get("portfolio_return_pct")),
            "position_count": len(portfolio.get("positions") or []),
            "open_orders_count": int(_safe_float(portfolio.get("open_orders_count"), float(len(portfolio.get("open_orders") or [])))),
            "open_orders": [
                {
                    "order_id": o.get("order_id"),
                    "symbol": o.get("symbol"),
                    "side": o.get("side"),
                    "order_type": o.get("order_type"),
                    "qty": o.get("quantity"),
                    "limit_price": o.get("limit_price"),
                    "take_profit_price": o.get("take_profit_price"),
                }
                for o in (portfolio.get("open_orders") or [])[:10]
            ],
            "positions": [
                {
                    "symbol": p.get("symbol"),
                    "side": p.get("side", "BUY"),
                    "qty": p.get("quantity"),
                    "entry_price": p.get("entry_price"),
                    "current_price": p.get("current_price"),
                    "pnl_pct": p.get("unrealized_pnl_pct"),
                    "strategy_type": p.get("strategy_type"),
                    "thesis": p.get("thesis") or p.get("notes"),
                    "invalidation_condition": p.get("invalidation_condition"),
                    "review_date": p.get("review_date"),
                }
                for p in (portfolio.get("positions") or [])[:10]
            ],
        },
        "daemon": {
            "running": bool(daemon_status.get("running")),
            "alpaca_stream_connected": bool(daemon_status.get("alpaca_stream_connected")),
            "last_error": daemon_status.get("last_error"),
        },
        "blocked_trades_count": len(blocked_trades),
        "latest_blocked_trades": blocked_trades[-3:],
        "recent_cycle_count": len(recent_logs),
        "committee_stance": committee_cache.get("portfolio_stance", "NEUTRAL / NOT RUN"),
        "committee_flagged": flagged,
        "dossier": dossier,
        "integrations": keys_status,
        "issues": issues,
        "recommended_actions": actions,
    }


def explain_position_thesis(symbol: str, diag: Dict[str, Any]) -> str:
    """Return Meridian's recorded strategy, thesis, and committee rationale for a symbol."""
    sym = str(symbol or diag.get("active_ticker") or "NVDA").strip().upper()
    positions = [
        p for p in (diag.get("portfolio", {}).get("positions") or [])
        if str(p.get("symbol") or "").strip().upper() == sym
    ]
    dossier = diag.get("dossier") or {}
    lines = [f"**Meridian Strategy & Thesis for `{sym}`:**"]
    if positions:
        for pos in positions[:2]:
            strat = pos.get("strategy_type") or "Standard"
            thesis = pos.get("thesis") or "No thesis text recorded on entry."
            inv = pos.get("invalidation_condition") or "Not specified"
            ep = float(pos.get("entry_price") or 0.0)
            pnl = float(pos.get("pnl_pct") or 0.0)
            lines.append(
                f"- **Open Position:** `{pos.get('side', 'BUY')}` `{pos.get('qty')}` shares @ `${ep:,.2f}` (`{pnl:+.2f}%` P&L)"
            )
            lines.append(f"- **Strategy Used:** `{strat}`")
            lines.append(f"- **Investment Reason / Thesis:** {thesis}")
            lines.append(f"- **Invalidation Guardrail:** {inv}")
    else:
        lines.append(f"- No open paper position currently held in `{sym}`.")

    if dossier.get("found") and str(dossier.get("ticker") or "").upper() == sym:
        lines.append(f"- **Latest Audited Dossier (`reports/{dossier['folder']}`):** {dossier.get('snippet', '')[:240]}")
    else:
        lines.append(f"- **Research Dossier:** No completed dossier found for `{sym}` yet; run Autonomous Research Studio for full 10-K verification.")
    return "\n".join(lines)


def format_portfolio_status_summary(diag: Dict[str, Any], *, include_live_alpaca: bool = True) -> str:
    """Format exact live portfolio positions, invested capital, cash, buying power, and leverage."""
    p = diag.get("portfolio") or {}
    eq = float(p.get("total_equity") or 0.0)
    ret = float(p.get("return_pct") or 0.0)
    inv = float(p.get("total_invested") or 0.0)
    open_val = float(p.get("total_open_value") or inv)
    cash = float(p.get("cash_balance") or 0.0)
    bp = float(p.get("buying_power") or cash)
    lev = float(p.get("leverage_ratio") or 0.0)
    max_lev = float(p.get("max_leverage") or 1.0)
    gross = float(p.get("gross_exposure") or 0.0)
    positions = p.get("positions") or []
    open_orders = p.get("open_orders") or []

    pos_desc = (
        ", ".join(
            f"{pos.get('side', 'BUY')} {pos.get('qty')} {pos.get('symbol')} @ ${float(pos.get('current_price') or pos.get('entry_price') or 0.0):,.2f} ({float(pos.get('pnl_pct') or 0.0):+.2f}%)"
            for pos in positions[:6]
        )
        if positions
        else "none"
    )
    parts = [
        f"Portfolio Equity is ${eq:,.2f} ({ret:+.2f}%).",
        f"Invested Capital: ${inv:,.2f} (Open Market Value: ${open_val:,.2f}).",
        f"Cash Position: ${cash:,.2f} (Buying Power: ${bp:,.2f}).",
        f"Leverage: {lev:.2f}x (Max: {max_lev:.2f}x, Gross Exposure: ${gross:,.2f}).",
        f"Open Positions ({len(positions)}): {pos_desc}.",
        f"Pending Open Orders: {len(open_orders)}.",
    ]

    if include_live_alpaca:
        try:
            from views.alpaca_ui_helpers import get_alpaca_paper_snapshot
            alp = get_alpaca_paper_snapshot(include_positions=True, include_orders=True, timeout_seconds=0.8)
            if alp.get("configured") and alp.get("connected"):
                alp_pos = alp.get("positions") or []
                parts.append(
                    f"Alpaca Paper Live: Equity ${float(alp.get('equity_usd') or 0.0):,.2f}, "
                    f"Cash ${float(alp.get('cash_usd') or 0.0):,.2f}, Buying Power ${float(alp.get('buying_power_usd') or 0.0):,.2f}, "
                    f"Open Positions ({len(alp_pos)})."
                )
        except Exception:
            pass

    return " ".join(parts)


def run_pretrade_research_check(
    symbol: str,
    side: str = "BUY",
    *,
    project_dir: Optional[str] = None,
    scorecard_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Run automatic due-diligence research check before executing a guided trade:
    1. Audited 10-K/20-F dossier check in reports/
    2. AIPortfolioCommittee cached verdict & risk flags
    3. Fundamental scorecard metrics (Operating Margin, Debt/Equity, FCF Conversion, Score)
    """
    clean_sym = str(symbol or "").strip().upper()
    clean_side = "SELL" if str(side or "").strip().upper() in ("SELL", "SHORT") else "BUY"
    root = project_dir or PROJECT_DIR

    dossier = _latest_dossier_summary(root, clean_sym)
    comm_cache = load_ai_committee_cache(
        os.path.join(root, "journal", "ai_committee_cache.json") if project_dir else DEFAULT_AI_CACHE_PATH
    )
    pos_v = (comm_cache.get("position_verdicts") or {}).get(clean_sym) or {}
    cand_v = (comm_cache.get("candidate_verdicts") or {}).get(clean_sym) or {}
    comm_action = str(pos_v.get("action") or cand_v.get("action") or "").upper()

    score_data: Dict[str, Any] = {}
    if scorecard_fn is not None:
        try:
            score_data = scorecard_fn(clean_sym) or {}
        except Exception:
            score_data = {}
    else:
        try:
            from tools.ticker_search import compute_ticker_scorecard_metrics

            score_data = compute_ticker_scorecard_metrics(clean_sym) or {}
        except Exception:
            score_data = {}

    raw_score = score_data.get("Score") if score_data.get("Score") is not None else score_data.get("score")
    score_val = raw_score if (isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) and math.isfinite(float(raw_score))) else None
    verdict_txt = str(score_data.get("Verdict") or score_data.get("verdict") or "").strip().upper()
    signal_txt = str(score_data.get("Signal") or score_data.get("signal") or verdict_txt or "UNKNOWN").strip().upper()
    op_margin = score_data.get("Operating Margin", score_data.get("op_margin", "N/A"))
    debt_eq = score_data.get("Debt/Equity", score_data.get("debt_to_equity", "N/A"))
    balance_sheet = score_data.get("Balance Sheet", score_data.get("balance_sheet", "N/A"))

    flags: List[str] = []
    if clean_side == "BUY" and comm_action in ("VETO", "TRIM", "EXIT", "REDUCE", "SELL"):
        flags.append(f"AI Committee flagged `{clean_sym}` as `{comm_action}`")
    if clean_side == "BUY" and score_val is not None and score_val < 40:
        flags.append(f"Fundamental scorecard is weak (`Score={score_val}` / `{signal_txt}`)")
    elif clean_side == "BUY":
        combined_verdict = f"{verdict_txt} {signal_txt}".strip()
        if any(term in combined_verdict for term in _NEGATIVE_VERDICT_TERMS):
            flags.append(f"Fundamental scorecard flagged `{signal_txt}`")
    if clean_side == "BUY" and "FRAGIL" in str(dossier.get("snippet") or "").upper():
        flags.append("Skeptic dossier flagged HIGH FRAGILITY")

    passed = len(flags) == 0
    summary = (
        f"Research Check (`{clean_sym}` · {clean_side}): Score `{score_val if score_val is not None else 'N/A'}`, "
        f"Signal `{signal_txt}`, Op Margin `{op_margin}`, D/E `{debt_eq}`, Balance Sheet `{balance_sheet}`, "
        f"Dossier `{'FOUND' if dossier.get('found') else 'NONE'}`"
    )
    if flags:
        summary += " · Flags: " + "; ".join(flags)
    return {
        "passed": passed,
        "symbol": clean_sym,
        "side": clean_side,
        "score": score_val,
        "signal": signal_txt,
        "dossier_found": bool(dossier.get("found")),
        "flags": flags,
        "summary": summary,
    }


def execute_voice_trade_command(
    symbol: str,
    side: str,
    *,
    quantity: float = 10.0,
    limit_price: Optional[float] = None,
    take_profit_price: Optional[float] = None,
    stop_loss_price: Optional[float] = None,
    skip_research: bool = False,
    price_resolver: Optional[Callable[[str], float]] = None,
    engine: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Execute a BUY (invest) or SELL (short) market/limit order through PaperTradingEngine
    with optional target exit (`take_profit_price`), grounded strictly in live spot quotes.
    """
    import datetime

    clean_sym = str(symbol or "").strip().upper()
    clean_side = "SELL" if str(side or "").strip().upper() in ("SELL", "SHORT") else "BUY"

    qty = _parse_positive_finite(quantity)
    if qty is None:
        return {
            "ok": False,
            "symbol": clean_sym,
            "side": clean_side,
            "quantity": quantity,
            "price": 0.0,
            "limit_price": None,
            "take_profit_price": None,
            "message": f"Order Blocked: Invalid quantity ({quantity!r}); must be a finite number > 0.",
        }

    eff_limit = _parse_positive_finite(limit_price) if limit_price is not None else None
    eff_tp = _parse_positive_finite(take_profit_price) if take_profit_price is not None else None
    eff_sl = _parse_positive_finite(stop_loss_price) if stop_loss_price is not None else None
    if limit_price is not None and eff_limit is None:
        return {"ok": False, "symbol": clean_sym, "side": clean_side, "quantity": qty, "price": 0.0, "message": f"Order Blocked: Invalid limit_price ({limit_price!r})."}
    if take_profit_price is not None and eff_tp is None:
        return {"ok": False, "symbol": clean_sym, "side": clean_side, "quantity": qty, "price": 0.0, "message": f"Order Blocked: Invalid take_profit_price ({take_profit_price!r})."}
    if stop_loss_price is not None and eff_sl is None:
        return {"ok": False, "symbol": clean_sym, "side": clean_side, "quantity": qty, "price": 0.0, "message": f"Order Blocked: Invalid stop_loss_price ({stop_loss_price!r})."}

    ks_active, ks_reason = is_kill_switch_active()
    if ks_active:
        return {
            "ok": False,
            "symbol": clean_sym,
            "side": clean_side,
            "quantity": qty,
            "price": 0.0,
            "limit_price": eff_limit,
            "take_profit_price": eff_tp,
            "message": f"Order Blocked: Trading kill switch is active ({ks_reason}).",
        }

    if not clean_sym:
        return {"ok": False, "message": "Order Blocked: No target ticker symbol provided."}

    spot_px = 0.0
    if price_resolver is not None:
        try:
            spot_px = _safe_float(price_resolver(clean_sym))
        except Exception:
            spot_px = 0.0
    else:
        try:
            from tools.meridian_desk_ui import resolve_and_fetch_live_asset

            live_data = resolve_and_fetch_live_asset(clean_sym)
            spot_px = _safe_float(live_data.get("price"))
        except Exception:
            spot_px = 0.0

    # For explicit limit orders when live spot is temporarily unavailable, use limit price only as last-resort ref?
    # Keep zero-fabrication rule: require live market spot quote > 0.
    if spot_px <= 0.0:
        return {
            "ok": False,
            "symbol": clean_sym,
            "side": clean_side,
            "quantity": qty,
            "price": 0.0,
            "limit_price": eff_limit,
            "take_profit_price": eff_tp,
            "message": f"Order Blocked: Live market quote unavailable for {clean_sym}.",
        }

    pe = engine or get_paper_trading_engine()
    action_word = "Short" if clean_side == "SELL" else "Long Invest"
    route_tag = "Direct" if skip_research else "Research-Gated"
    order_type = "limit" if eff_limit is not None else "market"
    inv_rule = (
        f"Target exit at ${eff_tp:,.2f}."
        if eff_tp is not None
        else (
            "Close short if price rises +15% above entry."
            if clean_side == "SELL"
            else "Close long if price drops -15% below entry."
        )
    )
    trade_kwargs: Dict[str, Any] = {
        "symbol": clean_sym,
        "asset_class": "Equities",
        "side": clean_side,
        "quantity": qty,
        "price": spot_px,
        "strategy_type": f"Meridian Voice {action_word} ({route_tag})",
        "order_type": order_type,
        "limit_price": eff_limit,
        "take_profit_price": eff_tp,
        "stop_loss_price": eff_sl,
        "queue_unfilled_limit": True if eff_limit is not None else None,
        "thesis": (
            f"Meridian voice/chat {route_tag.lower()} {clean_side} {order_type} order for {qty:g} shares "
            f"of {clean_sym} (spot ${spot_px:,.2f}"
            f"{f', entry limit ${eff_limit:,.2f}' if eff_limit is not None else ''}"
            f"{f', exit target ${eff_tp:,.2f}' if eff_tp is not None else ''})."
        ),
        "invalidation_condition": inv_rule,
        "review_date": (datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d"),
    }
    ok, msg, details = pe.execute_trade(**trade_kwargs)
    return {
        "ok": bool(ok),
        "symbol": clean_sym,
        "side": clean_side,
        "quantity": qty,
        "price": spot_px,
        "order_type": order_type,
        "limit_price": eff_limit,
        "take_profit_price": eff_tp,
        "skip_research": skip_research,
        "details": details,
        "message": str(msg),
    }


def _deterministic_manager_reply(question: str, diag: Dict[str, Any]) -> str:
    q = (question or "").strip().lower()
    p = diag["portfolio"]
    issues = diag["issues"]
    actions = diag["recommended_actions"]

    if (
        any(k in q for k in (
            "invested amount", "amount invested", "is invested", "total invested", "invested capital",
            "cash", "buying power", "leverage", "current position", "open position", "open orders",
            "portfolio equity", "portfolio status", "portfolio value",
        ))
        and "why" not in q
    ):
        return format_portfolio_status_summary(diag)

    if any(w in q for w in ("why", "invest", "strategy", "thesis", "bought")) and any(
        w in q for w in ("invest", "stock", "position", "strategy", "thesis", "bought", "hold")
    ):
        return explain_position_thesis(diag["active_ticker"], diag)

    if any(w in q for w in ("wrong", "error", "fail", "block", "bug", "stuck", "issue")):
        lines = ["**Meridian System & Portfolio Diagnostics:**"]
        if issues:
            for item in issues[:5]:
                lines.append(f"- {item}")
        else:
            lines.append("- No runtime errors, daemon faults, or blocked trades were found in `journal/`.")
        if diag["latest_blocked_trades"]:
            lines.append("\n**Recent Blocked Orders (`journal/blocked_trades.jsonl`):**")
            for bt in diag["latest_blocked_trades"]:
                lines.append(
                    f"- `{bt.get('symbol', '?')}` ({bt.get('side', '')}): "
                    f"`{bt.get('rule', 'RULE')}` — {bt.get('rejection_reason', 'rejected')}"
                )
        lines.append("\n**Recommended Fix / Next Step:**")
        for act in actions[:3]:
            lines.append(f"- {act}")
        return "\n".join(lines)

    if any(w in q for w in ("back", "who", "model", "reason", "agent", "engine")):
        ints = diag["integrations"]
        llm_status = "NVIDIA NIM (Nemotron Lightning/Ultra)" if ints["nvidia_nim"] else (
            "Vercel AI Gateway" if ints["vercel_gateway"] else "Deterministic Local Engine (no LLM key set)"
        )
        return (
            "**Meridian Backing Architecture & Reasoning Stack:**\n"
            f"- **Active Reasoning Layer:** {llm_status}\n"
            "- **Quantitative & Risk Engines:** `AutoPortfolioManager`, `CrossAssetRiskOfficer` (Parametric VaR/CVaR), "
            "`OptionsGreekStrategist`, and `PortfolioQPOptimizer` (cuOpt Markowitz).\n"
            "- **Research Oversight:** `AIPortfolioCommittee` + `AnalystAgent`, `IndependentVerifier`, and `SkepticAgent` anchored via `ProvenanceLedger`.\n"
            f"- **Current Book:** `${p['total_equity']:,.2f}` equity across `{p['position_count']}` positions (`{p['return_pct']:+.2f}%` return); "
            f"Committee Stance: `{diag['committee_stance']}`."
        )

    pos_str = ", ".join(f"{x['symbol']} ({x['side']} {x['qty']})" for x in p["positions"][:5]) or "None"
    lines = [
        f"**Meridian Portfolio Brief (`{diag['active_ticker']}` Focus):**",
        f"- **Portfolio State:** `${p['total_equity']:,.2f}` equity (`${p['cash_balance']:,.2f}` cash, `{p['return_pct']:+.2f}%` return) · Open: {pos_str}.",
        f"- **Committee Stance:** `{diag['committee_stance']}` · **Fast Daemon:** `{'RUNNING' if diag['daemon']['running'] else 'STANDBY'}` · **Blocked Orders:** `{diag['blocked_trades_count']}`.",
    ]
    if issues:
        lines.append("\n**Attention / Diagnostics:**")
        for item in issues[:3]:
            lines.append(f"- {item}")
    lines.append("\n**What To Do Next:**")
    for act in actions[:3]:
        lines.append(f"- {act}")
    return "\n".join(lines)


class AutoPortfolioChatAdvisor:
    """
    Conversational interface to Meridian's Auto Portfolio Manager.
    Always grounds answers in live portfolio/log/risk diagnostics before
    optionally invoking fast NVIDIA NIM / Vercel AI Gateway reasoning.
    """

    def __init__(self, project_dir: Optional[str] = None):
        self.project_dir = project_dir or PROJECT_DIR

    def reply(
        self,
        question: str,
        *,
        active_ticker: str = "NVDA",
        history: Optional[List[Dict[str, str]]] = None,
        use_llm: bool = True,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        diag = collect_system_diagnostics(self.project_dir, active_ticker=active_ticker)
        sources = ["journal/paper_portfolio.json", "journal/fast_daemon_status.json", "journal/ai_committee_cache.json"]
        if diag["blocked_trades_count"] > 0:
            sources.append("journal/blocked_trades.jsonl")
        if diag["dossier"].get("found"):
            sources.append(f"reports/{diag['dossier']['folder']}/final_report.md")

        if use_llm and (diag["integrations"]["nvidia_nim"] or diag["integrations"]["vercel_gateway"]):
            llm_out = self._try_llm_reply(question, diag, history=history)
            if llm_out:
                return {
                    "answer": llm_out["text"],
                    "diagnostics": diag,
                    "provider": llm_out["provider"],
                    "model": llm_out["model"],
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "sources": sources,
                }

        return {
            "answer": _deterministic_manager_reply(question, diag),
            "diagnostics": diag,
            "provider": "Deterministic Diagnostic Engine",
            "model": "Quant + Risk + Journal Grounded",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "sources": sources,
        }

    def _try_llm_reply(
        self,
        question: str,
        diag: Dict[str, Any],
        *,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> Optional[Dict[str, str]]:
        sys_prompt = (
            "You are Meridian, the autonomous portfolio manager backed by AIPortfolioCommittee, "
            "CrossAssetRiskOfficer, OptionsGreekStrategist, and ProvenanceLedger. "
            "Answer the user directly in plain, decisive prose. Cite ONLY facts present in the "
            "supplied telemetry JSON—never invent prices, trades, or log errors. If asked why you "
            "invested in a stock, cite its recorded strategy_type, thesis, and invalidation_condition. "
            "If something went wrong, cite the exact error, blocked-trade rule, or missing configuration."
        )
        compact_diag = {
            "active_ticker": diag["active_ticker"],
            "portfolio": diag["portfolio"],
            "daemon": diag["daemon"],
            "latest_blocked_trades": diag["latest_blocked_trades"],
            "committee_stance": diag["committee_stance"],
            "committee_flagged": diag["committee_flagged"],
            "integrations": diag["integrations"],
            "issues": diag["issues"],
            "recommended_actions": diag["recommended_actions"],
        }
        msgs: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
        for turn in (history or [])[-4:]:
            role = turn.get("role")
            content = str(turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                msgs.append({"role": role, "content": content[:500]})
        msgs.append(
            {
                "role": "user",
                "content": f"Telemetry:\n{json.dumps(compact_diag, default=str)}\n\nUser Question: {question}",
            }
        )

        # 1. NVIDIA NIM Lightning (fast non-blocking conversational response)
        if diag["integrations"]["nvidia_nim"]:
            try:
                from openai import OpenAI
                from tools.nvidia_client import NvidiaNimClient

                model_name = os.getenv("NVIDIA_MODEL") or "nvidia/nemotron-3.5-lightning-30b-a3b"
                nv = NvidiaNimClient(default_model=model_name, timeout=10, max_retries=1)
                if nv.is_configured():
                    client = OpenAI(base_url=nv.base_url, api_key=nv.api_key, timeout=10.0)
                    resp = client.chat.completions.create(
                        model=model_name,
                        messages=msgs,
                        temperature=0.2,
                        max_tokens=550,
                        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                    )
                    txt = str((resp.choices[0].message.content if resp.choices else "") or "").strip()
                    if txt:
                        return {"text": txt, "provider": "NVIDIA NIM", "model": model_name}
            except Exception:
                pass

        # 2. Vercel AI Gateway fallback
        if diag["integrations"]["vercel_gateway"]:
            try:
                from tools.vercel_gateway import VercelAiGatewayClient

                vg = VercelAiGatewayClient(timeout=8.0)
                if vg.is_configured():
                    out = vg.chat_completion(
                        messages=msgs,
                        temperature=0.2,
                        max_tokens=550,
                        task_label="Auto Portfolio Manager Chat",
                    )
                    txt = str(out.get("content") or "").strip()
                    if txt:
                        return {
                            "text": txt,
                            "provider": "Vercel AI Gateway",
                            "model": str(out.get("model") or "vercel-gateway"),
                        }
            except Exception:
                pass

        return None
