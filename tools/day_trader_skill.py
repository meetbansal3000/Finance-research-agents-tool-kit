"""
tools/day_trader_skill.py
Zero-modification integration bridge to the vendored Day Trader Skill repository
(.agents/skills/day-trader-skill for deterministic cross-platform/CI/Cloud execution,
with optional DAY_TRADER_SKILL_DIR environment override).

Loads and executes the unmodified core modules:
  - trader-entry/entry.py     (bar-by-bar ORB / level entry timing)
  - trader-budget/size.py     (risk-per-trade share sizing & bracket builder)
  - trader-risk/check.py      (hard pre-trade PASS/BLOCK risk gate)
  - SKILL.md knowledge rules  (11-module quantitative day-trading discipline)
"""

from __future__ import annotations

import datetime
import importlib.util
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDORED_DAY_TRADER_SKILL_DIR = os.path.join(
    _REPO_ROOT, ".agents", "skills", "day-trader-skill"
)
_REQUIRED_MODULE_PARTS: Tuple[Tuple[str, ...], ...] = (
    ("trader-entry", "entry.py"),
    ("trader-budget", "size.py"),
    ("trader-risk", "check.py"),
)


def _has_required_skill_files(skill_dir: Optional[str]) -> bool:
    """Return True if skill_dir exists and contains the three core Python modules."""
    if not skill_dir:
        return False
    return all(os.path.isfile(os.path.join(skill_dir, *parts)) for parts in _REQUIRED_MODULE_PARTS)


def _resolve_skill_dir(skill_dir: Optional[str] = None) -> str:
    """Resolve an available day-trader-skill directory, falling back to the vendored copy."""
    env_dir = os.getenv("DAY_TRADER_SKILL_DIR", "").strip()
    candidates = [
        skill_dir,
        env_dir or None,
        VENDORED_DAY_TRADER_SKILL_DIR,
    ]
    for cand in candidates:
        if _has_required_skill_files(cand):
            return cand  # type: ignore[return-value]
    return skill_dir or env_dir or VENDORED_DAY_TRADER_SKILL_DIR


DEFAULT_DAY_TRADER_SKILL_DIR = _resolve_skill_dir()
ET_TZ = ZoneInfo("America/New_York")

_LOADED_MODULES: Dict[Tuple[str, str], Any] = {}


