"""
tools/paper_trading.py - Live Paper Trading Execution & Multi-Asset Portfolio Desk
Provides real-deal trade execution mirroring live market prices for:
1. Equities & ETFs (shares, bid/ask fills)
2. Options (calls, puts, multi-leg spreads with x100 multiplier)
3. Futures & Commodities (contracts, CME initial margin, notional leverage)
4. Cryptocurrencies & 24/7 Perpetuals (spot, leverage margin)
5. Fixed Income & Treasury Instruments (TLT, IEF, notes)

Maintains persistent journal/paper_portfolio.json with a default $1,000,000.00 cash balance,
live mark-to-market valuations, real-time P&L tracking, and HMAC-SHA256 provenance receipts.
"""

import os
import json
import time
import uuid
import logging
import datetime
import threading
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, Iterator, List, Optional, Tuple, Union
import yfinance as yf
from tools.file_io import FileLock
from tools.ledger import ProvenanceLedger
from tools.broker_client import ExecutionCostModel, MultiExchangeRouter
from tools.desk_config import load_desk_v2_config
from tools.fill_model import RealisticFillModel
from tools.journal_gate import JournalGate
from tools.sleeve_tracker import resolve_signal_source_and_horizon
from tools.tca_model import TCAModelV2
from tools.trading_analytics import TradingAnalytics

logger = logging.getLogger(__name__)

_PORTFOLIO_LOCKS_GUARD = threading.Lock()
_PORTFOLIO_THREAD_LOCKS: Dict[str, threading.RLock] = {}
_PORTFOLIO_LOCK_DEPTH = threading.local()
_MTM_ALLOW_NETWORK_TLS = threading.local()


def _get_portfolio_thread_lock(portfolio_file: str) -> threading.RLock:
    norm = os.path.abspath(portfolio_file)
    with _PORTFOLIO_LOCKS_GUARD:
        lock = _PORTFOLIO_THREAD_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _PORTFOLIO_THREAD_LOCKS[norm] = lock
        return lock

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PORTFOLIO_FILE = os.path.join(PROJECT_DIR, "journal", "paper_portfolio.json")
PORTFOLIO_FILE_IN = os.path.join(PROJECT_DIR, "journal", "paper_portfolio_in.json")

CURRENCY_SYMBOLS: Dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "CAD": "CA$",
    "AUD": "A$",
    "CHF": "CHF ",
    "INR": "₹"
}

def get_currency_symbol(currency: str = "USD") -> str:
    """Return the display symbol for a given currency code."""
    return CURRENCY_SYMBOLS.get((currency or "USD").strip().upper(), f"{(currency or 'USD').strip().upper()} ")

# Configurable starting capital: defaults to environment variable or $100,000.00 (USD) / ₹10,00,000.00 (INR)
DEFAULT_STARTING_CAPITAL = float(os.getenv("STARTING_CAPITAL", os.getenv("PAPER_STARTING_CAPITAL", "100000.0")))
DEFAULT_IN_STARTING_CAPITAL = float(os.getenv("IN_STARTING_CAPITAL", os.getenv("PAPER_IN_STARTING_CAPITAL", "1000000.0")))
DEFAULT_CURRENCY = os.getenv("PORTFOLIO_CURRENCY", os.getenv("CURRENCY", "USD")).strip().upper()
INITIAL_PORTFOLIO_CASH = DEFAULT_STARTING_CAPITAL


