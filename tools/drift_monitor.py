"""
tools/drift_monitor.py - Alpaca Paper vs. Meridian Paper Desk Drift Monitor.

Pairs mirrored Alpaca Paper fills against Meridian Paper Desk fills by `trade_uuid`
(with `(symbol, side, timestamp_window)` fallback), computes execution slippage (bps),
latency (seconds), and P&L divergence per ticker and per session, and persists daily
summaries to `journal/drift_summaries/YYYY-MM-DD.json`.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DRIFT_DIR = PROJECT_ROOT / "journal" / "drift_summaries"


def _parse_iso_ts(raw_ts: Any) -> Optional[datetime.datetime]:
    if isinstance(raw_ts, datetime.datetime):
        return raw_ts.astimezone(datetime.timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=datetime.timezone.utc)
    if not raw_ts:
        return None
    s = str(raw_ts).strip()
    if not s:
        return None
    try:
        dt_val = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt_val.astimezone(datetime.timezone.utc) if dt_val.tzinfo else dt_val.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def _extract_fill_price(rec: Dict[str, Any]) -> float:
    for key in ("fill_price", "filled_avg_price", "effective_entry_price", "entry_price", "price", "exit_price"):
        val = rec.get(key)
        if val is not None:
            try:
                f_val = float(val)
                if f_val > 0:
                    return f_val
            except (TypeError, ValueError):
                continue
    return 0.0


def _extract_qty(rec: Dict[str, Any]) -> float:
    for key in ("filled_qty", "quantity", "qty"):
        val = rec.get(key)
        if val is not None:
            try:
                return abs(float(val))
            except (TypeError, ValueError):
                continue
    return 0.0


def _extract_ts(rec: Dict[str, Any]) -> Optional[datetime.datetime]:
    for key in ("filled_at", "executed_at", "opened_at", "submitted_at", "timestamp"):
        dt_val = _parse_iso_ts(rec.get(key))
        if dt_val is not None:
            return dt_val
    return None


class DriftMonitor:
    """Pairs Alpaca Paper fills with Meridian Paper fills and computes drift diagnostics."""

    def __init__(
        self,
        drift_dir: Optional[Union[str, Path]] = None,
        timestamp_window_seconds: float = 120.0,
    ):
        self.drift_dir = Path(drift_dir) if drift_dir is not None else DEFAULT_DRIFT_DIR
        self.timestamp_window_seconds = max(1.0, float(timestamp_window_seconds))

    def pair_fills(
        self,
        meridian_fills: List[Dict[str, Any]],
        alpaca_fills: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Pair Meridian and Alpaca fills:
          1. Exact `trade_uuid` match (when present on both).
          2. Fallback: same `(symbol, side)` within `timestamp_window_seconds` (closest in time).
        """
        m_list = [dict(f) for f in (meridian_fills or [])]
        a_list = [dict(f) for f in (alpaca_fills or [])]

        used_a: set[int] = set()
        used_m: set[int] = set()
        pairs: List[Tuple[Dict[str, Any], Dict[str, Any], str]] = []

        # Pass 1: Match by trade_uuid
        a_by_uuid: Dict[str, List[int]] = {}
        for idx, af in enumerate(a_list):
            uid = str(af.get("trade_uuid") or "").strip()
            if uid:
                a_by_uuid.setdefault(uid, []).append(idx)

        for m_idx, mf in enumerate(m_list):
            uid = str(mf.get("trade_uuid") or "").strip()
            if not uid or uid not in a_by_uuid:
                continue
            cand_indices = [i for i in a_by_uuid[uid] if i not in used_a]
            if cand_indices:
                a_idx = cand_indices[0]
                used_m.add(m_idx)
                used_a.add(a_idx)
                pairs.append((mf, a_list[a_idx], "trade_uuid"))

        # Pass 2: Fallback match by (symbol, side, timestamp_window)
        for m_idx, mf in enumerate(m_list):
            if m_idx in used_m:
                continue
            m_sym = str(mf.get("symbol") or mf.get("ticker") or "").strip().upper()
            m_side = str(mf.get("side") or "").strip().upper()
            m_ts = _extract_ts(mf)
            if not m_sym or not m_side:
                continue

            best_a_idx: Optional[int] = None
            best_dt_diff = float("inf")
            for a_idx, af in enumerate(a_list):
                if a_idx in used_a:
                    continue
                a_sym = str(af.get("symbol") or af.get("ticker") or "").strip().upper()
                a_side = str(af.get("side") or "").strip().upper()
                if a_sym != m_sym or a_side != m_side:
                    continue
                a_ts = _extract_ts(af)
                if m_ts is not None and a_ts is not None:
                    diff = abs((a_ts - m_ts).total_seconds())
                    if diff <= self.timestamp_window_seconds and diff < best_dt_diff:
                        best_dt_diff = diff
                        best_a_idx = a_idx
                elif m_ts is None and a_ts is None and best_a_idx is None:
                    best_dt_diff = 0.0
                    best_a_idx = a_idx

            if best_a_idx is not None:
                used_m.add(m_idx)
                used_a.add(best_a_idx)
                pairs.append((mf, a_list[best_a_idx], "symbol_side_window"))

        unpaired_meridian = [m_list[i] for i in range(len(m_list)) if i not in used_m]
        unpaired_alpaca = [a_list[i] for i in range(len(a_list)) if i not in used_a]
        return {
            "pairs": pairs,
            "unpaired_meridian": unpaired_meridian,
            "unpaired_alpaca": unpaired_alpaca,
        }

    def analyze_session_drift(
        self,
        meridian_fills: List[Dict[str, Any]],
        alpaca_fills: List[Dict[str, Any]],
        *,
        session_date: Optional[str] = None,
        persist: bool = False,
    ) -> Dict[str, Any]:
        """Compute fill slippage (bps), execution latency (s), and P&L divergence per ticker and session."""
        sess_date = session_date or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        paired_res = self.pair_fills(meridian_fills, alpaca_fills)

        pair_records: List[Dict[str, Any]] = []
        by_ticker: Dict[str, Dict[str, Any]] = {}

        slippages: List[float] = []
        abs_slippages: List[float] = []
        latencies: List[float] = []
        total_pnl_div = 0.0

        for mf, af, match_method in paired_res["pairs"]:
            sym = str(mf.get("symbol") or mf.get("ticker") or af.get("symbol") or "").strip().upper()
            side = str(mf.get("side") or af.get("side") or "BUY").strip().upper()
            m_px = _extract_fill_price(mf)
            a_px = _extract_fill_price(af)
            m_qty = _extract_qty(mf)
            a_qty = _extract_qty(af)
            paired_qty = min(m_qty, a_qty) if (m_qty > 0 and a_qty > 0) else max(m_qty, a_qty)

            if m_px > 0 and a_px > 0:
                if side == "BUY":
                    slip_bps = ((a_px - m_px) / m_px) * 10000.0
                    exec_pnl_div = (m_px - a_px) * paired_qty
                else:
                    slip_bps = ((m_px - a_px) / m_px) * 10000.0
                    exec_pnl_div = (a_px - m_px) * paired_qty
            else:
                slip_bps = 0.0
                exec_pnl_div = 0.0

            m_pnl = mf.get("realized_pnl", mf.get("net_pnl"))
            a_pnl = af.get("realized_pnl", af.get("net_pnl"))
            if m_pnl is not None and a_pnl is not None:
                pnl_div = float(a_pnl) - float(m_pnl)
            else:
                pnl_div = exec_pnl_div

            m_ts = _extract_ts(mf)
            a_ts = _extract_ts(af)
            latency_s = (a_ts - m_ts).total_seconds() if (m_ts is not None and a_ts is not None) else 0.0

            rec = {
                "trade_uuid": mf.get("trade_uuid") or af.get("trade_uuid") or "",
                "symbol": sym,
                "side": side,
                "match_method": match_method,
                "meridian_price": round(m_px, 4),
                "alpaca_price": round(a_px, 4),
                "paired_qty": paired_qty,
                "slippage_bps": round(slip_bps, 2),
                "abs_slippage_bps": round(abs(slip_bps), 2),
                "latency_seconds": round(latency_s, 3),
                "pnl_divergence_usd": round(pnl_div, 2),
            }
            pair_records.append(rec)
            slippages.append(slip_bps)
            abs_slippages.append(abs(slip_bps))
            latencies.append(abs(latency_s))
            total_pnl_div += pnl_div

            t_agg = by_ticker.setdefault(
                sym,
                {
                    "symbol": sym,
                    "trades": 0,
                    "slippage_bps_list": [],
                    "latency_s_list": [],
                    "pnl_divergence_usd": 0.0,
                },
            )
            t_agg["trades"] += 1
            t_agg["slippage_bps_list"].append(slip_bps)
            t_agg["latency_s_list"].append(abs(latency_s))
            t_agg["pnl_divergence_usd"] = round(t_agg["pnl_divergence_usd"] + pnl_div, 2)

        ticker_summary: Dict[str, Dict[str, Any]] = {}
        for sym, agg in by_ticker.items():
            s_list = agg["slippage_bps_list"]
            l_list = agg["latency_s_list"]
            ticker_summary[sym] = {
                "symbol": sym,
                "trades": agg["trades"],
                "mean_slippage_bps": round(sum(s_list) / len(s_list), 2),
                "max_abs_slippage_bps": round(max(abs(x) for x in s_list), 2),
                "mean_latency_seconds": round(sum(l_list) / len(l_list), 3),
                "pnl_divergence_usd": agg["pnl_divergence_usd"],
            }

        summary: Dict[str, Any] = {
            "session_date": sess_date,
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "paired_count": len(pair_records),
            "unpaired_meridian_count": len(paired_res["unpaired_meridian"]),
            "unpaired_alpaca_count": len(paired_res["unpaired_alpaca"]),
            "mean_slippage_bps": round(sum(slippages) / len(slippages), 2) if slippages else 0.0,
            "mean_abs_slippage_bps": round(sum(abs_slippages) / len(abs_slippages), 2) if abs_slippages else 0.0,
            "max_abs_slippage_bps": round(max(abs_slippages), 2) if abs_slippages else 0.0,
            "mean_latency_seconds": round(sum(latencies) / len(latencies), 3) if latencies else 0.0,
            "total_pnl_divergence_usd": round(total_pnl_div, 2),
            "by_ticker": ticker_summary,
            "pairs": pair_records,
        }

        if persist:
            self.save_daily_summary(summary, session_date=sess_date)

        return summary

    def save_daily_summary(
        self,
        summary: Dict[str, Any],
        session_date: Optional[str] = None,
    ) -> Path:
        """Atomically persist daily drift summary to `journal/drift_summaries/YYYY-MM-DD.json`."""
        sess = str(
            session_date
            or summary.get("session_date")
            or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        ).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sess):
            raise ValueError(f"Invalid session_date format: {sess!r}")

        base_dir = os.path.normpath(os.path.abspath(str(self.drift_dir)))
        if "\x00" in base_dir:
            raise ValueError(f"Invalid drift directory: {base_dir!r}")
        os.makedirs(base_dir, exist_ok=True)

        target_name = f"{sess}.json"
        target_path = os.path.normpath(os.path.abspath(os.path.join(base_dir, target_name)))
        if not target_path.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe drift summary path outside base directory: {target_path!r}")

        tmp_path = os.path.normpath(
            os.path.abspath(os.path.join(base_dir, f"{target_name}.tmp.{os.getpid()}.{threading.get_ident()}"))
        )
        if not tmp_path.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe temp drift path outside base directory: {tmp_path!r}")

        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, indent=2) + "\n")
        os.replace(tmp_path, target_path)
        return Path(target_path)