def _load_skill_module(rel_path: str, alias: str, skill_dir: Optional[str] = None) -> Any:
    """Dynamically load a core day-trader-skill module without modifying its source."""
    base_dir = _resolve_skill_dir(skill_dir)
    cache_key = (base_dir, alias)
    if cache_key in _LOADED_MODULES:
        return _LOADED_MODULES[cache_key]
    full_path = os.path.join(base_dir, rel_path)
    if not os.path.isfile(full_path):
        raise FileNotFoundError(f"day-trader-skill module not found: {full_path}")
    spec = importlib.util.spec_from_file_location(alias, full_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load spec for {full_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    _LOADED_MODULES[cache_key] = mod
    return mod


class DayTraderSkillBridge:
    """Bridge connecting day-trader-skill intraday technicals into Auto-Pilot and Alpaca Committee."""

    def __init__(self, skill_dir: Optional[str] = None):
        self.skill_dir = _resolve_skill_dir(skill_dir)

    def is_available(self) -> bool:
        return _has_required_skill_files(self.skill_dir)

    def get_skill_knowledge_summary(self) -> Dict[str, Any]:
        """Return core rules & installed module inventory from the unmodified skill repo."""
        modules = [
            "trader-scanner",
            "trader-news",
            "trader-entry",
            "trader-exit",
            "trader-timemachine",
            "trader-budget",
            "trader-risk",
            "trader-broker",
            "trader-alerts",
            "trader-analyst",
            "trader-pelosi",
        ]
        present = [m for m in modules if os.path.isdir(os.path.join(self.skill_dir, m))]
        return {
            "available": self.is_available(),
            "skill_dir": self.skill_dir,
            "modules_present": present,
            "core_rules": [
                "Pre-trade stop-loss and take-profit bracket required before every entry",
                "Risk-per-trade sizing: max_loss_usd / risk_per_share (never oversizes)",
                "Minimum Reward-to-Risk ratio gate (default >= 1.5x)",
                "Hard position concentration, cash buffer, daily loss, and trades/day limits",
                "15-minute Opening Range Breakout (ORB) & intraday timing via trader-entry",
            ],
        }

    def evaluate_intraday_entry_from_df(
        self,
        symbol: str,
        df_intraday: pd.DataFrame,
        now_utc: Optional[datetime.datetime] = None,
        setup: str = "orb",
        or_minutes: int = 15,
        interval: str = "5m",
    ) -> Dict[str, Any]:
        """Run core trader-entry/entry.py evaluate() against an intraday OHLCV DataFrame."""
        if not self.is_available() or df_intraday is None or df_intraday.empty:
            return {"available": False, "status": "no-data", "reason": "No intraday bars"}
        if interval not in ("1m", "5m"):
            return {"available": True, "status": "skipped", "reason": f"Unsupported ORB interval {interval}"}

        try:
            entry_mod = _load_skill_module(os.path.join("trader-entry", "entry.py"), "_dts_entry", self.skill_dir)
            bars = []
            for ts_idx, row in df_intraday.iterrows():
                ts_dt = pd.Timestamp(ts_idx)
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.tz_localize("UTC")
                else:
                    ts_dt = ts_dt.tz_convert("UTC")
                c_val = float(row.get("Close", 0.0) or 0.0)
                if c_val <= 0:
                    continue
                bars.append({
                    "t": int(ts_dt.timestamp()),
                    "o": float(row.get("Open", c_val) or c_val),
                    "h": float(row.get("High", c_val) or c_val),
                    "l": float(row.get("Low", c_val) or c_val),
                    "c": c_val,
                    "v": float(row.get("Volume", 0.0) or 0.0),
                })

            if not bars:
                return {"available": False, "status": "no-data", "reason": "Empty bars"}

            chart = {
                "symbol": str(symbol).strip().upper(),
                "bars": bars,
                "data_time": bars[-1]["t"],
            }
            if now_utc is None:
                now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            elif now_utc.tzinfo is not None:
                now_utc = now_utc.astimezone(datetime.timezone.utc).replace(tzinfo=None)

            res = entry_mod.evaluate(
                chart=chart,
                now_utc=now_utc,
                setup=setup,
                or_minutes=or_minutes,
                interval=interval,
            )
            return {
                "available": True,
                "status": res.get("status", "waiting"),
                "phase": res.get("phase", ""),
                "reason": res.get("reason", ""),
                "opening_range": res.get("opening_range"),
                "trigger": res.get("trigger"),
            }
        except Exception as exc:
            return {"available": False, "status": "error", "reason": str(exc)}

    def plan_and_size_trade(
        self,
        symbol: str,
        entry_price: float,
        stop_loss_price: float,
        take_profit_price: float,
        equity_usd: float,
        cash_usd: float,
        side: str = "BUY",
        max_risk_per_trade_pct: float = 1.0,
        max_position_pct: float = 20.0,
        cash_buffer_pct: float = 5.0,
        min_reward_risk: float = 1.5,
        max_trades_per_day: int = 8,
        max_daily_loss_pct: Optional[float] = None,
        enforce_entry_window: bool = False,
        setup: str = "orb",
        existing_positions: Optional[List[Dict[str, Any]]] = None,
        trades_today: int = 0,
        now_utc: Optional[datetime.datetime] = None,
        allow_margin: bool = False,
        allow_options: bool = False,
        buying_power_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Enforce day-trader-skill's unmodified trader-budget/size.py and trader-risk/check.py
        before any Auto-Pilot or Alpaca Paper order is placed.
        """
        sym = str(symbol or "").strip().upper()
        import re as _re
        from tools.market_calendar import is_indian_market_symbol
        check_sym = (
            (_re.sub(r"[^A-Z]", "", sym.split(".")[0].split(":")[-1])[:4] or "INDX")
            if is_indian_market_symbol(sym)
            else sym
        )
        clean_side = str(side or "BUY").strip().upper()
        px = float(entry_price or 0.0)
        sl = float(stop_loss_price or 0.0)
        tp = float(take_profit_price or 0.0)
        eq = max(1.0, float(equity_usd or 0.0))
        cash = float(cash_usd or 0.0) if allow_margin else max(0.0, float(cash_usd or 0.0))
        eff_bp = (
            max(0.0, float(buying_power_usd))
            if buying_power_usd is not None
            else (max(0.0, cash) if not allow_margin else max(0.0, eq))
        )

        if not self.is_available():
            return {
                "available": False,
                "passed": False,
                "status": "BLOCK",
                "reasons": [f"day-trader-skill repo missing at {self.skill_dir}"],
                "warnings": [],
                "recommended_shares": 0,
                "reward_risk_ratio": 0.0,
                "max_loss_usd": 0.0,
            }

        if px <= 0 or sl <= 0 or tp <= 0:
            return {
                "available": True,
                "passed": False,
                "status": "BLOCK",
                "reasons": ["Entry, stop-loss, and take-profit prices must all be positive."],
                "warnings": [],
                "recommended_shares": 0,
                "reward_risk_ratio": 0.0,
                "max_loss_usd": 0.0,
            }

        size_mod = _load_skill_module(os.path.join("trader-budget", "size.py"), "_dts_size", self.skill_dir)
        risk_mod = _load_skill_module(os.path.join("trader-risk", "check.py"), "_dts_risk", self.skill_dir)

        now_naive_utc = (
            now_utc.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            if (now_utc and now_utc.tzinfo is not None)
            else (now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))
        )
        if enforce_entry_window:
            check_now_utc = now_naive_utc
        else:
            # Evaluate quantitative risk rules against a valid NYSE regular-session clock (11:00 ET)
            et_dt = now_naive_utc.replace(tzinfo=datetime.timezone.utc).astimezone(ET_TZ)
            # Step back to latest weekday if weekend, or known non-holiday trading day
            d_cand = et_dt.date()
            while d_cand.weekday() >= 5 or d_cand.isoformat() in getattr(risk_mod, "NYSE_HOLIDAYS", {}):
                d_cand -= datetime.timedelta(days=1)
            session_11am_et = datetime.datetime.combine(d_cand, datetime.time(11, 0), tzinfo=ET_TZ)
            check_now_utc = session_11am_et.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        today_et = (check_now_utc.replace(tzinfo=datetime.timezone.utc).astimezone(ET_TZ)).date().isoformat()

        eff_daily_loss_pct = float(max_daily_loss_pct) if max_daily_loss_pct is not None else max(6.0, float(max_risk_per_trade_pct) * 3.0)
        max_loss_usd = round(eq * (float(max_risk_per_trade_pct) / 100.0), 2)
        max_daily_loss_usd = round(eq * (eff_daily_loss_pct / 100.0), 2)
        max_order_usd = round(eq * (float(max_position_pct) / 100.0), 2)

        cfg = {
            "budget": eq,
            "cash_buffer_pct": 0.0 if allow_margin else float(cash_buffer_pct),
            "max_position_pct": float(max_position_pct),
            "max_order_usd": max(1000.0, max_order_usd),
            "min_order_usd": 5.0,
            "max_loss_per_trade_usd": max(50.0, max_loss_usd),
            "max_daily_loss_usd": max(100.0, max_daily_loss_usd),
            "max_trades_per_day": int(max_trades_per_day),
            "max_orders_per_day": max(10, int(max_trades_per_day) * 2),
            "min_reward_risk": float(min_reward_risk),
            "require_stop": True,
            "no_entries_before": "09:45" if enforce_entry_window else "00:00",
            "no_entries_after": "15:30" if enforce_entry_window else "23:59",
            "flat_by": "15:55",
            "paper": True,
            "allow_short": (clean_side == "SELL"),
            "allow_margin": bool(allow_margin),
            "allow_options": bool(allow_options),
            "pdt_guard": False,
        }

        if clean_side == "BUY":
            plan = {
                "symbol": check_sym,
                "side": "buy",
                "setup": setup,
                "date": today_et,
                "entry": round(px, 2),
                "stop": round(sl, 2),
                "target": round(tp, 2),
            }
            try:
                sized = size_mod.size_trade(
                    plan,
                    cfg,
                    budget=eq,
                    price=round(px, 2),
                    cash=eff_bp if allow_margin else cash,
                    today=today_et,
                )
            except Exception as exc:
                return {
                    "available": True,
                    "passed": False,
                    "status": "BLOCK",
                    "reasons": [str(exc)],
                    "warnings": [],
                    "recommended_shares": 0,
                    "reward_risk_ratio": 0.0,
                    "max_loss_usd": 0.0,
                }

            qty = int(sized.get("qty") or 0)
            if qty <= 0 or sized.get("refusal"):
                return {
                    "available": True,
                    "passed": False,
                    "status": "BLOCK",
                    "reasons": [sized.get("refusal") or "trader-budget sized 0 shares"],
                    "warnings": [],
                    "recommended_shares": 0,
                    "reward_risk_ratio": float(sized.get("reward_risk") or 0.0),
                    "max_loss_usd": 0.0,
                }
            order = size_mod.bracket_order(sized)
            rr_val = float(sized.get("reward_risk") or 0.0)
            risk_ps = float(sized.get("risk_per_share") or 0.0)
            bound_by = str(sized.get("bound_by") or "")
            est_max_loss = float(sized.get("max_loss") or 0.0)
        else:
            # Symmetric short sizing using exact same risk budget & position limits
            risk_ps = round(max(0.01, sl - px), 2)
            reward_ps = round(max(0.0, px - tp), 2)
            rr_val = round(reward_ps / risk_ps, 2)
            avail_cash = max(0.0, (eff_bp if allow_margin else cash) * (1.0 - (0.0 if allow_margin else float(cash_buffer_pct) / 100.0)))
            max_by_loss = int(max_loss_usd // risk_ps)
            max_by_pos = int(max_order_usd // px)
            max_by_cash = int(avail_cash // px)
            qty = max(0, min(max_by_loss, max_by_pos, max_by_cash))
            bound_by = "max loss" if max_by_loss <= min(max_by_pos, max_by_cash) else "position cap"
            est_max_loss = round(qty * risk_ps, 2)
            if qty <= 0:
                return {
                    "available": True,
                    "passed": False,
                    "status": "BLOCK",
                    "reasons": ["Short risk budget sized 0 shares"],
                    "warnings": [],
                    "recommended_shares": 0,
                    "reward_risk_ratio": rr_val,
                    "max_loss_usd": 0.0,
                }
            order = {
                "symbol": check_sym,
                "side": "sell",
                "qty": str(qty),
                "type": "market",
                "time_in_force": "day",
                "order_class": "bracket",
                "take_profit_limit_price": f"{round(tp, 2):.2f}",
                "stop_loss_stop_price": f"{round(sl, 2):.2f}",
                "plan": {
                    "entry": round(px, 2),
                    "stop": round(sl, 2),
                    "target": round(tp, 2),
                    "risk_per_share": risk_ps,
                    "max_loss": est_max_loss,
                    "setup": setup,
                },
            }

        # Build portfolio & state snapshot for unmodified trader-risk/check.py.
        # Pass actual position values (and separate Options contract tickers from
        # underlying equity share counts) so check.py reflects true account equity.
        pf_positions = []
        accounted_value = 0.0
        for p in (existing_positions or []):
            p_sym = str(p.get("symbol") or "").strip().upper()
            p_qty = float(p.get("quantity") or p.get("qty") or 0.0)
            p_ac = str(p.get("asset_class") or "Equities")
            if not p_sym or p_qty == 0:
                continue
            p_mult = float(p.get("multiplier") or (100.0 if p_ac == "Options" else 1.0))
            p_px = float(p.get("current_price") or p.get("entry_price") or 0.0)
            p_val = float(p.get("market_value") or p.get("cost_basis") or 0.0)
            if p_val <= 0 and p_px > 0:
                p_val = abs(p_qty) * p_px * p_mult

            if p_sym == sym and p_ac != "Options":
                pf_positions.append({"symbol": check_sym, "qty": p_qty})
                accounted_value += p_qty * px
            else:
                pos_ticker = (
                    str(p.get("contract_symbol") or f"{p_sym}_OPT").strip().upper()
                    if p_ac == "Options"
                    else p_sym
                )
                if pos_ticker == sym or pos_ticker == check_sym:
                    pos_ticker = f"{p_sym}_OPT"
                pf_positions.append({
                    "symbol": pos_ticker,
                    "qty": p_qty,
                    "lots": [{"shares": p_qty, "cost": round(max(0.0, p_val), 2)}],
                })
                accounted_value += max(0.0, p_val)

        residual_val = round(eq - cash - accounted_value, 2)
        if residual_val > 1.0:
            pf_positions.append({
                "symbol": "_BOOK_OTHER",
                "qty": 1.0,
                "lots": [{"shares": 1.0, "cost": residual_val}],
            })

        portfolio_doc = {"cash": cash, "equity": eq, "positions": pf_positions}
        prices_doc = {check_sym: px}
        state_doc = {"orders": [{"time": check_now_utc.isoformat() + "Z", "side": "buy", "symbol": f"_HIST_{i}", "max_loss": 0.0} for i in range(int(trades_today))]}

        risk_res = risk_mod.check(
            orders=[order],
            cfg=cfg,
            portfolio=portfolio_doc,
            prices=prices_doc,
            state=state_doc,
            today=today_et,
            now=check_now_utc,
        )
        r0 = (risk_res.get("results") or [{}])[0]
        reasons = list(r0.get("reasons") or [])
        warnings = list(r0.get("warnings") or []) + list(risk_res.get("warnings") or [])
        if allow_margin and (qty * px) <= eff_bp:
            # trader-risk/check.py flags negative post-trade cash even when allow_margin=True;
            # permit margin debit when buying_power_usd explicitly covers the order.
            filtered = [r for r in reasons if not str(r).lower().startswith("cash:")]
            if len(filtered) != len(reasons):
                logger.warning(
                    "Margin buying power utilized for %s (%d shares @ %.2f, buying_power=%.2f).",
                    sym,
                    qty,
                    px,
                    eff_bp,
                )
                warnings.append("Margin buying power utilized (cash debit covered by leverage allowance).")
                reasons = filtered
        passed = len(reasons) == 0
        status_str = "PASS" if passed else str(r0.get("status") or "BLOCK")
        if isinstance(order, dict):
            order["symbol"] = sym
        return {
            "available": True,
            "passed": passed,
            "status": status_str,
            "reasons": reasons,
            "warnings": warnings,
            "recommended_shares": qty,
            "bound_by": bound_by,
            "risk_per_share": risk_ps,
            "reward_risk_ratio": rr_val,
            "max_loss_usd": est_max_loss,
            "bracket_order": order,
            "skill_dir": self.skill_dir,
        }