class PaperTradingEngine:
    """
    Institutional paper trading execution engine.
    Executes real-market orders against live quotes, validates cash & margin headroom,
    and updates the active portfolio book in real-time.
    Supports user-configurable starting capital and multi-currency accounting.
    """

    def __init__(
        self,
        portfolio_file: Optional[str] = None,
        ledger: Optional[ProvenanceLedger] = None,
        router: Optional[MultiExchangeRouter] = None,
        initial_capital: Optional[float] = None,
        currency: Optional[str] = None,
        max_position_size_pct: Optional[float] = None,
        enforce_journal_gate: bool = True,
        journal_csv_path: Optional[str] = None,
        real_brokerage_mode: bool = False,
        max_leverage: Optional[float] = None,
        use_tca_v2: Optional[bool] = None,
        market_region: str = "US",
    ):
        self.market_region = (market_region or "US").strip().upper()
        if self.market_region not in ("US", "IN"):
            self.market_region = "US"
        default_pf = PORTFOLIO_FILE_IN if self.market_region == "IN" else PORTFOLIO_FILE
        default_cap = DEFAULT_IN_STARTING_CAPITAL if self.market_region == "IN" else DEFAULT_STARTING_CAPITAL
        default_curr = "INR" if self.market_region == "IN" else DEFAULT_CURRENCY
        self.portfolio_file = portfolio_file or default_pf
        self.journal_csv_path = journal_csv_path
        self.ledger = ledger or ProvenanceLedger(run_id="paper_trading_in" if self.market_region == "IN" else "paper_trading")
        self.router = router or MultiExchangeRouter()
        self.initial_capital = float(initial_capital) if initial_capital is not None else default_cap
        self.currency = (currency or default_curr).strip().upper()
        self.max_position_size_pct = float(max_position_size_pct) if max_position_size_pct is not None else float(os.getenv("MAX_POSITION_SIZE_PCT", "0.20"))
        self.enforce_journal_gate = enforce_journal_gate
        self.real_brokerage_mode = bool(real_brokerage_mode)
        self.use_tca_v2 = use_tca_v2
        raw_lev = float(max_leverage) if max_leverage is not None else float(os.getenv("PAPER_MAX_LEVERAGE", "1.0"))
        self.max_leverage = max(1.0, min(4.0, raw_lev))
        self._ensure_portfolio_file()

    def _is_tca_v2_enabled(self) -> bool:
        if self.use_tca_v2 is not None:
            return bool(self.use_tca_v2)
        try:
            return bool(load_desk_v2_config().enable_tca_v2)
        except Exception:
            return True

    @contextmanager
    def _portfolio_lock(self) -> Iterator[None]:
        if "\x00" in str(self.portfolio_file):
            raise ValueError("Invalid null byte in portfolio_file path")
        abs_pf = os.path.normpath(os.path.abspath(self.portfolio_file))
        target_dir = os.path.normpath(os.path.abspath(os.path.dirname(abs_pf)))
        if not abs_pf.startswith(target_dir + os.sep):
            raise ValueError(f"Unsafe portfolio_file path: {abs_pf!r}")
        os.makedirs(target_dir, exist_ok=True)
        lock_path = os.path.normpath(os.path.abspath(f"{abs_pf}.lock"))
        if not lock_path.startswith(target_dir + os.sep):
            raise ValueError(f"Unsafe lock path: {lock_path!r}")
        t_lock = _get_portfolio_thread_lock(abs_pf)
        depths = getattr(_PORTFOLIO_LOCK_DEPTH, "depths", None)
        if depths is None:
            depths = {}
            _PORTFOLIO_LOCK_DEPTH.depths = depths

        with t_lock:
            cur_depth = int(depths.get(abs_pf, 0))
            if cur_depth == 0:
                f_lock = FileLock(lock_path, timeout=10.0)
                f_lock.acquire()
            depths[abs_pf] = cur_depth + 1
            try:
                yield
            finally:
                depths[abs_pf] = cur_depth
                if cur_depth == 0:
                    f_lock.release()

    def set_position_size_rule(self, max_pct: float) -> None:
        """Configure maximum permitted position size as a percentage of total portfolio equity."""
        self.max_position_size_pct = max(0.01, min(1.0, float(max_pct)))

    def set_leverage_rule(self, max_leverage: float) -> None:
        """Configure maximum permitted gross margin leverage multiplier (1.0x = cash only, up to 4.0x)."""
        self.max_leverage = max(1.0, min(4.0, float(max_leverage)))

    def _ensure_portfolio_file(self) -> None:
        """Initialize paper_portfolio.json if it doesn't exist."""
        abs_pf = os.path.normpath(os.path.abspath(self.portfolio_file))
        base_dir = os.path.normpath(os.path.abspath(os.path.dirname(abs_pf)))
        if not abs_pf.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe portfolio_file path: {abs_pf!r}")
        os.makedirs(base_dir, exist_ok=True)
        if not os.path.exists(abs_pf):
            sym = get_currency_symbol(self.currency)
            initial_state = {
                "initial_cash": self.initial_capital,
                "cash_balance": self.initial_capital,
                "currency": self.currency,
                "currency_symbol": sym,
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "positions": [],
                "open_orders": [],
                "closed_trades": [],
                "brokerage_events": [],
                "total_realized_pnl": 0.0,
                "total_unrealized_pnl": 0.0,
                "total_equity": self.initial_capital
            }
            with open(abs_pf, "w", encoding="utf-8") as f:
                json.dump(initial_state, f, indent=2)

    def _sync_portfolio_totals(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Recompute derived total_invested, buying power, exposure, P&L, and real-world friction metrics."""
        positions = data.get("positions", [])
        open_orders = data.setdefault("open_orders", [])
        data.setdefault("brokerage_events", [])
        closed_trades = data.get("closed_trades", [])
        cash = float(data.get("cash_balance", self.initial_capital) or 0.0)
        initial_cash = float(data.get("initial_cash", self.initial_capital) or self.initial_capital)

        total_invested = round(sum(float(p.get("cost_basis", 0.0) or 0.0) for p in positions), 2)
        total_open_val = round(sum(
            (
                float(p.get("cost_basis", 0.0) or 0.0) + float(p.get("unrealized_pnl", 0.0) or 0.0)
                if (
                    str(p.get("side", "BUY")).upper() == "SELL"
                    and str(p.get("asset_class", "Equities")) != "Futures"
                )
                else float(p.get("market_value", p.get("cost_basis", 0.0)) or 0.0)
            )
            for p in positions
        ), 2)
        total_unreal = round(sum(float(p.get("unrealized_pnl", 0.0) or 0.0) for p in positions), 2)
        total_real = round(sum(float(ct.get("realized_pnl", 0.0) or 0.0) for ct in closed_trades), 2)
        reserved_cash = round(sum(float(o.get("estimated_cost", 0.0) or 0.0) for o in open_orders), 2)
        total_eq = round(cash + total_open_val, 2)
        if self.max_leverage > 1.0:
            buying_power = round(max(0.0, (total_eq * self.max_leverage) - total_open_val - reserved_cash), 2)
        else:
            buying_power = round(max(0.0, cash - reserved_cash), 2)
        net_ret_usd = round(total_eq - initial_cash, 2)
        ret_pct = round((net_ret_usd / initial_cash) * 100.0, 2) if initial_cash > 0 else 0.0

        # Real-world cumulative friction & carry accounting
        entry_tca_open = sum(
            float((p.get("tca") or {}).get("total_friction_usd", 0.0) or 0.0)
            for p in positions
            if p.get("entry_tca_applied", True)
        )
        tca_closed = sum(
            float(ct.get("entry_tca_friction_usd", (ct.get("entry_tca") or {}).get("total_friction_usd", 0.0)) or 0.0)
            + float(ct.get("exit_tca_friction_usd", 0.0) or 0.0)
            for ct in closed_trades
        )
        borrow_open = sum(float(p.get("accumulated_borrow_fees", 0.0) or 0.0) for p in positions)
        borrow_closed = sum(float(ct.get("accumulated_borrow_fees", 0.0) or 0.0) for ct in closed_trades)
        div_open = sum(float(p.get("accumulated_dividends", 0.0) or 0.0) for p in positions)
        div_closed = sum(float(ct.get("accumulated_dividends", 0.0) or 0.0) for ct in closed_trades)

        gross_exp = round(sum(
            abs(float(p.get("current_price", p.get("entry_price", 0.0)) or 0.0)
                * float(p.get("quantity", 0.0) or 0.0)
                * float(p.get("multiplier", 1.0) or 1.0))
            for p in positions
        ), 2)
        net_exp = round(sum(
            (1.0 if str(p.get("side", "BUY")).upper() == "BUY" else -1.0)
            * float(p.get("current_price", p.get("entry_price", 0.0)) or 0.0)
            * float(p.get("quantity", 0.0) or 0.0)
            * float(p.get("multiplier", 1.0) or 1.0)
            for p in positions
        ), 2)

        data["total_invested"] = total_invested
        data["total_open_value"] = total_open_val
        data["total_unrealized_pnl"] = total_unreal
        data["total_realized_pnl"] = total_real
        data["total_equity"] = total_eq
        data["net_return_dollar"] = net_ret_usd
        data["portfolio_return_pct"] = ret_pct
        data["reserved_cash"] = reserved_cash
        data["buying_power"] = buying_power
        data["open_orders_count"] = len(open_orders)
        data["total_tca_paid_usd"] = round(entry_tca_open + tca_closed, 2)
        data["total_borrow_fees_usd"] = round(borrow_open + borrow_closed, 2)
        data["total_dividends_net_usd"] = round(div_open + div_closed, 2)
        data["gross_exposure"] = gross_exp
        data["net_exposure"] = net_exp
        data["leverage_ratio"] = round(gross_exp / total_eq, 2) if total_eq > 0 else 0.0
        data["max_leverage"] = round(self.max_leverage, 2)
        data["margin_used"] = round(max(0.0, -cash), 2)
        return data

    def load_portfolio(self) -> Dict[str, Any]:
        """Load portfolio state from disk under portfolio lock without ever auto-resetting."""
        with self._portfolio_lock():
            self._ensure_portfolio_file()
            abs_pf = os.path.normpath(os.path.abspath(self.portfolio_file))
            base_dir = os.path.normpath(os.path.abspath(os.path.dirname(abs_pf)))
            if not abs_pf.startswith(base_dir + os.sep):
                raise ValueError(f"Unsafe portfolio_file path: {abs_pf!r}")

            last_exc: Optional[Exception] = None
            for attempt in range(4):
                try:
                    with open(abs_pf, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        raise ValueError(f"Portfolio JSON root must be an object, got {type(data).__name__}")
                    if "currency" not in data:
                        data["currency"] = self.currency
                    if "currency_symbol" not in data:
                        data["currency_symbol"] = get_currency_symbol(data["currency"])
                    return self._sync_portfolio_totals(data)
                except Exception as exc:
                    last_exc = exc
                    if attempt < 3:
                        time.sleep(0.03 * (attempt + 1))

            # Never reset automatically: preserve the file on disk, snapshot a forensic copy, and ping Telegram.
            backup_path = self._backup_portfolio_snapshot(abs_pf, tag="corrupt")
            err_msg = (
                f"Portfolio load failed for {os.path.basename(abs_pf)} ({type(last_exc).__name__}: {last_exc}). "
                "Automatic reset is disabled; existing portfolio file was preserved untouched."
            )
            logger.error("%s Backup: %s", err_msg, backup_path or "none")
            from tools.alert_dispatcher import dispatch_system_issue_alert
            dispatch_system_issue_alert(
                alert_type="PORTFOLIO_LOAD_ERROR",
                severity="CRITICAL",
                message=err_msg,
                symbol="PORTFOLIO",
                metrics={"backup_path": backup_path or "N/A"},
            )
            try:
                from tools.antigravity_autofix import dispatch_issue_to_antigravity
                import traceback
                dispatch_issue_to_antigravity(
                    alert_type="PORTFOLIO_LOAD_ERROR",
                    step_name="PaperTradingEngine.load_portfolio",
                    message=err_msg,
                    symbol="PORTFOLIO",
                    traceback_text="".join(traceback.format_exception(type(last_exc), last_exc, last_exc.__traceback__)) if last_exc else "",
                    metrics={"backup_path": backup_path or "N/A"},
                )
            except Exception as agy_exc:
                logger.warning("Antigravity escalation skipped: %s", agy_exc)
            raise RuntimeError(err_msg) from last_exc

    @staticmethod
    def _backup_portfolio_snapshot(abs_pf: str, tag: str = "backup") -> Optional[str]:
        """Save a timestamped copy of an existing portfolio file without altering the original."""
        try:
            if not os.path.isfile(abs_pf) or os.path.getsize(abs_pf) <= 0:
                return None
            target_dir = os.path.normpath(os.path.abspath(os.path.dirname(abs_pf)))
            ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bak_name = f"{os.path.basename(abs_pf)}.{tag}.{ts}.bak"
            bak_path = os.path.normpath(os.path.abspath(os.path.join(target_dir, bak_name)))
            if not bak_path.startswith(target_dir + os.sep):
                return None
            with open(abs_pf, "rb") as src, open(bak_path, "wb") as dst:
                dst.write(src.read())
            return bak_path
        except Exception as exc:
            logger.warning("Failed to write portfolio snapshot (%s): %s", tag, exc)
            return None

    def save_portfolio(self, data: Dict[str, Any]) -> None:
        """Persist portfolio state to disk atomically with Windows-safe retry backoff."""
        with self._portfolio_lock():
            data["last_updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            abs_pf = os.path.normpath(os.path.abspath(self.portfolio_file))
            target_dir = os.path.normpath(os.path.abspath(os.path.dirname(abs_pf)))
            if not abs_pf.startswith(target_dir + os.sep):
                raise ValueError(f"Unsafe portfolio_file path: {abs_pf!r}")
            os.makedirs(target_dir, exist_ok=True)
            pf_name = os.path.basename(abs_pf)
            tmp_path = os.path.normpath(
                os.path.abspath(
                    os.path.join(target_dir, f"{pf_name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}")
                )
            )
            if not tmp_path.startswith(target_dir + os.sep):
                raise ValueError(f"Unsafe temp portfolio path: {tmp_path!r}")
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                last_err: Optional[Exception] = None
                for attempt in range(8):
                    try:
                        os.replace(tmp_path, abs_pf)
                        return
                    except (PermissionError, OSError) as exc:
                        last_err = exc
                        if attempt < 7:
                            time.sleep(min(0.12, 0.02 * (attempt + 1)))
                if last_err is not None:
                    raise last_err
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

    @staticmethod
    def _build_dedup_key(asset_class: str, symbol: str, contract_symbol: Optional[str] = None) -> Tuple[str, ...]:
        ac = (asset_class or "Equities").strip().capitalize()
        sym = (symbol or "").strip().upper()
        c_sym = (contract_symbol or "").strip().upper()
        if ac == "Options" and c_sym:
            return (ac, sym, c_sym)
        return (ac, sym)

    @staticmethod
    def _scale_tca_for_multiplier(tca: Dict[str, Any], mult: float) -> Dict[str, Any]:
        """Scale per-share spread/slippage TCA fields by contract multiplier for Options."""
        if not tca or abs(float(mult or 1.0) - 1.0) < 1e-9:
            return tca
        m = float(mult)
        scaled = dict(tca)
        comm_fees = round(float(scaled.get("commission_and_clearing_fees_usd", 0.0) or 0.0), 2)
        spread_usd = round(float(scaled.get("half_spread_cost_usd", 0.0) or 0.0) * m, 2)
        slip_usd = round(float(scaled.get("market_impact_slippage_usd", 0.0) or 0.0) * m, 2)
        notional_usd = round(float(scaled.get("notional_usd", 0.0) or 0.0) * m, 2)
        total_fric = round(comm_fees + spread_usd + slip_usd, 2)
        scaled["half_spread_cost_usd"] = spread_usd
        scaled["market_impact_slippage_usd"] = slip_usd
        scaled["notional_usd"] = notional_usd
        scaled["total_friction_usd"] = total_fric
        if notional_usd > 0:
            scaled["friction_basis_points"] = round((total_fric / notional_usd) * 10000.0, 2)
        return scaled

    @classmethod
    def _has_duplicate_active_symbol(
        cls,
        data: Dict[str, Any],
        *,
        asset_class: str,
        symbol: str,
        contract_symbol: Optional[str] = None,
        exclude_order_id: Optional[str] = None,
    ) -> bool:
        target_key = cls._build_dedup_key(asset_class, symbol, contract_symbol)
        excl_oid = str(exclude_order_id).strip() if exclude_order_id else ""
        for existing in list(data.get("positions", [])) + list(data.get("open_orders", [])):
            if excl_oid and str(existing.get("order_id") or "").strip() == excl_oid and "position_id" not in existing:
                continue
            if excl_oid and str(existing.get("order_id") or "").strip() == excl_oid and existing in (data.get("open_orders") or []):
                continue
            ex_key = cls._build_dedup_key(
                existing.get("asset_class", "Equities"),
                existing.get("symbol", ""),
                existing.get("contract_symbol"),
            )
            if ex_key == target_key:
                return True
        return False

    @staticmethod
    def _next_sequence_num(data: Dict[str, Any]) -> int:
        used_ids = {
            str(item.get(k) or "")
            for item in (list(data.get("positions", [])) + list(data.get("closed_trades", [])) + list(data.get("open_orders", [])))
            for k in ("position_id", "order_id")
            if item.get(k)
        }
        seq = len(data.get("positions", [])) + len(data.get("closed_trades", [])) + len(data.get("open_orders", [])) + 1
        while f"POS_{seq:04d}" in used_ids or f"ORD_{seq:04d}" in used_ids:
            seq += 1
        return seq

    def execute_trade(
        self,
        symbol: str,
        asset_class: str,
        side: str,
        quantity: float,
        price: float,
        strategy_type: str = "Standard",
        multiplier: float = 1.0,
        margin_per_unit: float = 0.0,
        legs: Optional[List[Dict[str, Any]]] = None,
        notes: str = "",
        routing_venue: str = "SMART",
        execution_mode: Optional[str] = None,
        order_type: str = "market",
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
        maintenance_margin_per_unit: Optional[float] = None,
        quote_timestamp: Optional[Union[float, int, str, datetime.datetime]] = None,
        max_quote_age_seconds: float = 900.0,
        enforce_market_hours: bool = False,
        queue_if_closed: Optional[bool] = None,
        queue_unfilled_limit: Optional[bool] = None,
        current_time: Optional[datetime.datetime] = None,
        average_daily_volume: Optional[float] = None,
        max_volume_share: float = 0.10,
        apply_tca_to_cost_basis: Optional[bool] = None,
        thesis: Optional[str] = None,
        invalidation_condition: Optional[str] = None,
        review_date: Optional[Union[str, datetime.date, datetime.datetime]] = None,
        max_position_size_pct: Optional[float] = None,
        enforce_journal_gate: Optional[bool] = None,
        contract_symbol: Optional[str] = None,
        option_meta: Optional[Dict[str, Any]] = None,
        recent_1m_volume: Optional[float] = None,
        live_bid: Optional[float] = None,
        live_ask: Optional[float] = None,
        intraday_change_pct: Optional[float] = None,
        is_htb: bool = False,
        reference_price: Optional[float] = None,
        enforce_quote_staleness: Optional[bool] = None,
        allow_duplicate_symbol: bool = False,
        trade_uuid: Optional[str] = None,
        signal_source: Optional[str] = None,
        horizon: Optional[str] = None,
        exclude_order_id: Optional[str] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Execute an order mirroring real live market conditions:
        - Mandatory Journal Gate: requires thesis, invalidation condition, size under limit, and review date.
        - Market hours gate: rejects if enforce_market_hours=True, or queues PENDING_OPEN in real_brokerage_mode.
        - Limit/Stop orders: fill on crossing, or queue as WORKING in open_orders when real_brokerage_mode=True.
        - Partial fills when order size exceeds max_volume_share of average volume.
        - Deducts Bid/Ask spread, slippage & clearing fees into cost_basis when apply_tca_to_cost_basis=True.
        - Records optional stop_loss_price / take_profit_price brackets & maintenance margin thresholds.
        """
        sym = (symbol or "").strip().upper()
        clean_side = (side or "BUY").strip().upper()
        clean_asset = (asset_class or "Equities").strip().capitalize()
        qty = float(quantity)
        px = float(price)
        mult = float(multiplier)
        active_mode = execution_mode or self.router.active_mode
        eff_queue_closed = self.real_brokerage_mode if queue_if_closed is None else bool(queue_if_closed)
        eff_queue_limit = self.real_brokerage_mode if queue_unfilled_limit is None else bool(queue_unfilled_limit)
        eff_apply_tca = self.real_brokerage_mode if apply_tca_to_cost_basis is None else bool(apply_tca_to_cost_basis)

        if not sym:
            return False, "Error: Ticker or symbol is required for execution.", {}
        if qty <= 0:
            return False, "Error: Trade quantity must be greater than zero.", {}
        if px <= 0:
            return False, "Error: Execution price must be greater than zero.", {}

        # 1. Market Hours Verification (Equities & Options queue PENDING_OPEN off-hours in real_brokerage_mode)
        market_open_now = True
        market_closed_msg = ""
        if enforce_market_hours or (eff_queue_closed and clean_asset in ("Equities", "Etfs", "Options", "Bonds")):
            market_open_now, market_closed_msg = RealisticFillModel.check_market_hours(
                asset_class=clean_asset,
                current_time=current_time,
                market_region=self.market_region,
                symbol=sym,
            )
            if enforce_market_hours and not market_open_now:
                return False, market_closed_msg, {
                    "status": "REJECTED_MARKET_CLOSED",
                    "reason": market_closed_msg,
                    "symbol": sym,
                    "asset_class": clean_asset
                }

        # 2. Quote Freshness & Tick Sanity Verification
        cfg_v2 = load_desk_v2_config()
        if quote_timestamp is not None:
            eff_max_age = (
                min(float(max_quote_age_seconds), float(cfg_v2.max_quote_age_seconds))
                if enforce_quote_staleness
                else float(max_quote_age_seconds)
            )
            quote_ok, quote_age, quote_msg = RealisticFillModel.check_quote_freshness(
                quote_timestamp=quote_timestamp,
                max_age_seconds=eff_max_age,
                current_time=current_time,
            )
            if not quote_ok:
                return False, quote_msg, {
                    "status": "REJECTED_STALE_QUOTE",
                    "reason": quote_msg,
                    "quote_age_seconds": quote_age,
                    "max_allowed_age_seconds": eff_max_age,
                    "symbol": sym,
                }
        elif enforce_quote_staleness and market_open_now and clean_asset in ("Equities", "Etfs", "Options", "Bonds"):
            return False, "Quote Stale: Missing quote timestamp during regular market hours.", {
                "status": "REJECTED_STALE_QUOTE",
                "reason": "MISSING_QUOTE_TIMESTAMP",
                "symbol": sym,
            }

        if reference_price is not None and float(reference_price) > 0:
            tick_ok, jump_pct, tick_msg = RealisticFillModel.check_tick_sanity(
                candidate_price=px,
                reference_price=float(reference_price),
                max_jump_pct=float(cfg_v2.max_tick_jump_pct),
            )
            if not tick_ok:
                return False, tick_msg, {
                    "status": "REJECTED_ABNORMAL_TICK",
                    "reason": tick_msg,
                    "jump_pct": round(jump_pct * 100.0, 2),
                    "symbol": sym,
                }

        # 3. Volume and Partial Fill Check
        fill_qty, unfilled_qty, is_partial, vol_msg = RealisticFillModel.calculate_volume_fill(
            order_quantity=qty,
            average_daily_volume=average_daily_volume,
            max_volume_share=max_volume_share
        )
        if fill_qty <= 0:
            return False, "Order rejected: zero executable liquidity.", {
                "status": "REJECTED_ZERO_LIQUIDITY",
                "symbol": sym
            }

        # 4. Limit / Stop Order Crossing Validation
        clean_type = (order_type or "market").strip().lower()
        eff_limit_px = limit_price if limit_price is not None else px
        eff_stop_px = stop_price if stop_price is not None else (limit_price if clean_type == "stop" else None)
        needs_working_queue = False
        working_reason = ""
        if clean_type == "limit":
            cross_ok, cross_msg = RealisticFillModel.evaluate_limit_crossing(
                side=clean_side,
                limit_price=eff_limit_px,
                market_price=px
            )
            if not cross_ok:
                if eff_queue_limit:
                    needs_working_queue = True
                    working_reason = cross_msg
                else:
                    return False, cross_msg, {
                        "status": "UNFILLED",
                        "reason": "PRICE_DID_NOT_CROSS",
                        "order_type": "LIMIT",
                        "limit_price": eff_limit_px,
                        "market_price": px,
                        "side": clean_side,
                        "symbol": sym
                    }
        elif clean_type == "stop":
            if eff_stop_px is None or float(eff_stop_px) <= 0:
                return False, "Error: Stop price must be positive for stop orders.", {}
            cross_ok, cross_msg = RealisticFillModel.evaluate_stop_crossing(
                side=clean_side,
                stop_price=float(eff_stop_px),
                market_price=px
            )
            if not cross_ok:
                if eff_queue_limit:
                    needs_working_queue = True
                    working_reason = cross_msg
                else:
                    return False, cross_msg, {
                        "status": "UNFILLED",
                        "reason": "STOP_NOT_TRIGGERED",
                        "order_type": "STOP",
                        "stop_price": float(eff_stop_px),
                        "market_price": px,
                        "side": clean_side,
                        "symbol": sym
                    }

        # 5. Compute Institutional Pre-Trade TCA metrics
        adv = average_daily_volume if (average_daily_volume and average_daily_volume > 0) else 500000.0
        is_intraday_order = str(horizon or "").strip().lower() == "intraday" or "intraday" in str(strategy_type or "").lower()
        if self._is_tca_v2_enabled():
            tca = TCAModelV2.calculate_execution_costs(
                asset_class=clean_asset,
                side=clean_side,
                quantity=fill_qty,
                price=px,
                average_daily_volume=adv,
                recent_1m_volume=recent_1m_volume,
                live_bid=live_bid,
                live_ask=live_ask,
                intraday_change_pct=intraday_change_pct,
                is_htb=is_htb,
                config=cfg_v2,
                market_region=self.market_region,
                symbol=sym,
                is_intraday=is_intraday_order,
            )
        else:
            tca = ExecutionCostModel.calculate_execution_costs(
                asset_class=clean_asset,
                side=clean_side,
                quantity=fill_qty,
                price=px,
                average_daily_volume=adv,
                market_region=self.market_region,
                symbol=sym,
                is_intraday=is_intraday_order,
            )
        effective_px = tca["effective_price"]

        # Ensure limit order does not execute worse than limit price
        limit_clamped = False
        if clean_type == "limit":
            if clean_side == "BUY" and effective_px > eff_limit_px:
                effective_px = eff_limit_px
                tca["effective_price"] = effective_px
                limit_clamped = True
            elif clean_side == "SELL" and effective_px < eff_limit_px:
                effective_px = eff_limit_px
                tca["effective_price"] = effective_px
                limit_clamped = True

        with self._portfolio_lock():
            data = self.load_portfolio()
            if not allow_duplicate_symbol and self._has_duplicate_active_symbol(
                data,
                asset_class=clean_asset,
                symbol=sym,
                contract_symbol=contract_symbol,
                exclude_order_id=exclude_order_id,
            ):
                return False, f"Duplicate signal blocked: {sym} already has an active position or open order.", {
                    "status": "REJECTED_DUPLICATE_SYMBOL",
                    "reason": "DUPLICATE_SYMBOL",
                    "symbol": sym,
                    "asset_class": clean_asset,
                }

            curr_code = data.get("currency", self.currency)
            curr_sym = data.get("currency_symbol", get_currency_symbol(curr_code))
            cash = float(data.get("cash_balance", self.initial_capital))
            buying_power = float(data.get("buying_power", cash))
            if exclude_order_id:
                excl_oid = str(exclude_order_id).strip()
                excl_orders = [
                    o for o in data.get("open_orders", [])
                    if str(o.get("order_id") or "").strip() == excl_oid
                ]
                if excl_orders:
                    excl_reserved = round(sum(float(o.get("estimated_cost", 0.0) or 0.0) for o in excl_orders), 2)
                    total_reserved = round(sum(float(o.get("estimated_cost", 0.0) or 0.0) for o in data.get("open_orders", [])), 2)
                    rem_reserved = round(max(0.0, total_reserved - excl_reserved), 2)
                    if self.max_leverage > 1.0:
                        tot_eq_bp = float(data.get("total_equity", cash))
                        tot_open_bp = float(data.get("total_open_value", 0.0))
                        buying_power = round(max(0.0, (tot_eq_bp * self.max_leverage) - tot_open_bp - rem_reserved), 2)
                    else:
                        buying_power = round(max(0.0, cash - rem_reserved), 2)

            # Determine capital commitment / margin
            price_for_cost = effective_px if eff_apply_tca else px
            fee_for_cost = tca.get("commission_and_clearing_fees_usd", 0.0) if eff_apply_tca else 0.0

            fee_sign = -1.0 if clean_side == "SELL" else 1.0
            if clean_asset == "Options":
                mult = 100.0 if mult == 1.0 else mult
                if eff_apply_tca:
                    tca = self._scale_tca_for_multiplier(tca, mult)
                if eff_apply_tca and not limit_clamped:
                    cost = round(fill_qty * px * mult + fee_sign * float(tca.get("total_friction_usd", 0.0) or 0.0), 2)
                else:
                    cost = round(fill_qty * price_for_cost * mult + fee_sign * fee_for_cost, 2)
                    if eff_apply_tca and limit_clamped:
                        tca["total_friction_usd"] = round(abs(cost - fill_qty * px * mult), 2)
            elif clean_asset == "Futures":
                # For futures, margin_per_unit is the exchange initial margin
                margin_unit = margin_per_unit if margin_per_unit > 0 else (price_for_cost * mult * 0.10)
                cost = round(fill_qty * margin_unit + fee_for_cost, 2)
            elif clean_asset == "Crypto":
                margin_rate = 0.10 if margin_per_unit > 0 else 1.0
                cost = round(fill_qty * price_for_cost * margin_rate + fee_for_cost, 2)
            else:
                # Equities / ETFs / Bonds
                if eff_apply_tca and not limit_clamped:
                    cost = round(fill_qty * px * mult + fee_sign * float(tca.get("total_friction_usd", 0.0) or 0.0), 2)
                else:
                    cost = round(fill_qty * price_for_cost * mult + fee_sign * fee_for_cost, 2)
                    if eff_apply_tca and limit_clamped:
                        tca["total_friction_usd"] = round(abs(cost - fill_qty * px * mult), 2)

            # 6. Mandatory Journal Gate Verification
            gate_active = self.enforce_journal_gate if enforce_journal_gate is None else enforce_journal_gate
            gate_data = {"gate": "BYPASSED"}
            thesis_val = thesis if thesis is not None else f"Algorithmic execution for {sym} {clean_side} via {routing_venue} under {strategy_type}"
            invalidation_val = invalidation_condition if invalidation_condition is not None else f"Trailing stop-loss breach > 10% or operational thesis divergence on {sym}"
            ref_today = (
                current_time.astimezone(datetime.timezone.utc).date()
                if (current_time is not None and current_time.tzinfo is not None)
                else (current_time.date() if current_time is not None else datetime.date.today())
            )
            review_val = review_date if review_date is not None else (ref_today + datetime.timedelta(days=90)).isoformat()

            if gate_active:
                tot_eq = float(data.get("total_equity", self.initial_capital))
                rule_pct = max_position_size_pct if max_position_size_pct is not None else self.max_position_size_pct
                gate_ok, gate_msg, gate_data = JournalGate.validate_trade(
                    thesis=thesis_val,
                    invalidation_condition=invalidation_val,
                    order_cost=cost,
                    total_equity=tot_eq,
                    review_date=review_val,
                    max_position_size_pct=rule_pct,
                    currency=curr_code,
                    currency_symbol=curr_sym,
                    as_of=current_time,
                )
                if not gate_ok:
                    return False, gate_msg, gate_data

            # Check buying power (cash or margin buying power minus reserved cash in working/pending orders)
            if clean_side == "BUY":
                if cost > buying_power:
                    bp_label = "margin buying power" if self.max_leverage > 1.0 else "available cash"
                    return (
                        False,
                        f"Insufficient Cash: Order requires {curr_sym}{cost:,.2f} {curr_code}, but {bp_label} is {curr_sym}{buying_power:,.2f} {curr_code}.",
                        {}
                    )
            else:
                if cost > buying_power:
                    return (
                        False,
                        f"Insufficient Margin: Short position requires {curr_sym}{cost:,.2f} {curr_code} margin buffer (buying power: {curr_sym}{buying_power:,.2f}).",
                        {}
                    )

            tx_uuid = str(trade_uuid or uuid.uuid4())
            seq_num = self._next_sequence_num(data)
            resolved_src, resolved_hz = resolve_signal_source_and_horizon(
                strategy_type=strategy_type,
                signal_source=signal_source,
                horizon=horizon,
            )

            # If US market is closed for Equities/Options OR Limit/Stop hasn't crossed -> queue into open_orders
            if (not market_open_now and eff_queue_closed) or needs_working_queue:
                q_status = "PENDING_OPEN" if not market_open_now else "WORKING"
                ord_id = f"ORD_{seq_num:04d}"
                submitted_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
                queued_order = {
                    "order_id": ord_id,
                    "position_id": ord_id,
                    "trade_uuid": tx_uuid,
                    "status": q_status,
                    "symbol": sym,
                    "asset_class": clean_asset,
                    "strategy_type": strategy_type,
                    "signal_source": resolved_src,
                    "horizon": resolved_hz,
                    "side": clean_side,
                    "order_type": clean_type.upper(),
                    "quantity": qty,
                    "submitted_price": px,
                    "entry_price": px,
                    "effective_entry_price": effective_px,
                    "limit_price": float(eff_limit_px) if clean_type == "limit" else None,
                    "stop_price": float(eff_stop_px) if clean_type == "stop" and eff_stop_px else None,
                    "stop_loss_price": float(stop_loss_price) if stop_loss_price else None,
                    "take_profit_price": float(take_profit_price) if take_profit_price else None,
                    "multiplier": mult,
                    "margin_per_unit": float(margin_per_unit or 0.0),
                    "maintenance_margin_per_unit": float(maintenance_margin_per_unit or 0.0),
                    "average_daily_volume": average_daily_volume,
                    "estimated_cost": cost,
                    "cost_basis": cost,
                    "routing_venue": routing_venue,
                    "execution_mode": active_mode,
                    "thesis": thesis_val,
                    "invalidation_condition": invalidation_val,
                    "review_date": str(review_val),
                    "contract_symbol": contract_symbol or "",
                    "option_meta": option_meta or {},
                    "notes": notes or working_reason or market_closed_msg,
                    "submitted_at": submitted_ts,
                }
                data.setdefault("open_orders", []).append(queued_order)
                data.setdefault("brokerage_events", []).append({
                    "event": q_status,
                    "order_id": ord_id,
                    "trade_uuid": tx_uuid,
                    "symbol": sym,
                    "detail": working_reason or market_closed_msg,
                    "timestamp": submitted_ts,
                })
                self._sync_portfolio_totals(data)
                self.save_portfolio(data)
                why_lbl = "US Market Closed — queued for next open" if q_status == "PENDING_OPEN" else f"Working {clean_type.upper()} waiting for trigger"
                msg = (
                    f"🕒 {q_status} [{ord_id}]: {clean_side} {qty:,.2f} {sym} ({clean_type.upper()}) "
                    f"@ {curr_sym}{(eff_stop_px if clean_type == 'stop' else eff_limit_px):,.2f} — {why_lbl}."
                )
                return True, msg, queued_order

            new_cash = round(cash - cost, 2)

            # Create unique position & order identifiers (preserving POS_/ORD_ while attaching UUID4)
            pos_id = f"POS_{seq_num:04d}"
            ord_id = f"ORD_{seq_num:04d}"
            close_dt = current_time or datetime.datetime.now(datetime.timezone.utc)
            if close_dt.tzinfo is None:
                close_dt = close_dt.replace(tzinfo=datetime.timezone.utc)
            else:
                close_dt = close_dt.astimezone(datetime.timezone.utc)
            timestamp = close_dt.isoformat()

            # Sign order in Provenance Ledger
            ledger_id = self.ledger.record(
                tool="LivePaperTradingExecution",
                inputs={
                    "order_id": ord_id,
                    "position_id": pos_id,
                    "trade_uuid": tx_uuid,
                    "symbol": sym,
                    "asset_class": clean_asset,
                    "strategy": strategy_type,
                    "side": clean_side,
                    "order_type": clean_type.upper(),
                    "quantity": fill_qty,
                    "requested_quantity": qty,
                    "unfilled_quantity": unfilled_qty,
                    "is_partial": is_partial,
                    "execution_price": px,
                    "effective_price": effective_px,
                    "routing_venue": routing_venue,
                    "execution_mode": active_mode,
                    "multiplier": mult,
                    "cost_basis": cost,
                    "tca_friction_usd": tca.get("total_friction_usd", 0.0),
                    "thesis": thesis_val,
                    "invalidation_condition": invalidation_val,
                    "review_date": str(review_val),
                    "position_size_pct": gate_data.get("position_size_pct", 0.0),
                    "max_position_size_pct": gate_data.get("max_position_size_pct", self.max_position_size_pct)
                },
                output={
                    "status": "PARTIALLY_FILLED" if is_partial else "FILLED",
                    "fill_timestamp": timestamp,
                    "remaining_cash": new_cash
                },
                source="Live Paper Trading Execution Desk"
            )

            position = {
                "position_id": pos_id,
                "order_id": ord_id,
                "trade_uuid": tx_uuid,
                "symbol": sym,
                "asset_class": clean_asset,
                "strategy_type": strategy_type,
                "signal_source": resolved_src,
                "horizon": resolved_hz,
                "side": clean_side,
                "order_type": clean_type.upper(),
                "quantity": fill_qty,
                "requested_quantity": qty,
                "unfilled_quantity": unfilled_qty,
                "is_partial": is_partial,
                "entry_price": effective_px if eff_apply_tca else px,
                "benchmark_entry_price": px,
                "effective_entry_price": effective_px,
                "current_price": px,
                "last_quote_at": timestamp,
                "multiplier": mult,
                "margin_committed": cost if clean_asset == "Futures" else 0.0,
                "maintenance_margin": round(fill_qty * float(maintenance_margin_per_unit), 2) if (clean_asset == "Futures" and maintenance_margin_per_unit and maintenance_margin_per_unit > 0) else (round(cost * 0.60, 2) if clean_asset == "Futures" else 0.0),
                "cost_basis": cost,
                "market_value": cost,
                "unrealized_pnl": 0.0,
                "unrealized_pnl_pct": 0.0,
                "stop_loss_price": float(stop_loss_price) if stop_loss_price else None,
                "take_profit_price": float(take_profit_price) if take_profit_price else None,
                "average_daily_volume": adv,
                "routing_venue": routing_venue,
                "execution_mode": active_mode,
                "tca": tca if eff_apply_tca else {**tca, "applied_to_cost_basis": False},
                "entry_tca_applied": bool(eff_apply_tca),
                "opened_at": timestamp,
                "last_borrow_date": timestamp[:10],
                "accumulated_borrow_fees": 0.0,
                "accumulated_dividends": 0.0,
                "applied_corporate_actions": [],
                "legs": legs or [],
                "contract_symbol": contract_symbol or "",
                "option_meta": option_meta or {},
                "notes": notes,
                "ledger_id": ledger_id,
                "thesis": thesis_val,
                "invalidation_condition": invalidation_val,
                "review_date": str(review_val),
                "journal_gate": gate_data
            }

            data["cash_balance"] = new_cash
            data["positions"].append(position)
            self._sync_portfolio_totals(data)
            self.save_portfolio(data)

            # Append to journal CSV if gate is active
            if gate_active:
                csv_kwargs = {"journal_csv_path": self.journal_csv_path} if self.journal_csv_path else {}
                JournalGate.append_journal_record(
                    order_id=ord_id,
                    symbol=sym,
                    side=clean_side,
                    entry_price=effective_px,
                    quantity=fill_qty,
                    thesis=thesis_val,
                    invalidation_condition=invalidation_val,
                    review_date=str(review_val),
                    as_of=current_time,
                    **csv_kwargs
                )

            # Update valuation cleanly at fill price without triggering remote yfinance lifecycle delays mid-fill
            pos_q_key = pos_id if clean_asset == "Options" else sym
            self.mark_to_market(quotes={pos_q_key: px}, current_time=current_time, run_lifecycle=False)

            status_tag = "ORDER PARTIALLY FILLED" if is_partial else "ORDER FILLED"
            msg = (
                f"✅ {status_tag} [{ord_id} via {routing_venue}]: {clean_side} {fill_qty:,.2f} {sym} @ {curr_sym}{effective_px:,.4f} "
                f"({curr_sym}{cost:,.2f} Total {curr_code} | TCA Friction: {curr_sym}{tca['total_friction_usd']:,.2f}) | Ledger: {ledger_id}"
            )
            if is_partial:
                msg += f" | {unfilled_qty:,.2f} remaining unfilled"

            # Dispatch Order Fill Webhook notification only for live production portfolio outside pytest
            is_prod_portfolio = os.path.normpath(os.path.abspath(self.portfolio_file)) == os.path.normpath(
                os.path.abspath(PORTFOLIO_FILE)
            )
            if is_prod_portfolio and not os.getenv("PYTEST_CURRENT_TEST"):
                try:
                    from tools.alert_dispatcher import get_alert_dispatcher
                    get_alert_dispatcher().dispatch_order_fill(order_record=position, tca=tca)
                except Exception:
                    pass

            return True, msg, position

    def _resolve_position_live_price(
        self,
        pos: Dict[str, Any],
        provided_quotes: Optional[Dict[str, float]] = None,
    ) -> float:
        """
        Resolve live mark-to-market price for a single position without contaminating
        option premiums with underlying equity spot prices.
        When explicit quotes are provided to mark_to_market, `_MTM_ALLOW_NETWORK_TLS`
        suppresses live yfinance fallbacks for omitted symbols.
        """
        quotes_map = provided_quotes or {}
        tls_allow = getattr(_MTM_ALLOW_NETWORK_TLS, "allow_network", None)
        eff_network = (provided_quotes is None) if tls_allow is None else bool(tls_allow)
        pos_id = pos.get("position_id", "")
        contract_sym = str(pos.get("contract_symbol") or "").strip()
        sym = str(pos.get("symbol") or "").strip().upper()
        entry_px = float(pos.get("entry_price", 0.0) or 0.0)
        fallback_px = float(pos.get("current_price", entry_px) or entry_px)
        asset_class = str(pos.get("asset_class") or "Equities")

        if pos_id and pos_id in quotes_map:
            return float(quotes_map[pos_id])
        if contract_sym and contract_sym in quotes_map:
            return float(quotes_map[contract_sym])

        if asset_class == "Options":
            if not eff_network:
                return fallback_px
            opt_meta = pos.get("option_meta") or {}
            underlying = str(opt_meta.get("underlying") or sym).strip().upper()
            expiry = str(opt_meta.get("expiration") or "").strip()
            opt_type = str(opt_meta.get("option_type") or "").strip().lower()
            strike = opt_meta.get("strike")

            if underlying and expiry and strike is not None and opt_type in ("call", "put"):
                try:
                    t_opt = yf.Ticker(underlying)
                    chain = t_opt.option_chain(expiry)
                    df = chain.calls if opt_type == "call" else chain.puts
                    if df is not None and not df.empty:
                        if contract_sym and "contractSymbol" in df.columns:
                            m = df[df["contractSymbol"].astype(str) == contract_sym]
                        else:
                            m = df[(df["strike"].astype(float) - float(strike)).abs() < 0.01]
                        if not m.empty:
                            row = m.iloc[0]
                            bid = float(row.get("bid", 0.0) or 0.0)
                            ask = float(row.get("ask", 0.0) or 0.0)
                            last_p = float(row.get("lastPrice", 0.0) or 0.0)
                            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else last_p
                            if mid > 0:
                                return float(mid)
                except Exception:
                    pass

                try:
                    from tools.calc.derivatives_math import BlackScholesEngine
                    t_u = yf.Ticker(underlying)
                    fi_u = getattr(t_u, "fast_info", None)
                    spot_u = float(getattr(fi_u, "last_price", None) or getattr(fi_u, "previous_close", None) or 0.0)
                    if spot_u > 0:
                        exp_dt = datetime.date.fromisoformat(expiry)
                        rem_days = max(1, (exp_dt - datetime.date.today()).days)
                        vol_u = float(opt_meta.get("volatility") or 0.35)
                        rf_u = float(opt_meta.get("risk_free_rate") or 0.045)
                        bsm_px = float(BlackScholesEngine.price_and_greeks(
                            spot=spot_u,
                            strike=float(strike),
                            time_to_expiry=rem_days / 365.0,
                            risk_free_rate=rf_u,
                            volatility=vol_u,
                            option_type=opt_type,
                        ).get("price") or 0.0)
                        if bsm_px > 0:
                            return float(bsm_px)
                except Exception:
                    pass

            return fallback_px

        if sym in quotes_map:
            return float(quotes_map[sym])
        if not eff_network:
            return fallback_px

        lookup_sym = sym
        if asset_class == "Futures" and "=" not in lookup_sym:
            lookup_sym = f"{lookup_sym}=F"

        try:
            t = yf.Ticker(lookup_sym)
            fi = getattr(t, "fast_info", None)
            p_val = None
            if fi:
                p_val = getattr(fi, "last_price", None) or getattr(fi, "regularMarketPrice", None)
            if not p_val or float(p_val) <= 0:
                hist = t.history(period="5d")
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    p_val = float(hist["Close"].dropna().iloc[-1])
            if (not p_val or float(p_val) <= 0) and fi:
                p_val = getattr(fi, "previous_close", None)
            if p_val and float(p_val) > 0:
                return float(p_val)
        except Exception:
            pass

        return fallback_px

    def close_position(
        self,
        position_id: str,
        exit_price: Optional[float] = None,
        reason: str = "Market Close",
        apply_tca: Optional[bool] = None,
        _from_lifecycle: bool = False,
        recent_1m_volume: Optional[float] = None,
        live_bid: Optional[float] = None,
        live_ask: Optional[float] = None,
        current_time: Optional[datetime.datetime] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Close an open position at the specified or live market price:
        - Applies real exit Bid/Ask spread, market-impact slippage, and regulatory/clearing fees
          when `apply_tca` (or `self.real_brokerage_mode`) is True.
        - Calculates gross & net realized P&L (deducting entry + exit TCA friction and borrow cost).
        - Credits cash balance with returned capital and profits/losses.
        - Moves record from positions to closed_trades.
        """
        with self._portfolio_lock():
            data = self.load_portfolio()
            positions = data.get("positions", [])

            target_idx = None
            for i, pos in enumerate(positions):
                if pos["position_id"] == position_id:
                    target_idx = i
                    break

            if target_idx is None:
                return False, f"Position '{position_id}' not found in active portfolio.", {}

            pos = positions.pop(target_idx)
            sym = pos["symbol"]
            qty = float(pos["quantity"])
            entry_px = float(pos["entry_price"])
            bench_entry_px = float(pos.get("benchmark_entry_price") or entry_px)
            mult = float(pos["multiplier"])
            cost_basis = float(pos["cost_basis"])
            side = pos["side"]
            asset_class = pos["asset_class"]
            tx_uuid = pos.get("trade_uuid") or str(uuid.uuid4())
            is_expiry_zero = (exit_price is not None and float(exit_price) == 0.0 and "EXPIRED" in str(reason).upper())

            # If exit_price is not provided, fetch current live quote using asset-safe resolver
            if is_expiry_zero:
                benchmark_px = 0.0
            elif exit_price is None or float(exit_price) <= 0:
                benchmark_px = self._resolve_position_live_price(pos)
            else:
                benchmark_px = float(exit_price)

            eff_tca = self.real_brokerage_mode if apply_tca is None else bool(apply_tca)
            tca_v2_on = self._is_tca_v2_enabled()
            exit_tca: Dict[str, Any] = {}
            exit_fees = 0.0
            px = benchmark_px
            if eff_tca and not is_expiry_zero and benchmark_px > 0:
                exit_side = "SELL" if str(side).upper() == "BUY" else "BUY"
                adv = float(pos.get("average_daily_volume") or 500000.0)
                if tca_v2_on:
                    exit_tca = TCAModelV2.calculate_execution_costs(
                        asset_class=asset_class,
                        side=exit_side,
                        quantity=qty,
                        price=benchmark_px,
                        average_daily_volume=adv,
                        recent_1m_volume=recent_1m_volume,
                        live_bid=live_bid,
                        live_ask=live_ask,
                    )
                else:
                    exit_tca = ExecutionCostModel.calculate_execution_costs(
                        asset_class=asset_class,
                        side=exit_side,
                        quantity=qty,
                        price=benchmark_px,
                        average_daily_volume=adv,
                    )
                px = float(exit_tca.get("effective_price") or benchmark_px)
                if asset_class == "Options" and mult != 1.0:
                    exit_tca = self._scale_tca_for_multiplier(exit_tca, mult)
                exit_fees = float(exit_tca.get("commission_and_clearing_fees_usd") or 0.0)
            exit_tca_total = float(exit_tca.get("total_friction_usd") or 0.0)
            entry_tca_applied = (
                float((pos.get("tca") or {}).get("total_friction_usd", 0.0) or 0.0)
                if (eff_tca and pos.get("entry_tca_applied", True))
                else 0.0
            )
            borrow_cost = float(pos.get("accumulated_borrow_fees", 0.0) or 0.0)

            # Calculate cash settlement & gross/net realized P&L
            if asset_class == "Futures":
                if side == "BUY":
                    cash_pnl = (px - entry_px) * qty * mult - exit_fees
                else:
                    cash_pnl = (entry_px - px) * qty * mult - exit_fees
                returned_capital = float(pos.get("margin_committed", cost_basis)) + cash_pnl
            elif asset_class == "Options":
                if eff_tca and not is_expiry_zero:
                    if str(side).upper() == "BUY":
                        net_proceeds = round(max(0.0, benchmark_px * qty * mult - exit_tca_total), 2)
                        cash_pnl = net_proceeds - cost_basis
                        returned_capital = net_proceeds
                    else:
                        buyback_cost = round(benchmark_px * qty * mult + exit_tca_total, 2)
                        cash_pnl = cost_basis - buyback_cost
                        returned_capital = cost_basis + cash_pnl
                else:
                    net_proceeds = max(0.0, px * qty * mult - exit_fees)
                    if str(side).upper() == "BUY":
                        cash_pnl = net_proceeds - cost_basis
                        returned_capital = net_proceeds
                    else:
                        cash_pnl = cost_basis - (px * qty * mult + exit_fees)
                        returned_capital = cost_basis + cash_pnl
            else:
                if eff_tca and not is_expiry_zero:
                    if str(side).upper() == "BUY":
                        net_proceeds = round(max(0.0, benchmark_px * qty * mult - exit_tca_total), 2)
                        cash_pnl = net_proceeds - cost_basis
                        returned_capital = net_proceeds
                    else:
                        buyback_cost = round(benchmark_px * qty * mult + exit_tca_total, 2)
                        cash_pnl = cost_basis - buyback_cost
                        returned_capital = cost_basis + cash_pnl
                else:
                    net_proceeds = max(0.0, px * qty * mult - exit_fees)
                    if str(side).upper() == "BUY":
                        cash_pnl = net_proceeds - cost_basis
                        returned_capital = net_proceeds
                    else:
                        cash_pnl = cost_basis - (px * qty * mult + exit_fees)
                        returned_capital = cost_basis + cash_pnl

            if eff_tca:
                entry_tca_for_pnl = dict(pos.get("tca") or {}) if pos.get("entry_tca_applied", True) else {}
                pnl_breakdown = TCAModelV2.compute_trade_pnl_breakdown(
                    side=side,
                    quantity=qty,
                    multiplier=mult,
                    benchmark_entry_price=bench_entry_px,
                    benchmark_exit_price=benchmark_px,
                    entry_tca=entry_tca_for_pnl,
                    exit_tca=exit_tca,
                    borrow_cost=borrow_cost,
                )
                gross_realized_pnl = pnl_breakdown["gross_pnl"]
                net_realized_pnl = pnl_breakdown["net_pnl"]
                realized_pnl = net_realized_pnl
                spread_cost = pnl_breakdown["spread_cost"]
                slippage_cost = pnl_breakdown["slippage_cost"]
            else:
                gross_realized_pnl = round(
                    ((benchmark_px - bench_entry_px) if str(side).upper() == "BUY" else (bench_entry_px - benchmark_px))
                    * qty
                    * mult,
                    2,
                )
                net_realized_pnl = round(gross_realized_pnl - borrow_cost, 2)
                realized_pnl = round(gross_realized_pnl, 2)
                spread_cost = 0.0
                slippage_cost = 0.0

            if str(side).upper() == "SELL" and asset_class != "Futures":
                returned_capital = round(returned_capital, 2)
            else:
                returned_capital = round(max(0.0, returned_capital), 2)
            ret_pct = round((realized_pnl / cost_basis) * 100.0, 2) if cost_basis > 0 else 0.0

            cash = float(data.get("cash_balance", INITIAL_PORTFOLIO_CASH))
            new_cash = round(cash + returned_capital, 2)

            close_dt = current_time or datetime.datetime.now(datetime.timezone.utc)
            if close_dt.tzinfo is None:
                close_dt = close_dt.replace(tzinfo=datetime.timezone.utc)
            else:
                close_dt = close_dt.astimezone(datetime.timezone.utc)
            timestamp = close_dt.isoformat()

            # Sign closing receipt in Provenance Ledger
            ledger_id = self.ledger.record(
                tool="LivePaperTradingClosing",
                inputs={
                    "position_id": position_id,
                    "trade_uuid": tx_uuid,
                    "symbol": sym,
                    "exit_price": px,
                    "benchmark_exit_price": benchmark_px,
                    "entry_price": entry_px,
                    "quantity": qty,
                    "reason": reason,
                    "entry_tca_friction_usd": round(entry_tca_applied, 2),
                    "exit_tca_friction_usd": round(exit_tca_total, 2),
                    "borrow_cost_usd": round(borrow_cost, 2),
                },
                output={
                    "realized_pnl_usd": realized_pnl,
                    "net_realized_pnl_usd": net_realized_pnl,
                    "gross_realized_pnl_usd": gross_realized_pnl,
                    "realized_return_pct": ret_pct,
                    "credited_cash": returned_capital,
                    "new_cash_balance": new_cash,
                    "closed_at": timestamp
                },
                source="Live Paper Trading Closing Desk"
            )

            pos_src, pos_hz = resolve_signal_source_and_horizon(
                strategy_type=str(pos.get("strategy_type") or ""),
                signal_source=pos.get("signal_source"),
                horizon=pos.get("horizon"),
            )
            closed_record = {
                "position_id": position_id,
                "trade_uuid": tx_uuid,
                "symbol": sym,
                "contract_symbol": pos.get("contract_symbol"),
                "asset_class": asset_class,
                "strategy_type": pos["strategy_type"],
                "signal_source": pos_src,
                "horizon": pos_hz,
                "side": side,
                "quantity": qty,
                "entry_price": entry_px,
                "benchmark_entry_price": bench_entry_px,
                "exit_price": px,
                "benchmark_exit_price": benchmark_px,
                "multiplier": mult,
                "cost_basis": cost_basis,
                "gross_pnl": gross_realized_pnl,
                "gross_realized_pnl": gross_realized_pnl,
                "spread_cost": spread_cost,
                "slippage_cost": slippage_cost,
                "borrow_cost": round(borrow_cost, 2),
                "entry_tca_friction_usd": round(entry_tca_applied, 2),
                "exit_tca_friction_usd": round(exit_tca_total, 2),
                "net_pnl": net_realized_pnl,
                "net_realized_pnl": net_realized_pnl,
                "realized_pnl": realized_pnl,
                "realized_pnl_pct": ret_pct,
                "exit_tca": exit_tca,
                "entry_tca": pos.get("tca", {}),
                "accumulated_borrow_fees": borrow_cost,
                "accumulated_dividends": float(pos.get("accumulated_dividends", 0.0) or 0.0),
                "opened_at": pos["opened_at"],
                "closed_at": timestamp,
                "close_reason": reason,
                "ledger_id": ledger_id
            }

            data["cash_balance"] = new_cash
            data["positions"] = positions
            data.setdefault("closed_trades", []).append(closed_record)
            data["total_realized_pnl"] = round(
                sum(t.get("realized_pnl", 0.0) for t in data["closed_trades"]), 2
            )
            self._sync_portfolio_totals(data)
            self.save_portfolio(data)
            if not _from_lifecycle:
                self.mark_to_market(run_lifecycle=False)

            curr_code = data.get("currency", self.currency)
            curr_sym = data.get("currency_symbol", get_currency_symbol(curr_code))
            sign_sym = "+" if realized_pnl >= 0 else ""
            fee_note = f" | Exit Friction: {curr_sym}{exit_tca_total:,.2f}" if exit_tca_total > 0 else ""
            msg = (
                f"✅ CLOSED [{position_id}]: {side} {qty} {sym} @ {curr_sym}{px:,.2f} {curr_code} | "
                f"Net P&L: {sign_sym}{curr_sym}{realized_pnl:,.2f} ({sign_sym}{ret_pct:.2f}%){fee_note} | "
                f"Cash Balance: {curr_sym}{new_cash:,.2f} {curr_code} | Ledger: {ledger_id}"
            )
            return True, msg, closed_record

    def _batch_fetch_live_quotes(
        self,
        positions: List[Dict[str, Any]],
        open_orders: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, float]:
        """
        Concurrently pre-fetch live prices for all open positions and working orders
        (Equities, Futures, Crypto, Options) to minimize MTM latency.
        """
        combined = list(positions or []) + list(open_orders or [])
        if not combined:
            return {}

        resolved: Dict[str, float] = {}
        spot_symbols: Dict[str, str] = {}  # lookup_sym -> original sym
        option_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

        for pos in combined:
            asset_class = str(pos.get("asset_class") or "Equities")
            sym = str(pos.get("symbol") or "").strip().upper()
            if not sym:
                continue
            if asset_class == "Options":
                opt_meta = pos.get("option_meta") or {}
                underlying = str(opt_meta.get("underlying") or sym).strip().upper()
                expiry = str(opt_meta.get("expiration") or "").strip()
                if underlying and expiry:
                    option_groups.setdefault((underlying, expiry), []).append(pos)
                    spot_symbols.setdefault(underlying, underlying)
            else:
                lookup_sym = f"{sym}=F" if (asset_class == "Futures" and "=" not in sym) else sym
                spot_symbols.setdefault(lookup_sym, sym)

        def _fetch_spot(lookup_sym: str) -> Tuple[str, Optional[float]]:
            try:
                t = yf.Ticker(lookup_sym)
                fi = getattr(t, "fast_info", None)
                p_val = None
                if fi:
                    p_val = getattr(fi, "last_price", None) or getattr(fi, "regularMarketPrice", None)
                if not p_val or float(p_val) <= 0:
                    hist = t.history(period="5d")
                    if hist is not None and not hist.empty and "Close" in hist.columns:
                        p_val = float(hist["Close"].dropna().iloc[-1])
                if (not p_val or float(p_val) <= 0) and fi:
                    p_val = getattr(fi, "previous_close", None)
                if p_val and float(p_val) > 0:
                    return lookup_sym, float(p_val)
            except Exception:
                pass
            return lookup_sym, None

        def _fetch_option_group(key: Tuple[str, str], group_positions: List[Dict[str, Any]]) -> Dict[str, float]:
            underlying, expiry = key
            group_out: Dict[str, float] = {}
            try:
                chain = yf.Ticker(underlying).option_chain(expiry)
                for pos in group_positions:
                    pid = pos.get("position_id", "")
                    opt_meta = pos.get("option_meta") or {}
                    opt_type = str(opt_meta.get("option_type") or "").strip().lower()
                    strike = opt_meta.get("strike")
                    contract_sym = str(pos.get("contract_symbol") or "").strip()
                    df = chain.calls if opt_type == "call" else (chain.puts if opt_type == "put" else None)
                    if df is not None and not df.empty and strike is not None:
                        if contract_sym and "contractSymbol" in df.columns:
                            m = df[df["contractSymbol"].astype(str) == contract_sym]
                        else:
                            m = df[(df["strike"].astype(float) - float(strike)).abs() < 0.01]
                        if not m.empty:
                            row = m.iloc[0]
                            bid = float(row.get("bid", 0.0) or 0.0)
                            ask = float(row.get("ask", 0.0) or 0.0)
                            last_p = float(row.get("lastPrice", 0.0) or 0.0)
                            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else last_p
                            if mid > 0 and pid:
                                group_out[pid] = float(mid)
            except Exception:
                pass
            return group_out

        total_tasks = len(spot_symbols) + len(option_groups)
        if total_tasks == 0:
            return resolved

        spot_prices: Dict[str, float] = {}
        # Prefer Kite CLI LTP for Indian NSE/BSE equities when user session is active
        try:
            from tools.kite_client import KiteClient, is_indian_symbol
            in_lookups = [l_sym for l_sym in spot_symbols if is_indian_symbol(l_sym)]
            if in_lookups:
                kc = KiteClient()
                if kc.is_authenticated():
                    kite_ltp = kc.get_ltp(in_lookups)
                    for l_sym, k_px in kite_ltp.items():
                        if k_px and float(k_px) > 0:
                            spot_prices[l_sym] = float(k_px)
                            o_sym = spot_symbols.get(l_sym, l_sym)
                            if any(
                                str(p.get("asset_class") or "Equities") != "Options"
                                and str(p.get("symbol") or "").strip().upper() == o_sym
                                for p in positions
                            ):
                                resolved[o_sym] = float(k_px)
        except Exception:
            pass

        missing_spot_symbols = {l_sym: o_sym for l_sym, o_sym in spot_symbols.items() if l_sym not in spot_prices}
        if missing_spot_symbols or option_groups:
            with ThreadPoolExecutor(max_workers=min(10, max(1, len(missing_spot_symbols) + len(option_groups)))) as pool:
                spot_futures = {pool.submit(_fetch_spot, l_sym): (l_sym, o_sym) for l_sym, o_sym in missing_spot_symbols.items()}
                opt_futures = {pool.submit(_fetch_option_group, k, grp): k for k, grp in option_groups.items()}

                for fut in as_completed(spot_futures):
                    l_sym, o_sym = spot_futures[fut]
                    try:
                        _, px = fut.result()
                        if px is not None and px > 0:
                            spot_prices[l_sym] = px
                            # Only map non-option symbols into resolved[o_sym]
                            if any(
                                str(p.get("asset_class") or "Equities") != "Options"
                                and str(p.get("symbol") or "").strip().upper() == o_sym
                                for p in positions
                            ):
                                resolved[o_sym] = px
                    except Exception:
                        pass

                for fut in as_completed(opt_futures):
                    try:
                        group_out = fut.result()
                        resolved.update(group_out)
                    except Exception:
                        pass

        # Black-Scholes fallback for any option missing from option_chain using already-fetched underlying spot
        for key, group_positions in option_groups.items():
            underlying, expiry = key
            spot_u = spot_prices.get(underlying, 0.0)
            if spot_u <= 0:
                continue
            for pos in group_positions:
                pid = pos.get("position_id", "")
                if pid in resolved:
                    continue
                try:
                    from tools.calc.derivatives_math import BlackScholesEngine
                    opt_meta = pos.get("option_meta") or {}
                    opt_type = str(opt_meta.get("option_type") or "").strip().lower()
                    strike = opt_meta.get("strike")
                    if strike is not None and opt_type in ("call", "put"):
                        exp_dt = datetime.date.fromisoformat(expiry)
                        rem_days = max(1, (exp_dt - datetime.date.today()).days)
                        vol_u = float(opt_meta.get("volatility") or 0.35)
                        rf_u = float(opt_meta.get("risk_free_rate") or 0.045)
                        bsm_px = float(BlackScholesEngine.price_and_greeks(
                            spot=spot_u,
                            strike=float(strike),
                            time_to_expiry=rem_days / 365.0,
                            risk_free_rate=rf_u,
                            volatility=vol_u,
                            option_type=opt_type,
                        ).get("price") or 0.0)
                        if bsm_px > 0 and pid:
                            resolved[pid] = float(bsm_px)
                except Exception:
                    pass

        return resolved

    def cancel_order(self, order_id: str) -> Tuple[bool, str]:
        """Cancel a queued PENDING_OPEN or WORKING order and release its reserved buying power."""
        with self._portfolio_lock():
            data = self.load_portfolio()
            open_orders = data.get("open_orders", [])
            target_idx = next((i for i, o in enumerate(open_orders) if o.get("order_id") == order_id), None)
            if target_idx is None:
                return False, f"Working order '{order_id}' not found."
            removed = open_orders.pop(target_idx)
            data["open_orders"] = open_orders
            data.setdefault("brokerage_events", []).append({
                "event": "ORDER_CANCELLED",
                "order_id": order_id,
                "symbol": removed.get("symbol"),
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            })
            self._sync_portfolio_totals(data)
            self.save_portfolio(data)
            return True, f"Cancelled working order [{order_id}] for {removed.get('symbol')}."

    def update_position_broker_meta(self, position_id: str, meta: Dict[str, Any]) -> bool:
        """Atomically persist broker reconciliation metadata on an open or closed position."""
        pid = str(position_id or "").strip()
        if not pid or not meta:
            return False
        with self._portfolio_lock():
            data = self.load_portfolio()
            for bucket in ("positions", "closed_trades"):
                for rec in data.get(bucket, []):
                    if rec.get("position_id") == pid:
                        rec.update(dict(meta))
                        self.save_portfolio(data)
                        return True
        return False

    def _process_working_orders_and_brackets(
        self,
        provided_quotes: Dict[str, float],
        current_time: Optional[datetime.datetime] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Execute eligible PENDING_OPEN / WORKING limit & stop orders and enforce SL/TP brackets."""
        events: List[Dict[str, Any]] = []
        if data is None:
            data = self.load_portfolio()
        open_orders = list(data.get("open_orders", []))
        remaining_orders: List[Dict[str, Any]] = []
        triggered_orders: List[Tuple[Dict[str, Any], float]] = []

        for ord_rec in open_orders:
            ord_sym = str(ord_rec.get("symbol") or "").strip().upper()
            asset = str(ord_rec.get("asset_class") or "Equities").strip().capitalize()
            otype = str(ord_rec.get("order_type") or "MARKET").strip().lower()
            side = str(ord_rec.get("side") or "BUY").strip().upper()

            if asset in ("Equities", "Etfs", "Options", "Bonds"):
                m_open, _ = RealisticFillModel.check_market_hours(
                    asset_class=asset,
                    current_time=current_time,
                    market_region=self.market_region,
                    symbol=ord_sym,
                )
                if not m_open:
                    remaining_orders.append(ord_rec)
                    continue

            live_px = self._resolve_position_live_price(ord_rec, provided_quotes)
            if live_px <= 0:
                remaining_orders.append(ord_rec)
                continue

            should_fill = False
            if otype == "market":
                should_fill = True
            elif otype == "limit":
                lp = float(ord_rec.get("limit_price") or live_px)
                should_fill, _ = RealisticFillModel.evaluate_limit_crossing(side, lp, live_px)
            elif otype == "stop":
                sp = float(ord_rec.get("stop_price") or live_px)
                should_fill, _ = RealisticFillModel.evaluate_stop_crossing(side, sp, live_px)

            if should_fill:
                triggered_orders.append((ord_rec, float(live_px)))
            else:
                remaining_orders.append(ord_rec)

        if triggered_orders:
            data["open_orders"] = remaining_orders
            self._sync_portfolio_totals(data)
            self.save_portfolio(data)
            deferred_orders: List[Dict[str, Any]] = []
            processed_order_ids: set = set()
            try:
                for ord_rec, fill_px in triggered_orders:
                    oid = str(ord_rec.get("order_id") or "")
                    try:
                        ok_f, msg_f, pos_f = self.execute_trade(
                            symbol=ord_rec["symbol"],
                            asset_class=ord_rec.get("asset_class", "Equities"),
                            side=ord_rec.get("side", "BUY"),
                            quantity=float(ord_rec.get("quantity", 1.0)),
                            price=fill_px,
                            strategy_type=ord_rec.get("strategy_type", "Working Order Fill"),
                            multiplier=float(ord_rec.get("multiplier", 1.0) or 1.0),
                            margin_per_unit=float(ord_rec.get("margin_per_unit", 0.0) or 0.0),
                            maintenance_margin_per_unit=float(ord_rec.get("maintenance_margin_per_unit", 0.0) or 0.0) or None,
                            routing_venue=ord_rec.get("routing_venue", "SMART"),
                            order_type="market",
                            stop_loss_price=ord_rec.get("stop_loss_price"),
                            take_profit_price=ord_rec.get("take_profit_price"),
                            enforce_market_hours=False,
                            queue_if_closed=False,
                            queue_unfilled_limit=False,
                            current_time=current_time,
                            apply_tca_to_cost_basis=self.real_brokerage_mode,
                            average_daily_volume=ord_rec.get("average_daily_volume"),
                            thesis=ord_rec.get("thesis"),
                            invalidation_condition=ord_rec.get("invalidation_condition"),
                            review_date=ord_rec.get("review_date"),
                            contract_symbol=ord_rec.get("contract_symbol"),
                            option_meta=ord_rec.get("option_meta"),
                            trade_uuid=ord_rec.get("trade_uuid"),
                            signal_source=ord_rec.get("signal_source"),
                            horizon=ord_rec.get("horizon"),
                            exclude_order_id=ord_rec.get("order_id"),
                        )
                        if oid:
                            processed_order_ids.add(oid)
                        if ok_f:
                            events.append({
                                "event": "WORKING_ORDER_FILLED",
                                "order_id": ord_rec.get("order_id"),
                                "symbol": ord_rec.get("symbol"),
                                "price": fill_px,
                                "detail": msg_f,
                                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            })
                        else:
                            attempts = int(ord_rec.get("fill_attempts") or 0) + 1
                            rej_status = str((pos_f or {}).get("status") or "")
                            is_permanent = (
                                rej_status == "REJECTED_DUPLICATE_SYMBOL"
                                or "Insufficient Cash" in str(msg_f)
                                or "Insufficient Margin" in str(msg_f)
                                or "Journal Gate" in str(msg_f)
                                or attempts >= 3
                            )
                            if is_permanent:
                                events.append({
                                    "event": "WORKING_ORDER_REJECTED",
                                    "order_id": ord_rec.get("order_id"),
                                    "symbol": ord_rec.get("symbol"),
                                    "price": fill_px,
                                    "fill_attempts": attempts,
                                    "status": "REJECTED",
                                    "detail": msg_f,
                                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                })
                            else:
                                retry_rec = dict(ord_rec)
                                retry_rec["fill_attempts"] = attempts
                                retry_rec["last_error"] = str(msg_f)
                                deferred_orders.append(retry_rec)
                                events.append({
                                    "event": "WORKING_ORDER_DEFERRED",
                                    "order_id": ord_rec.get("order_id"),
                                    "symbol": ord_rec.get("symbol"),
                                    "price": fill_px,
                                    "fill_attempts": attempts,
                                    "detail": msg_f,
                                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                })
                    except Exception as exc:
                        if oid:
                            processed_order_ids.add(oid)
                        attempts = int(ord_rec.get("fill_attempts") or 0) + 1
                        if attempts < 3:
                            retry_rec = dict(ord_rec)
                            retry_rec["fill_attempts"] = attempts
                            retry_rec["last_error"] = str(exc)
                            deferred_orders.append(retry_rec)
                            events.append({
                                "event": "WORKING_ORDER_DEFERRED",
                                "order_id": ord_rec.get("order_id"),
                                "symbol": ord_rec.get("symbol"),
                                "price": fill_px,
                                "fill_attempts": attempts,
                                "detail": str(exc),
                                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            })
                        else:
                            events.append({
                                "event": "WORKING_ORDER_REJECTED",
                                "order_id": ord_rec.get("order_id"),
                                "symbol": ord_rec.get("symbol"),
                                "price": fill_px,
                                "fill_attempts": attempts,
                                "status": "REJECTED",
                                "detail": str(exc),
                                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            })
            finally:
                unprocessed_orders = [
                    o for o, _ in triggered_orders
                    if str(o.get("order_id") or "") not in processed_order_ids
                ]
                if deferred_orders or unprocessed_orders:
                    with self._portfolio_lock():
                        d_cur = self.load_portfolio()
                        cur_orders = list(d_cur.get("open_orders") or [])
                        seen_ids = {str(o.get("order_id") or "") for o in cur_orders if o.get("order_id")}
                        for rec in deferred_orders + unprocessed_orders:
                            rec_oid = str(rec.get("order_id") or "")
                            if rec_oid and rec_oid in seen_ids:
                                continue
                            if rec_oid:
                                seen_ids.add(rec_oid)
                            cur_orders.append(rec)
                        d_cur["open_orders"] = cur_orders
                        self._sync_portfolio_totals(d_cur)
                        self.save_portfolio(d_cur)
            data = self.load_portfolio()

        # Check Stop-Loss / Take-Profit bracket guards on currently open positions
        for pos in list(data.get("positions", [])):
            pid = pos["position_id"]
            side = str(pos.get("side", "BUY")).upper()
            curr_px = self._resolve_position_live_price(pos, provided_quotes)
            if curr_px <= 0:
                continue
            sl = pos.get("stop_loss_price")
            tp = pos.get("take_profit_price")
            hit_reason = ""
            if sl is not None and float(sl) > 0:
                if (side == "BUY" and curr_px <= float(sl)) or (side == "SELL" and curr_px >= float(sl)):
                    hit_reason = f"STOP_LOSS_TRIGGERED (${float(sl):,.2f})"
            if not hit_reason and tp is not None and float(tp) > 0:
                if (side == "BUY" and curr_px >= float(tp)) or (side == "SELL" and curr_px <= float(tp)):
                    hit_reason = f"TAKE_PROFIT_TRIGGERED (${float(tp):,.2f})"
            if hit_reason:
                c_ok, c_msg, _ = self.close_position(
                    pid,
                    exit_price=curr_px,
                    reason=hit_reason,
                    _from_lifecycle=True,
                    current_time=current_time,
                )
                if c_ok:
                    events.append({
                        "event": "BRACKET_EXIT",
                        "position_id": pid,
                        "symbol": pos.get("symbol"),
                        "detail": c_msg,
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    })
        return events

    def _reconcile_real_world_lifecycle(
        self,
        provided_quotes: Dict[str, float],
        allow_network_corp_actions: bool,
        current_date: Optional[datetime.date] = None,
        prefetched_corp_actions: Optional[Dict[str, Tuple[Any, Any]]] = None,
        prefetched_option_spots: Optional[Dict[str, float]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Reconcile idempotent real-world events:
          1. Expired Options cash settlement (ITM intrinsic vs OTM $0.00)
          2. Maintenance margin / Reg-T 30% short forced liquidation
          3. Daily 3.0% short borrow accrual (1x per day max)
          4. Live yfinance Dividends & Stock Splits after opened_at
        """
        events: List[Dict[str, Any]] = []
        today = current_date or datetime.date.today()
        today_iso = today.isoformat()

        # 1. Option Expiry Settlement
        if data is None:
            data = self.load_portfolio()
        needs_reload = False
        for pos in list(data.get("positions", [])):
            if str(pos.get("asset_class", "")) != "Options":
                continue
            opt_meta = pos.get("option_meta") or {}
            exp_str = str(opt_meta.get("expiration") or "").strip()
            strike = opt_meta.get("strike")
            opt_type = str(opt_meta.get("option_type") or "").strip().lower()
            if not exp_str or strike is None or opt_type not in ("call", "put"):
                continue
            try:
                exp_dt = datetime.date.fromisoformat(exp_str)
            except Exception:
                continue
            if exp_dt <= today:
                underlying = str(opt_meta.get("underlying") or pos.get("symbol") or "").strip().upper()
                spot_u = float(provided_quotes.get(underlying) or 0.0)
                if spot_u <= 0 and prefetched_option_spots is not None:
                    spot_u = float(prefetched_option_spots.get(underlying) or 0.0)
                if spot_u <= 0 and allow_network_corp_actions and prefetched_option_spots is None:
                    try:
                        fi_u = getattr(yf.Ticker(underlying), "fast_info", None)
                        spot_u = float(getattr(fi_u, "last_price", None) or getattr(fi_u, "previous_close", None) or 0.0)
                    except Exception:
                        spot_u = 0.0
                if spot_u > 0:
                    intrinsic = max(0.0, spot_u - float(strike)) if opt_type == "call" else max(0.0, float(strike) - spot_u)
                    exp_reason = "OPTION_EXPIRED_ITM" if intrinsic > 0 else "OPTION_EXPIRED_WORTHLESS"
                    c_ok, c_msg, _ = self.close_position(
                        pos["position_id"], exit_price=round(intrinsic, 4), reason=exp_reason, _from_lifecycle=True
                    )
                    if c_ok:
                        needs_reload = True
                        events.append({
                            "event": exp_reason,
                            "position_id": pos["position_id"],
                            "symbol": pos.get("contract_symbol") or pos.get("symbol"),
                            "detail": c_msg,
                            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        })

        # 2. Corporate Actions (Live Dividends & Splits when live network fetch allowed)
        if allow_network_corp_actions:
            if needs_reload:
                data = self.load_portfolio()
                needs_reload = False
            eq_syms = sorted({
                str(p.get("symbol") or "").strip().upper()
                for p in data.get("positions", [])
                if p.get("asset_class", "Equities") in ("Equities", "Etfs") and p.get("symbol")
            })
            if eq_syms:
                corp_changed = False
                cash = float(data.get("cash_balance", INITIAL_PORTFOLIO_CASH))
                for sym in eq_syms:
                    if prefetched_corp_actions is not None:
                        divs, splits = prefetched_corp_actions.get(sym, (None, None))
                    else:
                        try:
                            tkr = yf.Ticker(sym)
                            divs = getattr(tkr, "dividends", None)
                            splits = getattr(tkr, "splits", None)
                        except Exception:
                            divs, splits = None, None

                    for pos in data.get("positions", []):
                        if str(pos.get("symbol") or "").upper() != sym:
                            continue
                        if pos.get("asset_class", "Equities") not in ("Equities", "Etfs"):
                            continue
                        opened_day = str(pos.get("opened_at") or today_iso)[:10]
                        applied = pos.setdefault("applied_corporate_actions", [])

                        if divs is not None and not getattr(divs, "empty", True):
                            for dt_idx, div_amt in divs.items():
                                ex_day = str(dt_idx)[:10]
                                key = f"div:{ex_day}"
                                if ex_day > opened_day and ex_day <= today_iso and key not in applied and float(div_amt) > 0:
                                    qty = float(pos.get("quantity", 0.0))
                                    amt = round(qty * float(div_amt), 2)
                                    signed_amt = amt if str(pos.get("side", "BUY")).upper() == "BUY" else -amt
                                    cash = round(cash + signed_amt, 2)
                                    pos["accumulated_dividends"] = round(float(pos.get("accumulated_dividends", 0.0) or 0.0) + signed_amt, 2)
                                    applied.append(key)
                                    corp_changed = True
                                    events.append({
                                        "event": "DIVIDEND_CASHFLOW",
                                        "position_id": pos.get("position_id"),
                                        "symbol": sym,
                                        "amount_usd": signed_amt,
                                        "ex_date": ex_day,
                                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                    })

                        if splits is not None and not getattr(splits, "empty", True):
                            for dt_idx, ratio in splits.items():
                                sp_day = str(dt_idx)[:10]
                                r_val = float(ratio or 0.0)
                                key = f"split:{sp_day}:{r_val}"
                                if sp_day > opened_day and sp_day <= today_iso and key not in applied and r_val > 0 and r_val != 1.0:
                                    pos["quantity"] = round(float(pos.get("quantity", 0.0)) * r_val, 6)
                                    pos["entry_price"] = round(float(pos.get("entry_price", 0.0)) / r_val, 4)
                                    if pos.get("benchmark_entry_price"):
                                        pos["benchmark_entry_price"] = round(float(pos["benchmark_entry_price"]) / r_val, 4)
                                    if pos.get("effective_entry_price"):
                                        pos["effective_entry_price"] = round(float(pos["effective_entry_price"]) / r_val, 4)
                                    applied.append(key)
                                    corp_changed = True
                                    events.append({
                                        "event": "STOCK_SPLIT",
                                        "position_id": pos.get("position_id"),
                                        "symbol": sym,
                                        "ratio": r_val,
                                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                    })

                if corp_changed:
                    data["cash_balance"] = cash
                    self._sync_portfolio_totals(data)
                    self.save_portfolio(data)

        # 3. Daily 3.0% Short Borrow Fee Accrual (idempotent per day) & Maintenance Margin Checks
        if needs_reload:
            data = self.load_portfolio()
        cash = float(data.get("cash_balance", INITIAL_PORTFOLIO_CASH))
        borrow_changed = False
        liquidations: List[Tuple[str, float, str]] = []

        for pos in data.get("positions", []):
            side = str(pos.get("side", "BUY")).upper()
            asset = str(pos.get("asset_class", "Equities"))
            qty = float(pos.get("quantity", 0.0))
            mult = float(pos.get("multiplier", 1.0))
            curr_px = self._resolve_position_live_price(pos, provided_quotes)
            entry_px = float(pos.get("entry_price", 0.0))
            cost_basis = float(pos.get("cost_basis", 0.0))

            if side == "SELL" and asset in ("Equities", "Etfs", "Bonds"):
                last_b = str(pos.get("last_borrow_date") or str(pos.get("opened_at") or today_iso)[:10])
                try:
                    elapsed_days = max(0, min(30, (today - datetime.date.fromisoformat(last_b[:10])).days))
                except Exception:
                    elapsed_days = 0
                if elapsed_days >= 1 and curr_px > 0:
                    fee = round((qty * curr_px * mult) * (RealisticFillModel.DEFAULT_ANNUAL_BORROW_RATE / 360.0) * elapsed_days, 2)
                    cash = round(cash - fee, 2)
                    pos["accumulated_borrow_fees"] = round(float(pos.get("accumulated_borrow_fees", 0.0) or 0.0) + fee, 2)
                    pos["last_borrow_date"] = today_iso
                    borrow_changed = True
                    events.append({
                        "event": "SHORT_BORROW_FEE",
                        "position_id": pos.get("position_id"),
                        "symbol": pos.get("symbol"),
                        "fee_usd": fee,
                        "days": elapsed_days,
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    })
                elif not pos.get("last_borrow_date"):
                    pos["last_borrow_date"] = today_iso
                    borrow_changed = True

                # Reg-T 30% Maintenance Margin Check on Short Equity
                short_val = qty * curr_px * mult
                unreal = cost_basis - short_val
                acct_eq_in_pos = cost_basis + unreal
                if short_val > 0 and acct_eq_in_pos < (0.30 * short_val):
                    liquidations.append((pos["position_id"], curr_px, "MARGIN_CALL_FORCED_BUYIN (<30% maint equity)"))

            elif asset == "Futures" and curr_px > 0:
                unreal = ((curr_px - entry_px) if side == "BUY" else (entry_px - curr_px)) * qty * mult
                m_commit = float(pos.get("margin_committed", 0.0) or 0.0)
                maint_req = float(pos.get("maintenance_margin", 0.0) or (m_commit * 0.60))
                if m_commit > 0 and (m_commit + unreal) < maint_req:
                    liquidations.append((pos["position_id"], curr_px, f"FORCED_MARGIN_LIQUIDATION (<${maint_req:,.0f} maint)"))

        if borrow_changed:
            data["cash_balance"] = cash
            self._sync_portfolio_totals(data)
            self.save_portfolio(data)

        for liq_pid, liq_px, liq_reason in liquidations:
            c_ok, c_msg, _ = self.close_position(liq_pid, exit_price=liq_px, reason=liq_reason, _from_lifecycle=True)
            if c_ok:
                events.append({
                    "event": "FORCED_MARGIN_LIQUIDATION",
                    "position_id": liq_pid,
                    "detail": c_msg,
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                })

        return events

    @staticmethod
    def _parse_utc_iso(raw_ts: Any) -> Optional[datetime.datetime]:
        if isinstance(raw_ts, datetime.datetime):
            return raw_ts.astimezone(datetime.timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=datetime.timezone.utc)
        if not raw_ts:
            return None
        try:
            dt_val = datetime.datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            return dt_val.astimezone(datetime.timezone.utc) if dt_val.tzinfo else dt_val.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            return None

    def _filter_sane_quotes(
        self,
        positions: List[Dict[str, Any]],
        provided_quotes: Dict[str, float],
        *,
        quote_timestamps: Optional[Dict[str, Any]] = None,
        current_time: Optional[datetime.datetime] = None,
        enforce_sanity: bool = False,
    ) -> Tuple[Dict[str, float], List[Dict[str, Any]], bool]:
        """
        Validate incoming mark-to-market quotes against staleness and sub-minute abnormal
        price jumps. Holds the previous valid mark on unconfirmed spikes (requiring 2
        consecutive agreeing ticks) so bad ticks cannot trigger false stop-losses.
        """
        if not enforce_sanity:
            return dict(provided_quotes), [], False

        cfg_v2 = load_desk_v2_config()
        now_dt = self._parse_utc_iso(current_time) or datetime.datetime.now(datetime.timezone.utc)
        now_iso = now_dt.isoformat()
        sane_quotes = dict(provided_quotes)
        ts_map = quote_timestamps or {}
        events: List[Dict[str, Any]] = []
        state_dirty = False

        for pos in positions:
            pid = pos.get("position_id", "")
            contract_sym = str(pos.get("contract_symbol") or "").strip()
            sym = str(pos.get("symbol") or "").strip().upper()
            q_key = next((k for k in (pid, contract_sym, sym) if k and k in sane_quotes), None)
            if not q_key:
                continue

            cand_px = float(sane_quotes[q_key])
            prev_px = float(pos.get("current_price") or pos.get("entry_price") or 0.0)
            ts_val = next((ts_map[k] for k in (pid, contract_sym, sym) if k and k in ts_map), None)
            if ts_val is not None:
                fresh_ok, age_s, fresh_msg = RealisticFillModel.check_quote_freshness(
                    quote_timestamp=ts_val,
                    max_age_seconds=float(cfg_v2.max_quote_age_seconds),
                    current_time=now_dt,
                )
                if not fresh_ok:
                    sane_quotes[q_key] = prev_px if prev_px > 0 else cand_px
                    events.append({
                        "event": "STALE_QUOTE_IGNORED",
                        "position_id": pid,
                        "symbol": sym,
                        "age_seconds": round(age_s, 1),
                        "detail": fresh_msg,
                        "timestamp": now_iso,
                    })
                    continue

            last_q_dt = self._parse_utc_iso(pos.get("last_quote_at"))
            elapsed_s = (now_dt - last_q_dt).total_seconds() if last_q_dt is not None else None
            if elapsed_s is not None and elapsed_s < 0:
                elapsed_s = 0.0

            tick_ok, jump_pct, tick_msg = RealisticFillModel.check_tick_sanity(
                candidate_price=cand_px,
                reference_price=prev_px if prev_px > 0 else None,
                max_jump_pct=float(cfg_v2.max_tick_jump_pct),
                elapsed_seconds=elapsed_s,
                confirm_window_seconds=60.0,
            )
            if not tick_ok:
                pending = pos.get("_pending_spike_quote")
                confirmed = False
                if isinstance(pending, dict) and float(pending.get("price") or 0.0) > 0:
                    p_ref = float(pending["price"])
                    if abs(cand_px - p_ref) / p_ref <= 0.02:
                        confirmed = True
                if confirmed:
                    pos.pop("_pending_spike_quote", None)
                    pos["last_quote_at"] = now_iso
                    state_dirty = True
                else:
                    pos["_pending_spike_quote"] = {"price": cand_px, "at": now_iso}
                    state_dirty = True
                    sane_quotes[q_key] = prev_px if prev_px > 0 else cand_px
                    events.append({
                        "event": "ABNORMAL_TICK_HELD",
                        "position_id": pid,
                        "symbol": sym,
                        "candidate_price": cand_px,
                        "held_price": prev_px,
                        "jump_pct": round(jump_pct * 100.0, 2),
                        "detail": tick_msg,
                        "timestamp": now_iso,
                    })
            else:
                if "_pending_spike_quote" in pos:
                    pos.pop("_pending_spike_quote", None)
                    state_dirty = True
                pos["last_quote_at"] = now_iso
                state_dirty = True

        return sane_quotes, events, state_dirty

    def mark_to_market(
        self,
        quotes: Optional[Dict[str, float]] = None,
        current_time: Optional[datetime.datetime] = None,
        run_lifecycle: Optional[bool] = None,
        quote_timestamps: Optional[Dict[str, Any]] = None,
        enforce_tick_sanity: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Recalculate real-time mark-to-market valuations, fill crossed working orders / brackets,
        and reconcile dividends, splits, short borrow carry, margin calls, and option expirations.
        """
        allow_network = quotes is None
        eff_lifecycle = self.real_brokerage_mode if run_lifecycle is None else bool(run_lifecycle)
        cur_day = current_time.date() if isinstance(current_time, datetime.datetime) else None
        prefetched_corp_actions: Optional[Dict[str, Tuple[Any, Any]]] = None
        prefetched_option_spots: Optional[Dict[str, float]] = None
        if allow_network:
            with self._portfolio_lock():
                snap_data = self.load_portfolio()
                snap_positions = list(snap_data.get("positions", []))
                snap_open_orders = list(snap_data.get("open_orders", []))

            if snap_positions or snap_open_orders:
                provided_quotes = self._batch_fetch_live_quotes(snap_positions, open_orders=snap_open_orders)
            else:
                provided_quotes = {}

            if eff_lifecycle and snap_positions:
                prefetched_corp_actions = {}
                prefetched_option_spots = {}
                today_ref = cur_day or datetime.date.today()
                opt_underlyings = set()
                eq_syms = set()
                for pos in snap_positions:
                    ac = str(pos.get("asset_class") or "Equities")
                    sym = str(pos.get("symbol") or "").strip().upper()
                    if ac == "Options":
                        opt_meta = pos.get("option_meta") or {}
                        exp_str = str(opt_meta.get("expiration") or "").strip()
                        u_sym = str(opt_meta.get("underlying") or sym).strip().upper()
                        try:
                            if exp_str and u_sym and datetime.date.fromisoformat(exp_str) <= today_ref:
                                opt_underlyings.add(u_sym)
                        except Exception:
                            pass
                    elif ac in ("Equities", "Etfs") and sym:
                        eq_syms.add(sym)
                for u_sym in sorted(opt_underlyings):
                    if float(provided_quotes.get(u_sym) or 0.0) > 0:
                        continue
                    try:
                        fi_u = getattr(yf.Ticker(u_sym), "fast_info", None)
                        prefetched_option_spots[u_sym] = float(
                            getattr(fi_u, "last_price", None) or getattr(fi_u, "previous_close", None) or 0.0
                        )
                    except Exception:
                        prefetched_option_spots[u_sym] = 0.0
                for sym in sorted(eq_syms):
                    try:
                        tkr = yf.Ticker(sym)
                        prefetched_corp_actions[sym] = (getattr(tkr, "dividends", None), getattr(tkr, "splits", None))
                    except Exception:
                        prefetched_corp_actions[sym] = (None, None)
        else:
            provided_quotes = quotes or {}

        with self._portfolio_lock():
            data = self.load_portfolio()
            positions = data.get("positions", [])
            open_orders = data.get("open_orders", [])

            eff_sanity = (
                bool(enforce_tick_sanity)
                if enforce_tick_sanity is not None
                else (quotes is None or quote_timestamps is not None)
            )
            sane_quotes, sanity_events, sanity_dirty = self._filter_sane_quotes(
                positions=positions,
                provided_quotes=provided_quotes,
                quote_timestamps=quote_timestamps,
                current_time=current_time,
                enforce_sanity=eff_sanity,
            )
            if sanity_dirty or sanity_events:
                data["positions"] = positions
                if sanity_events:
                    hist_ev = list(data.get("brokerage_events", [])) + sanity_events
                    data["brokerage_events"] = hist_ev[-100:]
                self.save_portfolio(data)

            new_events: List[Dict[str, Any]] = []
            prev_tls_allow = getattr(_MTM_ALLOW_NETWORK_TLS, "allow_network", None)
            _MTM_ALLOW_NETWORK_TLS.allow_network = allow_network
            try:
                if eff_lifecycle:
                    wo_mutated = False
                    if open_orders or positions:
                        wo_events = self._process_working_orders_and_brackets(
                            sane_quotes,
                            current_time=current_time,
                            data=data,
                        )
                        new_events.extend(wo_events)
                        wo_mutated = any(
                            ev.get("event") in (
                                "WORKING_ORDER_FILLED",
                                "WORKING_ORDER_REJECTED",
                                "WORKING_ORDER_DEFERRED",
                                "BRACKET_EXIT",
                            )
                            for ev in wo_events
                        )
                        if wo_mutated:
                            data = self.load_portfolio()
                    lc_events = self._reconcile_real_world_lifecycle(
                        sane_quotes,
                        allow_network_corp_actions=allow_network,
                        current_date=cur_day,
                        prefetched_corp_actions=prefetched_corp_actions,
                        prefetched_option_spots=prefetched_option_spots,
                        data=data,
                    )
                    new_events.extend(lc_events)
                    if any(
                        ev.get("event") in (
                            "OPTION_EXPIRED_ITM",
                            "OPTION_EXPIRED_WORTHLESS",
                            "FORCED_MARGIN_LIQUIDATION",
                        )
                        for ev in lc_events
                    ):
                        data = self.load_portfolio()
                    positions = data.get("positions", [])

                total_unrealized = 0.0
                total_open_value = 0.0

                for pos in positions:
                    qty = pos["quantity"]
                    entry_px = pos["entry_price"]
                    mult = pos["multiplier"]
                    cost_basis = pos["cost_basis"]
                    side = pos["side"]
                    asset_class = pos["asset_class"]

                    curr_px = round(self._resolve_position_live_price(pos, sane_quotes), 2)
                    pos["current_price"] = curr_px

                    # Value & Unrealized PnL calculation
                    if asset_class == "Futures":
                        if side == "BUY":
                            unrealized = (curr_px - entry_px) * qty * mult
                        else:
                            unrealized = (entry_px - curr_px) * qty * mult
                        mkt_val = pos.get("margin_committed", 0.0) + unrealized
                    elif asset_class == "Options":
                        mkt_val = curr_px * qty * mult
                        if side == "BUY":
                            unrealized = mkt_val - cost_basis
                        else:
                            unrealized = cost_basis - mkt_val
                    else:
                        # Equities / Crypto / Bonds
                        mkt_val = curr_px * qty * mult
                        if side == "BUY":
                            unrealized = mkt_val - cost_basis
                        else:
                            unrealized = cost_basis - mkt_val

                    unrealized = round(unrealized, 2)
                    mkt_val = round(max(0.0, mkt_val), 2)
                    pnl_pct = round((unrealized / cost_basis) * 100.0, 2) if cost_basis > 0 else 0.0

                    pos["market_value"] = mkt_val
                    pos["unrealized_pnl"] = unrealized
                    pos["unrealized_pnl_pct"] = pnl_pct

                    total_unrealized += unrealized
                    total_open_value += mkt_val
            finally:
                _MTM_ALLOW_NETWORK_TLS.allow_network = prev_tls_allow

            data["positions"] = positions
            if new_events:
                hist_ev = list(data.get("brokerage_events", [])) + new_events
                data["brokerage_events"] = hist_ev[-100:]
            self._sync_portfolio_totals(data)

            self.save_portfolio(data)
            data["last_lifecycle_events"] = list(new_events)
            return data

    mark_to_market_portfolio = mark_to_market

    def apply_dividend(
        self,
        symbol: str,
        dividend_per_share: float,
        ex_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Apply a cash dividend distribution to open positions:
        - Long positions receive cash: quantity * dividend_per_share.
        - Short positions pay cash: quantity * dividend_per_share.
        Updates cash balance and records provenance ledger receipt.
        """
        sym = (symbol or "").strip().upper()
        div = float(dividend_per_share)
        if div <= 0:
            return {"success": False, "message": "Dividend per share must be positive."}

        with self._portfolio_lock():
            data = self.load_portfolio()
            cash = float(data.get("cash_balance", INITIAL_PORTFOLIO_CASH))
            positions = data.get("positions", [])

            adjusted_positions = []
            total_credited = 0.0
            total_debited = 0.0

            for pos in positions:
                if pos.get("symbol", "").upper() == sym and pos.get("asset_class", "Equities") in ["Equities", "ETFs"]:
                    qty = float(pos.get("quantity", 0.0))
                    side = pos.get("side", "BUY").upper()
                    amt = round(qty * div, 2)
                    if side == "BUY":
                        total_credited += amt
                        pos_action = f"Credited +${amt:,.2f}"
                    else:
                        total_debited += amt
                        pos_action = f"Debited -${amt:,.2f}"

                    pos.setdefault("dividend_history", []).append({
                        "dividend_per_share": div,
                        "ex_date": ex_date or datetime.date.today().isoformat(),
                        "total_amount": amt,
                        "action": pos_action,
                        "applied_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
                    })
                    adjusted_positions.append({
                        "position_id": pos.get("position_id"),
                        "side": side,
                        "quantity": qty,
                        "amount": amt,
                        "action": pos_action
                    })

            net_adjustment = round(total_credited - total_debited, 2)
            new_cash = round(cash + net_adjustment, 2)
            data["cash_balance"] = new_cash
            self.save_portfolio(data)
            self.mark_to_market()

        ledger_id = self.ledger.record(
            tool="PaperTradingEngine.apply_dividend",
            inputs={"symbol": sym, "dividend_per_share": div, "ex_date": ex_date},
            output={"net_cash_adjustment": net_adjustment, "new_cash": new_cash, "affected_count": len(adjusted_positions)},
            source="Corporate Actions Desk",
            ticker=sym
        )

        return {
            "success": True,
            "symbol": sym,
            "dividend_per_share": div,
            "positions_adjusted": adjusted_positions,
            "total_credited_usd": total_credited,
            "total_debited_usd": total_debited,
            "net_cash_adjustment_usd": net_adjustment,
            "new_cash_balance": new_cash,
            "ledger_id": ledger_id
        }

    def apply_stock_split(
        self,
        symbol: str,
        ratio: float
    ) -> Dict[str, Any]:
        """
        Apply a stock split to open equity positions:
        - Position quantity multiplied by ratio (e.g. 2.0 for 2:1, 0.5 for 1:2 reverse).
        - Entry price and current price divided by ratio.
        - Total cost basis preserved unchanged.
        """
        sym = (symbol or "").strip().upper()
        split_ratio = float(ratio)
        if split_ratio <= 0:
            return {"success": False, "message": "Split ratio must be positive."}

        with self._portfolio_lock():
            data = self.load_portfolio()
            positions = data.get("positions", [])
            adjusted_positions = []

            for pos in positions:
                if pos.get("symbol", "").upper() == sym and pos.get("asset_class", "Equities") in ["Equities", "ETFs"]:
                    old_qty = float(pos.get("quantity", 0.0))
                    old_entry = float(pos.get("entry_price", 0.0))
                    new_qty = round(old_qty * split_ratio, 6)
                    new_entry = round(old_entry / split_ratio, 4)

                    pos["quantity"] = new_qty
                    pos["entry_price"] = new_entry
                    if "benchmark_entry_price" in pos and pos["benchmark_entry_price"]:
                        pos["benchmark_entry_price"] = round(float(pos["benchmark_entry_price"]) / split_ratio, 4)
                    if "effective_entry_price" in pos:
                        pos["effective_entry_price"] = round(float(pos["effective_entry_price"]) / split_ratio, 4)
                    if "current_price" in pos:
                        pos["current_price"] = round(float(pos["current_price"]) / split_ratio, 4)

                    pos.setdefault("corporate_actions", []).append({
                        "action": "STOCK_SPLIT",
                        "split_ratio": split_ratio,
                        "old_quantity": old_qty,
                        "new_quantity": new_qty,
                        "old_entry_price": old_entry,
                        "new_entry_price": new_entry,
                        "applied_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
                    })
                    adjusted_positions.append({
                        "position_id": pos.get("position_id"),
                        "old_quantity": old_qty,
                        "new_quantity": new_qty,
                        "old_entry_price": old_entry,
                        "new_entry_price": new_entry
                    })

            self.save_portfolio(data)
            self.mark_to_market()

        ledger_id = self.ledger.record(
            tool="PaperTradingEngine.apply_stock_split",
            inputs={"symbol": sym, "ratio": split_ratio},
            output={"adjusted_positions_count": len(adjusted_positions)},
            source="Corporate Actions Desk",
            ticker=sym
        )

        return {
            "success": True,
            "symbol": sym,
            "split_ratio": split_ratio,
            "adjusted_positions": adjusted_positions,
            "ledger_id": ledger_id
        }

    def apply_short_borrow_cost(
        self,
        days: int = 1,
        annual_borrow_rate: float = 0.03
    ) -> Dict[str, Any]:
        """
        Accrue and deduct short borrow financing costs for all open short positions:
        Borrow Cost = Notional Value * (annual_borrow_rate / 360) * days
        Debits cash balance and tracks cumulative borrow fee per position.
        """
        with self._portfolio_lock():
            data = self.load_portfolio()
            cash = float(data.get("cash_balance", INITIAL_PORTFOLIO_CASH))
            positions = data.get("positions", [])

            total_cost = 0.0
            details = []

            daily_rate = float(annual_borrow_rate) / 360.0

            for pos in positions:
                if pos.get("side", "").upper() == "SELL":
                    qty = float(pos.get("quantity", 0.0))
                    px = float(pos.get("current_price", pos.get("entry_price", 0.0)))
                    mult = float(pos.get("multiplier", 1.0))
                    notional = qty * px * mult
                    cost = round(notional * daily_rate * float(days), 2)
                    total_cost += cost

                    pos["accumulated_borrow_fees"] = round(
                        float(pos.get("accumulated_borrow_fees", 0.0)) + cost, 2
                    )
                    details.append({
                        "position_id": pos.get("position_id"),
                        "symbol": pos.get("symbol"),
                        "notional": notional,
                        "borrow_cost_usd": cost,
                        "days": days,
                        "annual_borrow_rate": annual_borrow_rate
                    })

            total_cost = round(total_cost, 2)
            new_cash = round(cash - total_cost, 2)
            data["cash_balance"] = new_cash
            self.save_portfolio(data)
            self.mark_to_market()

        ledger_id = self.ledger.record(
            tool="PaperTradingEngine.apply_short_borrow_cost",
            inputs={"days": days, "annual_borrow_rate": annual_borrow_rate},
            output={"total_borrow_cost_usd": total_cost, "new_cash": new_cash},
            source="Financing & Margin Desk"
        )

        return {
            "success": True,
            "days": days,
            "annual_borrow_rate": annual_borrow_rate,
            "total_borrow_cost_usd": total_cost,
            "new_cash_balance": new_cash,
            "positions_charged": details,
            "ledger_id": ledger_id
        }

    def reset_portfolio(
        self,
        initial_cash: Optional[float] = None,
        currency: Optional[str] = None
    ) -> Dict[str, Any]:
        """Explicitly reset paper portfolio back to initial cash balance and currency (with backup)."""
        with self._portfolio_lock():
            abs_pf = os.path.normpath(os.path.abspath(self.portfolio_file))
            os.makedirs(os.path.dirname(abs_pf), exist_ok=True)
            self._backup_portfolio_snapshot(abs_pf, tag="pre_reset")
            init_c = float(initial_cash) if initial_cash is not None else self.initial_capital
            curr = (currency or self.currency).strip().upper()
            sym = get_currency_symbol(curr)
            self.initial_capital = init_c
            self.currency = curr
            reset_state = {
                "initial_cash": init_c,
                "cash_balance": init_c,
                "currency": curr,
                "currency_symbol": sym,
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "positions": [],
                "open_orders": [],
                "closed_trades": [],
                "brokerage_events": [],
                "total_invested": 0.0,
                "total_realized_pnl": 0.0,
                "total_unrealized_pnl": 0.0,
                "total_open_value": 0.0,
                "total_equity": init_c,
                "net_return_dollar": 0.0,
                "portfolio_return_pct": 0.0
            }
            self.save_portfolio(reset_state)
            return self._sync_portfolio_totals(reset_state)

    def set_starting_capital(
        self,
        amount: float,
        currency: str = "USD",
        reset_positions: bool = False
    ) -> Dict[str, Any]:
        """Configure starting capital and currency."""
        with self._portfolio_lock():
            amt = float(amount)
            curr = currency.strip().upper()
            self.initial_capital = amt
            self.currency = curr
            if reset_positions:
                return self.reset_portfolio(initial_cash=amt, currency=curr)
            data = self.load_portfolio()
            old_init = float(data.get("initial_cash", amt))
            delta = amt - old_init
            data["initial_cash"] = amt
            data["cash_balance"] = round(float(data.get("cash_balance", amt)) + delta, 2)
            data["currency"] = curr
            data["currency_symbol"] = get_currency_symbol(curr)
            self.save_portfolio(data)
            self.mark_to_market()
            return data

    def get_analytics(
        self,
        benchmark: str = "SPY",
        benchmark_return_pct: Optional[float] = None,
        n_bootstraps: int = 1000,
        confidence_level: float = 0.95,
        random_seed: Optional[int] = None,
        min_trades_threshold: int = 30
    ) -> Dict[str, Any]:
        """
        Calculates execution analytics:
        - Return vs chosen benchmark (SPY/custom) and alpha
        - Max drawdown (% and $)
        - Hit rate %
        - Average win and average loss ($ and %)
        - Mathematical expectancy ($/trade and risk ratio)
        - Number of trades (total, winning, losing, breakeven)
        - Bootstrap confidence intervals for mean PnL, hit rate, and expectancy
        - Explicit warning when fewer than 30 trades are logged
        """
        data = self.load_portfolio()
        closed_trades = data.get("closed_trades", [])
        init_cap = float(data.get("initial_cash", self.initial_capital))
        curr_eq = float(data.get("total_equity", init_cap))

        return TradingAnalytics.calculate_analytics(
            closed_trades=closed_trades,
            initial_capital=init_cap,
            current_equity=curr_eq,
            benchmark=benchmark,
            benchmark_return_pct=benchmark_return_pct,
            n_bootstraps=n_bootstraps,
            confidence_level=confidence_level,
            random_seed=random_seed,
            min_trades_threshold=min_trades_threshold
        )


_ENGINE_INSTANCE: Optional[PaperTradingEngine] = None
_ENGINE_INSTANCES: Dict[str, PaperTradingEngine] = {}


def get_paper_trading_engine(
    real_brokerage_mode: bool = True,
    market_region: str = "US",
) -> PaperTradingEngine:
    """Singleton getter for PaperTradingEngine per market region (`US` USD or `IN` INR)."""
    global _ENGINE_INSTANCE
    reg = (market_region or "US").strip().upper()
    if reg not in ("US", "IN"):
        reg = "US"
    if reg == "US":
        if _ENGINE_INSTANCE is None:
            _ENGINE_INSTANCE = PaperTradingEngine(real_brokerage_mode=real_brokerage_mode, market_region="US")
        return _ENGINE_INSTANCE
    if reg not in _ENGINE_INSTANCES:
        _ENGINE_INSTANCES[reg] = PaperTradingEngine(real_brokerage_mode=real_brokerage_mode, market_region="IN")
    return _ENGINE_INSTANCES[reg]
