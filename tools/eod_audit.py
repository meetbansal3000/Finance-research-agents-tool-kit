"""
tools/eod_audit.py - Upgraded task-45 End-of-Day (EOD) Audit & Reconciliation Generator.

Produces institutional daily reconciliation across BOTH Alpaca Paper and Meridian Paper Desk:
- Full equity reconciliation (Start Equity, Realized P&L, Unrealized P&L, TCA/Fees, Net Day $ and %)
- Exposure breakdown (Long $, Short $, Gross x, Net %)
- Strategy attribution table tagged by signal_source (ChartEngine, day-trader-skill ORB, Meridian Auto-Pilot)
  and horizon (intraday vs. swing)
- Top 5 realized winners, Top 5 realized losers, and Exit-Reason summary counts
  (STOP_LOSS, TRAILING_LOCK, TAKE_PROFIT, EOD_FLATTEN)
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from tools.broker_client import AlpacaBrokerClient
from tools.paper_trading import PORTFOLIO_FILE

ET_TZ = ZoneInfo("America/New_York")


def _parse_dt_et(ts: Any) -> Optional[datetime.datetime]:
    if not ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(ET_TZ)
    except Exception:
        return None


def normalize_exit_reason(reason: Any) -> str:
    """Normalize close_reason strings into canonical EOD audit buckets."""
    r = str(reason or "").strip()
    ru = r.upper()
    if "EOD_FLATTEN" in ru or "EOD FLATTEN" in ru or "MARKET CLOSE" in ru or "END OF DAY" in ru:
        return "EOD_FLATTEN"
    if "STOP_LOSS" in ru or "STOP-LOSS" in ru or "RISK STOP" in ru or "MARGIN STOP" in ru:
        return "STOP_LOSS"
    if "TRAILING" in ru or "PROFIT LOCK" in ru or "RSI PROFIT LOCK" in ru:
        return "TRAILING_LOCK"
    if "TAKE_PROFIT" in ru or "PROFIT-TAKING" in ru or "TARGET HIT" in ru:
        return "TAKE_PROFIT"
    return "OTHER"


def infer_signal_source_and_horizon(trade: Dict[str, Any]) -> Tuple[str, str]:
    """Infer canonical (signal_source, horizon) from trade metadata."""
    explicit_src = str(trade.get("signal_source") or "").strip()
    explicit_hor = str(trade.get("horizon") or "").strip().lower()
    strat = str(trade.get("strategy_type") or "").lower()

    if explicit_src:
        src = explicit_src
    elif "chartengine" in strat or "chart strategy" in strat or "chart_strategy" in strat:
        src = "ChartEngine"
    elif "orb" in strat or "day-trader-skill" in strat or "day_trader" in strat:
        src = "day-trader-skill ORB"
    else:
        src = "Meridian Auto-Pilot"

    if explicit_hor in ("intraday", "swing"):
        hor = explicit_hor
    elif any(tag in strat for tag in ("intraday", "day-trade", "orb", "scalp", "leveraged")):
        hor = "intraday"
    else:
        hor = "swing"

    return src, hor


def compute_meridian_reconciliation(
    pf: Dict[str, Any],
    target_date_et: str,
    start_equity_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Reconcile Meridian Paper Desk equity, P&L, TCA/fees, exposure, attribution, and exit counts."""
    closed_all = list(pf.get("closed_trades", []) or [])
    today_closed: List[Dict[str, Any]] = []
    for t in closed_all:
        dt = _parse_dt_et(t.get("closed_at"))
        if dt and dt.strftime("%Y-%m-%d") == target_date_et:
            today_closed.append(t)

    realized_pnl = round(sum(float(t.get("realized_pnl", 0.0) or 0.0) for t in today_closed), 2)
    entry_tca = sum(float((t.get("entry_tca") or {}).get("total_friction_usd", 0.0) or 0.0) for t in today_closed)
    exit_tca = sum(float(t.get("exit_tca_friction_usd", 0.0) or 0.0) for t in today_closed)
    borrow_fees = sum(float(t.get("accumulated_borrow_fees", 0.0) or 0.0) for t in today_closed)
    tca_fees = round(entry_tca + exit_tca + borrow_fees, 2)

    positions = list(pf.get("positions", []) or [])
    unrealized_pnl = round(float(pf.get("total_unrealized_pnl", 0.0) or 0.0), 2)
    current_equity = round(float(pf.get("total_equity", 0.0) or 0.0), 2)

    long_usd = 0.0
    short_usd = 0.0
    for p in positions:
        qty = float(p.get("quantity", 0.0) or 0.0)
        curr_px = float(p.get("current_price", p.get("entry_price", 0.0)) or 0.0)
        mult = float(p.get("multiplier", 1.0) or 1.0)
        mv = abs(qty * curr_px * mult)
        if str(p.get("side") or "BUY").upper() == "SELL":
            short_usd += mv
        else:
            long_usd += mv

    gross_usd = long_usd + short_usd
    net_usd = long_usd - short_usd
    gross_x = round(gross_usd / current_equity, 2) if current_equity > 0 else 0.0
    net_pct = round((net_usd / current_equity) * 100.0, 2) if current_equity > 0 else 0.0

    if start_equity_override is not None and start_equity_override > 0:
        start_equity = round(float(start_equity_override), 2)
    else:
        start_equity = round(current_equity - realized_pnl - unrealized_pnl, 2)

    net_day_dollar = round(current_equity - start_equity, 2)
    net_day_pct = round((net_day_dollar / start_equity) * 100.0, 2) if start_equity > 0 else 0.0

    # Strategy attribution
    attr_map: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(
        lambda: {"trade_count": 0, "wins": 0, "realized_pnl": 0.0, "tca_friction": 0.0}
    )
    exit_counts: Dict[str, int] = {
        "STOP_LOSS": 0,
        "TRAILING_LOCK": 0,
        "TAKE_PROFIT": 0,
        "EOD_FLATTEN": 0,
        "OTHER": 0,
    }

    for t in today_closed:
        src, hor = infer_signal_source_and_horizon(t)
        rpnl = float(t.get("realized_pnl", 0.0) or 0.0)
        t_tca = (
            float((t.get("entry_tca") or {}).get("total_friction_usd", 0.0) or 0.0)
            + float(t.get("exit_tca_friction_usd", 0.0) or 0.0)
        )
        bucket = attr_map[(src, hor)]
        bucket["trade_count"] += 1
        if rpnl > 0:
            bucket["wins"] += 1
        bucket["realized_pnl"] += rpnl
        bucket["tca_friction"] += t_tca

        reason_cat = normalize_exit_reason(t.get("close_reason") or t.get("exit_reason"))
        exit_counts[reason_cat] = exit_counts.get(reason_cat, 0) + 1

    attribution: List[Dict[str, Any]] = []
    for (src, hor), b in sorted(attr_map.items(), key=lambda x: x[1]["realized_pnl"], reverse=True):
        cnt = b["trade_count"]
        attribution.append({
            "signal_source": src,
            "horizon": hor,
            "trade_count": cnt,
            "win_rate_pct": round((b["wins"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
            "realized_pnl": round(b["realized_pnl"], 2),
            "tca_friction": round(b["tca_friction"], 2),
        })

    sorted_by_pnl = sorted(today_closed, key=lambda x: float(x.get("realized_pnl", 0.0) or 0.0), reverse=True)
    top_winners = [
        {
            "symbol": t.get("symbol"),
            "side": t.get("side"),
            "realized_pnl": round(float(t.get("realized_pnl", 0.0) or 0.0), 2),
            "close_reason": normalize_exit_reason(t.get("close_reason")),
        }
        for t in sorted_by_pnl[:5]
        if float(t.get("realized_pnl", 0.0) or 0.0) > 0
    ]
    top_losers = [
        {
            "symbol": t.get("symbol"),
            "side": t.get("side"),
            "realized_pnl": round(float(t.get("realized_pnl", 0.0) or 0.0), 2),
            "close_reason": normalize_exit_reason(t.get("close_reason")),
        }
        for t in reversed(sorted_by_pnl[-5:])
        if float(t.get("realized_pnl", 0.0) or 0.0) < 0
    ]

    return {
        "desk": "Meridian Paper Desk",
        "date_et": target_date_et,
        "start_equity": start_equity,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "tca_fees": tca_fees,
        "net_day_dollar": net_day_dollar,
        "net_day_pct": net_day_pct,
        "current_equity": current_equity,
        "closed_trades_count": len(today_closed),
        "open_positions_count": len(positions),
        "exposure": {
            "long_usd": round(long_usd, 2),
            "short_usd": round(short_usd, 2),
            "gross_x": gross_x,
            "net_usd": round(net_usd, 2),
            "net_pct": net_pct,
        },
        "attribution": attribution,
        "top_winners": top_winners,
        "top_losers": top_losers,
        "exit_reason_counts": exit_counts,
    }


def compute_alpaca_reconciliation(
    alpaca_client: Optional[AlpacaBrokerClient],
    target_date_et: str,
    start_equity_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Reconcile Alpaca Paper account equity, realized P&L, unrealized P&L, and fees."""
    client = alpaca_client or AlpacaBrokerClient(is_paper=True)
    if not getattr(client, "is_configured", False):
        return {
            "desk": "Alpaca Paper",
            "configured": False,
            "start_equity": 0.0,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "tca_fees": 0.0,
            "net_day_dollar": 0.0,
            "net_day_pct": 0.0,
            "current_equity": 0.0,
            "exposure": {"long_usd": 0.0, "short_usd": 0.0, "gross_x": 0.0, "net_usd": 0.0, "net_pct": 0.0},
        }

    acct = client.get_account() or {}
    positions = client.get_positions() or []
    orders = client.get_orders(status="all", limit=500) or []

    current_equity = round(float(acct.get("equity_usd") or 0.0), 2)
    unrealized_pnl = round(sum(float(p.get("unrealized_pnl_usd") or 0.0) for p in positions), 2)

    long_usd = 0.0
    short_usd = 0.0
    for p in positions:
        mv = float(p.get("market_value_usd") or 0.0)
        if mv >= 0:
            long_usd += mv
        else:
            short_usd += abs(mv)

    # FIFO realized P&L from today's filled orders
    filled_today = []
    for o in orders:
        if str(o.get("status") or "").lower() != "filled":
            continue
        dt = _parse_dt_et(o.get("filled_at"))
        if dt and dt.strftime("%Y-%m-%d") == target_date_et:
            filled_today.append(o)
    filled_today.sort(key=lambda o: str(o.get("filled_at") or ""))

    by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for o in filled_today:
        by_sym[str(o.get("symbol") or "").upper()].append(o)

    realized_pnl = 0.0
    for _, ords in by_sym.items():
        lots: List[List[Any]] = []
        for o in ords:
            side = str(o.get("side") or "").lower()
            qty = float(o.get("filled_qty") or 0.0)
            px = float(o.get("filled_avg_price") or 0.0)
            if qty <= 0 or px <= 0:
                continue
            if not lots or lots[0][0] == side:
                lots.append([side, qty, px])
            else:
                rem = qty
                while rem > 1e-9 and lots:
                    l_side, l_qty, l_px = lots[0]
                    matched = min(rem, l_qty)
                    realized_pnl += matched * ((px - l_px) if l_side == "buy" else (l_px - px))
                    rem -= matched
                    l_qty -= matched
                    if l_qty <= 1e-9:
                        lots.pop(0)
                    else:
                        lots[0][1] = l_qty
                if rem > 1e-9:
                    lots.append([side, rem, px])

    realized_pnl = round(realized_pnl, 2)
    tca_fees = 0.0
    if start_equity_override is not None and start_equity_override > 0:
        start_equity = round(float(start_equity_override), 2)
    else:
        raw_last = float(acct.get("last_equity_usd") or acct.get("last_equity") or 0.0)
        start_equity = round(raw_last, 2) if raw_last > 0 else round(current_equity - realized_pnl - unrealized_pnl, 2)

    net_day_dollar = round(current_equity - start_equity, 2)
    net_day_pct = round((net_day_dollar / start_equity) * 100.0, 2) if start_equity > 0 else 0.0
    gross_x = round((long_usd + short_usd) / current_equity, 2) if current_equity > 0 else 0.0
    net_usd = long_usd - short_usd
    net_pct = round((net_usd / current_equity) * 100.0, 2) if current_equity > 0 else 0.0

    return {
        "desk": "Alpaca Paper",
        "configured": True,
        "date_et": target_date_et,
        "start_equity": start_equity,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "tca_fees": tca_fees,
        "net_day_dollar": net_day_dollar,
        "net_day_pct": net_day_pct,
        "current_equity": current_equity,
        "open_positions_count": len(positions),
        "exposure": {
            "long_usd": round(long_usd, 2),
            "short_usd": round(short_usd, 2),
            "gross_x": gross_x,
            "net_usd": round(net_usd, 2),
            "net_pct": net_pct,
        },
    }


def render_eod_audit_markdown(report: Dict[str, Any]) -> str:
    """Render the task-45 EOD Audit Report in clean Markdown."""
    mer = report["meridian"]
    alp = report["alpaca"]
    exp = mer["exposure"]

    lines: List[str] = [
        f"# EOD Risk & P&L Audit — {report['date_et']} (task-45)",
        "",
        "## 1. Dual-Desk Equity Reconciliation",
        "| Desk | Start Equity | Realized P&L | Unrealized P&L | TCA / Fees | Net Day ($) | Net Day (%) | Current Equity |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        (
            f"| **Alpaca Paper** | ${alp['start_equity']:,.2f} | ${alp['realized_pnl']:+,.2f} | "
            f"${alp['unrealized_pnl']:+,.2f} | ${alp['tca_fees']:,.2f} | "
            f"${alp['net_day_dollar']:+,.2f} | {alp['net_day_pct']:+.2f}% | ${alp['current_equity']:,.2f} |"
        ),
        (
            f"| **Meridian Paper Desk** | ${mer['start_equity']:,.2f} | ${mer['realized_pnl']:+,.2f} | "
            f"${mer['unrealized_pnl']:+,.2f} | ${mer['tca_fees']:,.2f} | "
            f"${mer['net_day_dollar']:+,.2f} | {mer['net_day_pct']:+.2f}% | ${mer['current_equity']:,.2f} |"
        ),
        "",
        "## 2. Exposure Breakdown (Meridian Paper Desk)",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Long Exposure ($) | ${exp['long_usd']:,.2f} |",
        f"| Short Exposure ($) | ${exp['short_usd']:,.2f} |",
        f"| Gross Leverage (x) | {exp['gross_x']:.2f}x |",
        f"| Net Exposure (%) | {exp['net_pct']:+.2f}% |",
        "",
        "## 3. Strategy Attribution (`signal_source` x `horizon`)",
        "| Signal Source | Horizon | Trades | Win Rate | Realized P&L | TCA Friction |",
        "| :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    if mer["attribution"]:
        for row in mer["attribution"]:
            lines.append(
                f"| {row['signal_source']} | {row['horizon']} | {row['trade_count']} | "
                f"{row['win_rate_pct']:.1f}% | ${row['realized_pnl']:+,.2f} | ${row['tca_friction']:,.2f} |"
            )
    else:
        lines.append("| _No closed trades today_ | - | 0 | 0.0% | $0.00 | $0.00 |")

    lines.extend([
        "",
        "## 4. Top 5 Realized Winners",
        "| Symbol | Side | Realized P&L | Exit Reason |",
        "| :--- | :--- | ---: | :--- |",
    ])
    if mer["top_winners"]:
        for w in mer["top_winners"]:
            lines.append(f"| {w['symbol']} | {w['side']} | ${w['realized_pnl']:+,.2f} | {w['close_reason']} |")
    else:
        lines.append("| _None_ | - | $0.00 | - |")

    lines.extend([
        "",
        "## 5. Top 5 Realized Losers",
        "| Symbol | Side | Realized P&L | Exit Reason |",
        "| :--- | :--- | ---: | :--- |",
    ])
    if mer["top_losers"]:
        for l_row in mer["top_losers"]:
            lines.append(f"| {l_row['symbol']} | {l_row['side']} | ${l_row['realized_pnl']:+,.2f} | {l_row['close_reason']} |")
    else:
        lines.append("| _None_ | - | $0.00 | - |")

    ec = mer["exit_reason_counts"]
    lines.extend([
        "",
        "## 6. Exit-Reason Summary Counts",
        "| Exit Reason | Count |",
        "| :--- | ---: |",
        f"| `STOP_LOSS` | {ec.get('STOP_LOSS', 0)} |",
        f"| `TRAILING_LOCK` | {ec.get('TRAILING_LOCK', 0)} |",
        f"| `TAKE_PROFIT` | {ec.get('TAKE_PROFIT', 0)} |",
        f"| `EOD_FLATTEN` | {ec.get('EOD_FLATTEN', 0)} |",
        f"| `OTHER` | {ec.get('OTHER', 0)} |",
    ])
    return "\n".join(lines)


def generate_eod_audit_report(
    portfolio_path: str = PORTFOLIO_FILE,
    alpaca_client: Optional[AlpacaBrokerClient] = None,
    target_date_et: Optional[str] = None,
    start_equity_alpaca: Optional[float] = None,
    start_equity_meridian: Optional[float] = None,
) -> Dict[str, Any]:
    """Generate full task-45 EOD audit payload and Markdown report."""
    date_et = target_date_et or datetime.datetime.now(ET_TZ).strftime("%Y-%m-%d")
    pf: Dict[str, Any] = {}
    if os.path.isfile(portfolio_path):
        with open(portfolio_path, "r", encoding="utf-8") as f:
            pf = json.load(f)

    mer = compute_meridian_reconciliation(pf, date_et, start_equity_override=start_equity_meridian)
    alp = compute_alpaca_reconciliation(alpaca_client, date_et, start_equity_override=start_equity_alpaca)
    report = {
        "date_et": date_et,
        "meridian": mer,
        "alpaca": alp,
    }
    report["markdown"] = render_eod_audit_markdown(report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="task-45 Dual-Desk EOD Audit Generator")
    parser.add_argument("--portfolio", default=PORTFOLIO_FILE, help="Path to paper_portfolio.json")
    parser.add_argument("--date", default=None, help="Target ET date YYYY-MM-DD")
    parser.add_argument("--out", default=None, help="Optional output markdown path")
    args = parser.parse_args()

    rep = generate_eod_audit_report(portfolio_path=args.portfolio, target_date_et=args.date)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(rep["markdown"])
    print(rep["markdown"])


if __name__ == "__main__":
    main()
