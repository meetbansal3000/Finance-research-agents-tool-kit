"""
tools/kite_cli_client.py
Subprocess-backed Python client for Zerodha's official `kite` CLI binary.

Security & Safety Architecture:
1. Never invokes interactive `kite auth login`, `kite tui`, or `kite config show --reveal`.
2. Never reads or prints `config.json`, `KITE_ACCESS_TOKEN`, or `KITE_API_KEY`.
3. Every write (`submit_order`, `cancel_order`, `preview_order`) dry-runs by default
   (`--dry-run`, never `--confirm`).
4. Confirmed live writes (`confirm=True`) are gated by BOTH:
   - Global Kill Switch (`is_kill_switch_active()` -> `TradingKillSwitchError`)
   - Triple-Lock Live Guard (`validate_trading_mode_guard(is_paper=False, base_url="live://kite.zerodha.com", allow_live=self.allow_live)`)
5. Ambiguous confirmed-write failures (`"outcome": "unknown"`) raise `KiteCLIError`
   with `outcome="unknown"` and NEVER auto-retry so duplicate orders cannot occur.
6. Every order preview, submission, cancellation, and ambiguous outcome is recorded
   in `ProvenanceLedger` with HMAC-SHA256 integrity signing.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from tools.broker_client import (
    BaseBrokerClient,
    TradingKillSwitchError,
    is_kill_switch_active,
    validate_trading_mode_guard,
)
from tools.ledger import ProvenanceLedger

logger = logging.getLogger(__name__)

DEFAULT_KITE_LEDGER = ProvenanceLedger(run_id="kite_cli_client")
KITE_LIVE_GUARD_URL = "live://kite.zerodha.com"

_VALID_SEGMENTS = {"equity", "commodity"}
_VALID_EXCHANGES = {"NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD", "NCO"}
_VALID_PRODUCTS = {"CNC", "NRML", "MIS", "MTF", "BO", "CO"}
_VALID_VALIDITIES = {"DAY", "IOC", "TTL"}
_VALID_INTERVALS = {
    "minute",
    "3minute",
    "5minute",
    "10minute",
    "15minute",
    "30minute",
    "60minute",
    "day",
}
_VALID_VARIETIES = {"regular", "amo", "co", "iceberg", "auction"}
_ORDER_TYPE_MAP = {
    "market": "MARKET",
    "limit": "LIMIT",
    "sl": "SL",
    "stop": "SL",
    "sl-m": "SL-M",
    "stop_market": "SL-M",
}
_VALIDITY_MAP = {
    "day": "DAY",
    "ioc": "IOC",
    "ttl": "TTL",
}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_TRADINGSYMBOL_RE = re.compile(r"^[A-Z0-9&._-]{1,40}$")
_UNDERLYING_RE = re.compile(r"^[A-Z0-9&._-]{1,32}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_EXPIRY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STATUS_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class KiteCLIError(RuntimeError):
    """Structured error raised when a `kite` CLI invocation fails or is refused."""

    def __init__(
        self,
        error_type: str,
        message: str,
        outcome: Optional[str] = None,
        exit_code: int = 1,
    ) -> None:
        self.error_type = str(error_type or "KiteCLIError")
        self.message = str(message or "")
        self.outcome = outcome
        self.exit_code = int(exit_code)
        detail = f"[{self.error_type}] {self.message}"
        if self.outcome:
            detail = f"{detail} (outcome={self.outcome})"
        super().__init__(detail)

    @property
    def is_auth_error(self) -> bool:
        """True when the error indicates missing or expired Kite authentication."""
        return self.error_type in {"MissingSession", "TokenException"}

    @property
    def is_outcome_unknown(self) -> bool:
        """True when a confirmed write may have been applied on Kite's OMS."""
        return self.outcome == "unknown"


class KiteCLIClient(BaseBrokerClient):
    """
    Python wrapper over the official `kite` CLI (`zerodha/kite-cli`).

    Subclasses `BaseBrokerClient` for unified multi-broker interoperability while
    exposing full Indian-market read, options, historical, margin, and dry-run
    order capabilities.
    """

    def __init__(
        self,
        binary_path: Optional[str] = None,
        config_path: Optional[str] = None,
        allow_live: bool = False,
        ledger: Optional[ProvenanceLedger] = None,
        timeout: float = 15.0,
    ) -> None:
        self._explicit_binary_path = binary_path
        self.config_path = config_path
        self.allow_live = bool(allow_live)
        self.ledger = ledger or DEFAULT_KITE_LEDGER
        self.default_timeout = float(timeout)

    @staticmethod
    def _candidate_binary_paths() -> List[str]:
        """Return ordered candidate locations for the `kite` binary."""
        candidates: List[str] = []

        env_bin = os.environ.get("KITE_CLI_BIN", "").strip()
        if env_bin:
            candidates.append(env_bin)

        env_path = os.environ.get("KITE_CLI_PATH", "").strip()
        if env_path:
            candidates.append(env_path)

        which_bin = shutil.which("kite")
        if which_bin:
            candidates.append(which_bin)

        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            candidates.append(os.path.join(local_appdata, "kite", "kite.exe"))
            candidates.append(os.path.join(local_appdata, "Programs", "kite", "kite.exe"))

        user_profile = os.environ.get("USERPROFILE", "").strip() or os.path.expanduser("~")
        if user_profile:
            candidates.append(os.path.join(user_profile, ".local", "bin", "kite.exe"))
            candidates.append(os.path.join(user_profile, ".cargo", "bin", "kite.exe"))
            candidates.append(os.path.join(user_profile, ".local", "bin", "kite"))
            candidates.append(os.path.join(user_profile, ".cargo", "bin", "kite"))

        seen = set()
        unique: List[str] = []
        for path in candidates:
            norm = os.path.normcase(os.path.abspath(path))
            if norm not in seen:
                seen.add(norm)
                unique.append(path)
        return unique

    def find_binary(self) -> Optional[str]:
        """Discover the `kite` CLI executable on disk without executing it."""
        if self._explicit_binary_path:
            return self._explicit_binary_path if os.path.isfile(self._explicit_binary_path) else None

        for candidate in self._candidate_binary_paths():
            if candidate and os.path.isfile(candidate):
                return candidate
        return None

    def is_installed(self) -> bool:
        """Return True if a usable `kite` CLI binary is discovered."""
        return self.find_binary() is not None

    @staticmethod
    def _validate_no_flag_or_ctrl(name: str, value: Any) -> str:
        raw = str(value if value is not None else "").strip()
        if not raw:
            raise KiteCLIError("InvalidInput", f"{name} must not be empty.", exit_code=2)
        if raw.startswith("-") or _CONTROL_CHARS_RE.search(raw):
            raise KiteCLIError("InvalidInput", f"Invalid {name}: {value!r}", exit_code=2)
        return raw

    @staticmethod
    def _validate_regex(name: str, value: Any, pattern: re.Pattern[str], *, upper: bool = False) -> str:
        raw = str(value if value is not None else "").strip()
        if upper:
            raw = raw.upper()
        if not raw or raw.startswith("-") or _CONTROL_CHARS_RE.search(raw) or not pattern.fullmatch(raw):
            raise KiteCLIError("InvalidInput", f"Invalid {name}: {value!r}", exit_code=2)
        return raw

    @staticmethod
    def _validate_exchange(exchange: Any) -> str:
        clean = str(exchange if exchange is not None else "").strip().upper()
        if clean not in _VALID_EXCHANGES:
            raise KiteCLIError("InvalidInput", f"Unsupported exchange: {exchange!r}", exit_code=2)
        return clean

    @staticmethod
    def _validate_positive_qty(quantity: Any) -> int:
        if isinstance(quantity, bool):
            raise KiteCLIError("InvalidInput", "Order quantity must be a positive integer.", exit_code=2)
        try:
            fval = float(quantity)
        except (TypeError, ValueError) as exc:
            raise KiteCLIError("InvalidInput", "Order quantity must be a positive integer.", exit_code=2) from exc
        if not math.isfinite(fval) or fval <= 0 or not fval.is_integer():
            raise KiteCLIError("InvalidInput", "Order quantity must be a positive integer.", exit_code=2)
        return int(fval)

    @staticmethod
    def _validate_optional_positive_price(name: str, value: Any) -> Optional[float]:
        if value is None:
            return None
        if isinstance(value, bool):
            raise KiteCLIError("InvalidInput", f"{name} must be a finite positive number.", exit_code=2)
        try:
            fval = float(value)
        except (TypeError, ValueError) as exc:
            raise KiteCLIError("InvalidInput", f"{name} must be a finite positive number.", exit_code=2) from exc
        if not math.isfinite(fval) or fval <= 0:
            raise KiteCLIError("InvalidInput", f"{name} must be a finite positive number.", exit_code=2)
        return fval

    @staticmethod
    def _validate_args_safe(args: Sequence[str], *, is_confirmed_write: bool = False) -> None:
        """Reject forbidden interactive, credential-revealing, or unconfirmed live-write flags."""
        raw_tokens = [str(tok) for tok in args if str(tok).strip()]
        if any(_CONTROL_CHARS_RE.search(tok) for tok in raw_tokens):
            raise KiteCLIError(
                "InvalidInput",
                "Control characters are forbidden in kite CLI arguments.",
                exit_code=2,
            )
        tokens = [tok.strip().lower() for tok in raw_tokens]
        if not tokens:
            raise KiteCLIError(
                "ForbiddenCommand",
                "Empty command would launch interactive `kite` TUI, which is forbidden.",
                exit_code=2,
            )

        non_flag_tokens = [tok for tok in tokens if not tok.startswith("-")]
        if non_flag_tokens and non_flag_tokens[0] == "tui":
            raise KiteCLIError(
                "ForbiddenCommand",
                "Interactive `kite tui` is forbidden.",
                exit_code=2,
            )
        if len(non_flag_tokens) >= 2 and non_flag_tokens[0] == "stream" and non_flag_tokens[1] == "tui":
            raise KiteCLIError(
                "ForbiddenCommand",
                "Interactive `kite stream tui` is forbidden.",
                exit_code=2,
            )
        if len(non_flag_tokens) >= 2 and non_flag_tokens[0] == "auth" and non_flag_tokens[1] == "login":
            raise KiteCLIError(
                "ForbiddenCommand",
                "`kite auth login` must be run directly by the user in their terminal.",
                exit_code=2,
            )
        for tok in tokens:
            if tok == "--reveal" or tok.startswith("--reveal="):
                raise KiteCLIError(
                    "ForbiddenCommand",
                    "Revealing credentials via `--reveal` is forbidden.",
                    exit_code=2,
                )
            if not is_confirmed_write and (
                tok == "--confirm" or tok.startswith("--confirm=") or tok == "--dry-run=false"
            ):
                raise KiteCLIError(
                    "ForbiddenCommand",
                    f"Flag `{tok}` is forbidden without confirmed live-write authorization.",
                    exit_code=2,
                )

    def _build_command(self, args: Sequence[str], *, use_json: bool = True) -> List[str]:
        binary = self.find_binary()
        if not binary:
            raise KiteCLIError(
                "BinaryNotFound",
                "kite CLI binary not found. Install official binary from zerodha/kite-cli.",
                exit_code=127,
            )
        cmd = [binary]
        if use_json:
            cmd.append("--json")
        if self.config_path:
            cmd.extend(["--config", self.config_path])
        cmd.extend(str(a) for a in args)
        return cmd

    def _run(
        self,
        args: Sequence[str],
        timeout: float = 15.0,
        *,
        allow_exit_1_json: bool = False,
        is_confirmed_write: bool = False,
    ) -> Any:
        """
        Execute a `kite --json ...` command safely with stdin disconnected.

        Parses exit codes (0 = success, 1 = runtime/API error, 2 = usage error)
        and structured JSON errors `{"ok": false, "error": {"type", "message", "outcome"}}`.
        """
        self._validate_args_safe(args, is_confirmed_write=is_confirmed_write)
        cmd = self._build_command(args, use_json=True)
        effective_timeout = float(timeout if timeout is not None else self.default_timeout)

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise KiteCLIError(
                "TimeoutError",
                f"kite CLI command timed out after {effective_timeout:.1f}s.",
                outcome="unknown" if is_confirmed_write else None,
                exit_code=1,
            ) from exc
        except OSError as exc:
            raise KiteCLIError(
                "ExecutionError",
                f"Failed to execute kite CLI: {exc}",
                exit_code=1,
            ) from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()

        if proc.returncode == 2:
            raise KiteCLIError(
                "UsageError",
                stderr or stdout or "Invalid kite CLI usage (exit code 2).",
                exit_code=2,
            )

        parsed: Any = None
        if stdout:
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError as exc:
                if proc.returncode == 0:
                    raise KiteCLIError(
                        "InvalidJSON",
                        f"Failed to parse JSON output from kite CLI: {exc}",
                        exit_code=1,
                    ) from exc
                raise KiteCLIError(
                    "KiteCLIError",
                    stderr or stdout or f"kite CLI failed with exit code {proc.returncode}.",
                    outcome="unknown" if is_confirmed_write else None,
                    exit_code=proc.returncode,
                ) from exc

        if isinstance(parsed, dict) and parsed.get("ok") is False and isinstance(parsed.get("error"), dict):
            err_obj = parsed["error"]
            raise KiteCLIError(
                error_type=str(err_obj.get("type") or "KiteError"),
                message=str(err_obj.get("message") or stderr or "Unknown Kite CLI error"),
                outcome=err_obj.get("outcome"),
                exit_code=proc.returncode or 1,
            )

        if proc.returncode != 0:
            if allow_exit_1_json and proc.returncode == 1 and isinstance(parsed, dict):
                return parsed
            raise KiteCLIError(
                "KiteCLIError",
                stderr or stdout or f"kite CLI exited with code {proc.returncode}.",
                outcome="unknown" if is_confirmed_write else None,
                exit_code=proc.returncode,
            )

        return {} if parsed is None else parsed

    # -------------------------------------------------------------------------
    # DIAGNOSTICS & ACCOUNT / PORTFOLIO READS
    # -------------------------------------------------------------------------

    def version(self) -> Optional[str]:
        """Return installed `kite` semantic version string, or None if unavailable."""
        binary = self.find_binary()
        if not binary:
            return None
        try:
            proc = subprocess.run(
                [binary, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=min(5.0, self.default_timeout),
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        text = (proc.stdout or proc.stderr or "").strip()
        match = re.search(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b", text)
        return match.group(1) if match else (text or None)

    def doctor(self, no_live: bool = False) -> Dict[str, Any]:
        """
        Inspect installation, config path, redacted auth presence, and API reachability.
        Returns a structured dict even when exit code is 1 (e.g., not logged in yet).
        """
        if not self.is_installed():
            return {
                "ok": False,
                "installed": False,
                "version": None,
                "auth": {
                    "user_id": {"present": False, "value": None},
                    "access_token": {"present": False, "value": None},
                },
                "api": {"checked": False, "reason": "binary not installed"},
                "setup": ["Install kite CLI binary from zerodha/kite-cli"],
            }

        args = ["doctor", "--no-live"] if no_live else ["doctor"]
        res = self._run(args, allow_exit_1_json=True)
        if isinstance(res, dict):
            res.setdefault("installed", True)
            return res
        return {"ok": False, "installed": True, "raw": res}

    def get_profile(self) -> Dict[str, Any]:
        """Fetch logged-in Zerodha Kite user profile."""
        res = self._run(["user", "profile"])
        return res if isinstance(res, dict) else {"data": res}

    def get_margins(self, segment: Optional[str] = None) -> Dict[str, Any]:
        """Fetch available funds and margins for all segments or `equity`/`commodity`."""
        args = ["user", "margins"]
        if segment is not None:
            seg = str(segment).strip().lower()
            if seg not in _VALID_SEGMENTS:
                raise KiteCLIError("InvalidInput", f"Unsupported margin segment: {segment!r}", exit_code=2)
            args.extend(["--segment", seg])
        res = self._run(args)
        return res if isinstance(res, dict) else {"data": res}

    def get_account(self) -> Dict[str, Any]:
        """
        BaseBrokerClient contract: return normalized INR equity/commodity account balance.
        Degrades gracefully when unauthenticated or when `kite` is not installed.
        """
        if not self.is_installed():
            return {
                "broker": "Zerodha Kite",
                "status": "NOT_INSTALLED",
                "currency": "INR",
                "equity_inr": 0.0,
                "equity_available_inr": 0.0,
                "commodity_inr": 0.0,
                "commodity_available_inr": 0.0,
                "total_balance_inr": 0.0,
                "configured": False,
            }

        try:
            margins = self.get_margins()
        except KiteCLIError as exc:
            status = "UNAUTHENTICATED" if exc.is_auth_error else "CONNECTION_ERROR"
            return {
                "broker": "Zerodha Kite",
                "status": status,
                "currency": "INR",
                "equity_inr": 0.0,
                "equity_available_inr": 0.0,
                "commodity_inr": 0.0,
                "commodity_available_inr": 0.0,
                "total_balance_inr": 0.0,
                "configured": False,
                "error_type": exc.error_type,
                "error": exc.message,
            }

        equity = margins.get("equity") or {}
        commodity = margins.get("commodity") or {}

        eq_avail = equity.get("available") or {}
        eq_net = float(equity.get("net") or 0.0)
        eq_cash = float(eq_avail.get("live_balance", eq_avail.get("cash", eq_net)) or 0.0)

        com_avail = commodity.get("available") or {}
        com_net = float(commodity.get("net") or 0.0)
        com_cash = float(com_avail.get("live_balance", com_avail.get("cash", com_net)) or 0.0)

        return {
            "broker": "Zerodha Kite",
            "status": "ACTIVE",
            "currency": "INR",
            "equity_inr": eq_net,
            "equity_available_inr": eq_cash,
            "commodity_inr": com_net,
            "commodity_available_inr": com_cash,
            "total_balance_inr": eq_net + com_net,
            "equity": equity,
            "commodity": commodity,
            "configured": True,
        }

    def get_holdings(self, mtf_only: bool = False) -> List[Dict[str, Any]]:
        """Fetch long-term DEMAT holdings (optionally filtered to MTF holdings)."""
        args = ["portfolio", "holdings"]
        if mtf_only:
            args.append("--mtf")
        res = self._run(args)
        return res if isinstance(res, list) else []

    def get_positions_raw(
        self,
        group_by: Optional[str] = None,
        include_groups: bool = False,
    ) -> Dict[str, Any]:
        """Fetch full Kite positions payload (`net`, `day`, and optional `groups`)."""
        args = ["portfolio", "positions"]
        effective_group_by = group_by
        if include_groups and not effective_group_by:
            effective_group_by = "underlying"
        if effective_group_by:
            args.extend(["--group-by", str(effective_group_by)])
        if include_groups:
            args.append("--include-groups")
        res = self._run(args)
        return res if isinstance(res, dict) else {"net": [], "day": []}

    def get_positions(self) -> List[Dict[str, Any]]:
        """BaseBrokerClient contract: return normalized list of net positions."""
        raw = self.get_positions_raw()
        net_rows = raw.get("net") or []
        normalized: List[Dict[str, Any]] = []
        for row in net_rows:
            if not isinstance(row, dict):
                continue
            exch = str(row.get("exchange") or "NSE")
            tsym = str(row.get("tradingsymbol") or "")
            qty = float(row.get("quantity") or 0.0)
            avg_px = float(row.get("average_price") or 0.0)
            last_px = float(row.get("last_price") or 0.0)
            side = "LONG" if qty > 0 else ("SHORT" if qty < 0 else "FLAT")
            normalized.append(
                {
                    "symbol": f"{exch}:{tsym}" if tsym else "",
                    "exchange": exch,
                    "tradingsymbol": tsym,
                    "product": row.get("product"),
                    "quantity": qty,
                    "side": side,
                    "average_price": avg_px,
                    "last_price": last_px,
                    "market_value_inr": qty * last_px,
                    "pnl": float(row.get("pnl") or 0.0),
                    "unrealised": float(row.get("unrealised") or 0.0),
                    "realised": float(row.get("realised") or 0.0),
                    "currency": "INR",
                    "raw": row,
                }
            )
        return normalized

    def get_portfolio_summary(self) -> Dict[str, Any]:
        """Fetch computed Kite equity totals, top movers, open counts, and margin."""
        res = self._run(["portfolio", "summary"])
        return res if isinstance(res, dict) else {"data": res}

    def get_orders(
        self,
        status: Optional[str] = None,
        tradingsymbol: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch today's order book, optionally filtered by status or tradingsymbol."""
        args = ["orders", "list"]
        if status is not None and str(status).strip():
            args.extend(["--status", self._validate_regex("status", status, _STATUS_RE)])
        if tradingsymbol is not None and str(tradingsymbol).strip():
            args.extend(["--tradingsymbol", self._validate_regex("tradingsymbol", tradingsymbol, _TRADINGSYMBOL_RE, upper=True)])
        res = self._run(args)
        return res if isinstance(res, list) else []

    def get_order_history(self, order_id: str) -> List[Dict[str, Any]]:
        """Fetch status history for a specific order ID."""
        clean_id = self._validate_regex("order_id", order_id, _ORDER_ID_RE)
        res = self._run(["orders", "get", clean_id])
        return res if isinstance(res, list) else []

    def get_trades(self, order_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch today's executed trades (optionally scoped to one order ID)."""
        args = ["orders", "trades"]
        if order_id is not None and str(order_id).strip():
            args.extend(["--order-id", self._validate_regex("order_id", order_id, _ORDER_ID_RE)])
        res = self._run(args)
        return res if isinstance(res, list) else []

    def get_gtts(self) -> List[Dict[str, Any]]:
        """Fetch active Good Till Triggered (GTT) orders."""
        res = self._run(["gtt", "list"])
        return res if isinstance(res, list) else []

    def get_alerts(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch server-side Kite price alerts."""
        args = ["alerts", "list"]
        if status is not None and str(status).strip():
            args.extend(["--status", self._validate_regex("status", status, _STATUS_RE)])
        res = self._run(args)
        return res if isinstance(res, list) else []

    def get_mf_holdings(self) -> List[Dict[str, Any]]:
        """Fetch DEMAT mutual fund holdings."""
        res = self._run(["mf", "holdings"])
        return res if isinstance(res, list) else []

    def get_mf_sips(self) -> List[Dict[str, Any]]:
        """Fetch active and paused mutual fund SIPs."""
        res = self._run(["mf", "sips"])
        return res if isinstance(res, list) else []

    def get_mf_orders(self) -> List[Dict[str, Any]]:
        """Fetch mutual fund orders from the last 7 days."""
        res = self._run(["mf", "orders"])
        return res if isinstance(res, list) else []

    # -------------------------------------------------------------------------
    # INSTRUMENTS, MARKET DATA, OPTIONS & HISTORICAL CANDLES
    # -------------------------------------------------------------------------

    def search_instruments(
        self,
        query: str,
        exchange: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Search Kite's local instrument master cache (offline-capable once cached)."""
        clean_query = self._validate_no_flag_or_ctrl("query", query)
        safe_limit = self._validate_positive_qty(limit)
        args = ["market", "search", clean_query, "--limit", str(safe_limit)]
        if exchange is not None and str(exchange).strip():
            args.extend(["--exchange", self._validate_exchange(exchange)])
        res = self._run(args)
        return res if isinstance(res, dict) else {"query": clean_query, "exchange": exchange, "matches": []}

    def resolve_instrument(
        self,
        symbol: str,
        exchange: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Resolve a symbol or `EXCHANGE:SYMBOL` to instrument_token and metadata."""
        clean_symbol = self._validate_no_flag_or_ctrl("symbol", symbol)
        safe_limit = self._validate_positive_qty(limit)
        args = ["market", "resolve", clean_symbol, "--limit", str(safe_limit)]
        if exchange is not None and str(exchange).strip():
            args.extend(["--exchange", self._validate_exchange(exchange)])
        res = self._run(args, allow_exit_1_json=True)
        return res if isinstance(res, dict) else {"symbol": clean_symbol, "exchange": exchange, "matches": []}

    @staticmethod
    def _normalize_instruments_arg(instruments: Union[str, Sequence[str]]) -> List[str]:
        if isinstance(instruments, str):
            raw_items = [instruments.strip()] if instruments.strip() else []
        else:
            raw_items = [str(i).strip() for i in instruments if str(i).strip()]
        if not raw_items:
            raise KiteCLIError("InvalidInput", "At least one EXCHANGE:TRADINGSYMBOL instrument is required.", exit_code=2)
        return [KiteCLIClient._validate_no_flag_or_ctrl("instrument", item) for item in raw_items]

    def get_ltp(self, instruments: Union[str, Sequence[str]]) -> Dict[str, Any]:
        """Fetch last traded prices for up to 1000 instruments."""
        items = self._normalize_instruments_arg(instruments)
        res = self._run(["market", "ltp", *items])
        return res if isinstance(res, dict) else {}

    def get_ohlc(self, instruments: Union[str, Sequence[str]]) -> Dict[str, Any]:
        """Fetch OHLC + LTP snapshots for up to 1000 instruments."""
        items = self._normalize_instruments_arg(instruments)
        res = self._run(["market", "ohlc", *items])
        return res if isinstance(res, dict) else {}

    def get_quote(self, instruments: Union[str, Sequence[str]]) -> Dict[str, Any]:
        """Fetch full market quotes (including 5-level depth and OI) for up to 500 instruments."""
        items = self._normalize_instruments_arg(instruments)
        res = self._run(["market", "quote", *items])
        return res if isinstance(res, dict) else {}

    def get_option_chain(
        self,
        underlying: str,
        expiry: Optional[str] = None,
        strikes: int = 10,
    ) -> Dict[str, Any]:
        """Fetch live NFO/BFO option chain around spot with window PCR."""
        clean_underlying = self._validate_regex("underlying", underlying, _UNDERLYING_RE, upper=True)
        safe_strikes = self._validate_positive_qty(strikes)
        args = ["options", "chain", clean_underlying, "--strikes", str(safe_strikes)]
        if expiry is not None and str(expiry).strip():
            clean_expiry = self._validate_regex("expiry", expiry, _EXPIRY_RE)
            args.extend(["--expiry", clean_expiry])
        res = self._run(args, timeout=20.0)
        return res if isinstance(res, dict) else {}

    def get_historical_candles(
        self,
        instrument_token: Union[int, str],
        interval: str,
        from_dt: str,
        to_dt: str,
        oi: bool = False,
        continuous: bool = False,
    ) -> Dict[str, Any]:
        """Fetch historical OHLCV candles for an instrument_token."""
        iv = str(interval).strip().lower()
        if iv not in _VALID_INTERVALS:
            raise KiteCLIError(
                "InvalidInput",
                f"Unsupported interval {interval!r}; expected one of {sorted(_VALID_INTERVALS)}.",
                exit_code=2,
            )
        args = [
            "historical",
            "candles",
            "--instrument-token",
            str(instrument_token),
            "--interval",
            iv,
            "--from",
            str(from_dt),
            "--to",
            str(to_dt),
        ]
        if oi:
            args.append("--oi")
        if continuous:
            args.append("--continuous")
        res = self._run(args, timeout=20.0)
        return res if isinstance(res, dict) else {"candles": []}

    # -------------------------------------------------------------------------
    # MARGINS & STATUTORY CHARGES
    # -------------------------------------------------------------------------

    def calculate_order_margins(
        self,
        orders: Sequence[Dict[str, Any]],
        compact: bool = False,
    ) -> Any:
        """Calculate per-order margin requirements for a list of Kite order payloads."""
        args = ["margins", "orders", "--input-json", json.dumps(list(orders))]
        if compact:
            args.append("--compact")
        return self._run(args)

    def calculate_basket_margins(
        self,
        orders: Sequence[Dict[str, Any]],
        consider_positions: bool = True,
        compact: bool = False,
    ) -> Any:
        """Calculate spread/basket margin requirements (optionally considering open positions)."""
        args = ["margins", "basket", "--input-json", json.dumps(list(orders))]
        if consider_positions:
            args.append("--consider-positions")
        if compact:
            args.append("--compact")
        return self._run(args)

    def calculate_order_charges(self, orders: Sequence[Dict[str, Any]]) -> Any:
        """Calculate virtual contract note & Indian statutory charges (STT, stamp, SEBI, GST)."""
        args = ["margins", "charges", "--input-json", json.dumps(list(orders))]
        return self._run(args)

    # -------------------------------------------------------------------------
    # SAFE WRITE / DRY-RUN METHODS
    # -------------------------------------------------------------------------

    @staticmethod
    def _build_place_order_args(
        *,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        order_type: str,
        quantity: int,
        product: str = "CNC",
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        validity: str = "DAY",
        variety: str = "regular",
        market_protection: Optional[int] = None,
        tag: Optional[str] = None,
        confirm: bool = False,
    ) -> List[str]:
        clean_variety = str(variety or "regular").strip().lower()
        if clean_variety not in _VALID_VARIETIES:
            raise KiteCLIError("InvalidInput", f"Unsupported variety: {variety!r}", exit_code=2)

        clean_exchange = KiteCLIClient._validate_exchange(exchange)
        clean_symbol = KiteCLIClient._validate_regex("tradingsymbol", tradingsymbol, _TRADINGSYMBOL_RE, upper=True)
        clean_side = str(transaction_type).strip().upper()
        if clean_side not in {"BUY", "SELL"}:
            raise KiteCLIError("InvalidInput", f"Unsupported transaction_type: {transaction_type!r}", exit_code=2)

        raw_otype = str(order_type).strip()
        clean_otype = _ORDER_TYPE_MAP.get(raw_otype.lower(), raw_otype.upper())
        if clean_otype not in {"MARKET", "LIMIT", "SL", "SL-M"}:
            raise KiteCLIError("InvalidInput", f"Unsupported order_type: {order_type!r}", exit_code=2)

        clean_qty = KiteCLIClient._validate_positive_qty(quantity)

        clean_product = str(product or "CNC").strip().upper()
        if clean_product not in _VALID_PRODUCTS:
            raise KiteCLIError("InvalidInput", f"Unsupported product: {product!r}", exit_code=2)

        clean_validity = _VALIDITY_MAP.get(str(validity or "DAY").strip().lower(), str(validity).strip().upper())
        if clean_validity not in _VALID_VALIDITIES:
            raise KiteCLIError("InvalidInput", f"Unsupported validity: {validity!r}", exit_code=2)

        clean_price = KiteCLIClient._validate_optional_positive_price("price", price)
        clean_trigger = KiteCLIClient._validate_optional_positive_price("trigger_price", trigger_price)

        args = [
            "orders",
            "place",
            "--variety",
            clean_variety,
            "--exchange",
            clean_exchange,
            "--tradingsymbol",
            clean_symbol,
            "--transaction-type",
            clean_side,
            "--order-type",
            clean_otype,
            "--quantity",
            str(clean_qty),
            "--product",
            clean_product,
            "--validity",
            clean_validity,
        ]
        if clean_price is not None:
            args.extend(["--price", str(clean_price)])
        if clean_trigger is not None:
            args.extend(["--trigger-price", str(clean_trigger)])

        effective_mp = market_protection
        if clean_otype in {"MARKET", "SL-M"} and effective_mp is None:
            effective_mp = -1
        if effective_mp is not None:
            if isinstance(effective_mp, bool):
                raise KiteCLIError("InvalidInput", "market_protection must be an integer.", exit_code=2)
            args.extend(["--market-protection", str(int(effective_mp))])

        if tag is not None and str(tag) != "":
            clean_tag = KiteCLIClient._validate_regex("tag", tag, _TAG_RE)
            args.extend(["--tag", clean_tag])

        args.append("--confirm" if confirm else "--dry-run")
        return args

    def preview_order(
        self,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        order_type: str,
        quantity: int,
        product: str = "CNC",
        price: Optional[float] = None,
        trigger_price: Optional[float] = None,
        validity: str = "DAY",
        variety: str = "regular",
        market_protection: Optional[int] = None,
        tag: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Dry-run an order via `kite --json orders place --dry-run`.
        NEVER passes `--confirm`, and records the preview receipt in `ProvenanceLedger`.
        """
        args = self._build_place_order_args(
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            order_type=order_type,
            quantity=quantity,
            product=product,
            price=price,
            trigger_price=trigger_price,
            validity=validity,
            variety=variety,
            market_protection=market_protection,
            tag=tag,
            confirm=False,
        )
        res = self._run(args)
        payload = dict(res) if isinstance(res, dict) else {"raw": res}
        ticker = f"{str(exchange).strip().upper()}:{str(tradingsymbol).strip().upper()}"
        ledger_id = self.ledger.record(
            tool="KiteCLIClient.preview_order",
            inputs={
                "exchange": str(exchange).strip().upper(),
                "tradingsymbol": str(tradingsymbol).strip().upper(),
                "transaction_type": str(transaction_type).strip().upper(),
                "order_type": str(order_type).strip().upper(),
                "quantity": int(quantity),
                "product": str(product).strip().upper(),
                "price": price,
                "trigger_price": trigger_price,
                "validity": validity,
                "variety": variety,
                "dry_run": True,
            },
            output=copy.deepcopy(payload),
            source="Zerodha Kite CLI (Dry-Run)",
            ticker=ticker,
            currency="INR",
            notes=f"DRY_RUN order preview: {transaction_type} {quantity} {ticker}",
        )
        payload["provenance_ledger_id"] = ledger_id
        return payload

    def submit_order(
        self,
        symbol: str,
        quantity: float,
        side: str,
        order_type: str = "market",
        price: Optional[float] = None,
        asset_class: str = "Equities",
        time_in_force: str = "day",
        *,
        exchange: str = "NSE",
        product: str = "CNC",
        variety: str = "regular",
        trigger_price: Optional[float] = None,
        market_protection: Optional[int] = None,
        tag: Optional[str] = None,
        confirm: bool = False,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        BaseBrokerClient-compatible order execution with dry-run default and triple-lock live guard.

        1. Checks `is_kill_switch_active()` first (raises `TradingKillSwitchError`).
        2. When `confirm=False` (default), runs `--dry-run` preview and returns `(True, "DRY_RUN preview ...", payload)`.
        3. When `confirm=True`, enforces `validate_trading_mode_guard(is_paper=False, base_url="live://kite.zerodha.com", allow_live=self.allow_live)` BEFORE passing `--confirm`.
        4. Explicitly preserves `"outcome": "unknown"` errors without retrying, and logs every call in `ProvenanceLedger`.
        """
        killed, kill_reason = is_kill_switch_active()
        if killed:
            logger.critical("Kite order blocked by global kill switch: %s", kill_reason)
            raise TradingKillSwitchError(kill_reason)

        raw_sym = str(symbol or "").strip().upper()
        if ":" in raw_sym:
            exch_part, tsym_part = raw_sym.split(":", 1)
            resolved_exchange = exch_part.strip() or str(exchange).strip().upper()
            resolved_symbol = tsym_part.strip()
        else:
            resolved_exchange = str(exchange).strip().upper()
            resolved_symbol = raw_sym

        if not resolved_symbol:
            raise KiteCLIError("InvalidInput", "Order symbol must not be empty.", exit_code=2)

        resolved_exchange = self._validate_exchange(resolved_exchange)
        resolved_symbol = self._validate_regex("tradingsymbol", resolved_symbol, _TRADINGSYMBOL_RE, upper=True)
        qty_int = self._validate_positive_qty(quantity)

        kite_side = str(side or "").strip().upper()
        kite_otype = _ORDER_TYPE_MAP.get(str(order_type).strip().lower(), str(order_type).strip().upper())
        kite_tif = _VALIDITY_MAP.get(str(time_in_force).strip().lower(), str(time_in_force).strip().upper())
        ticker = f"{resolved_exchange}:{resolved_symbol}"

        if not confirm:
            payload = self.preview_order(
                exchange=resolved_exchange,
                tradingsymbol=resolved_symbol,
                transaction_type=kite_side,
                order_type=kite_otype,
                quantity=qty_int,
                product=product,
                price=price,
                trigger_price=trigger_price,
                validity=kite_tif,
                variety=variety,
                market_protection=market_protection,
                tag=tag,
            )
            return True, f"DRY_RUN preview: {kite_side} {qty_int} {ticker} ({kite_otype})", payload

        validate_trading_mode_guard(
            is_paper=False,
            base_url=KITE_LIVE_GUARD_URL,
            allow_live=self.allow_live,
        )

        args = self._build_place_order_args(
            exchange=resolved_exchange,
            tradingsymbol=resolved_symbol,
            transaction_type=kite_side,
            order_type=kite_otype,
            quantity=qty_int,
            product=product,
            price=price,
            trigger_price=trigger_price,
            validity=kite_tif,
            variety=variety,
            market_protection=market_protection,
            tag=tag,
            confirm=True,
        )

        inputs = {
            "exchange": resolved_exchange,
            "tradingsymbol": resolved_symbol,
            "transaction_type": kite_side,
            "order_type": kite_otype,
            "quantity": qty_int,
            "product": str(product).strip().upper(),
            "price": price,
            "trigger_price": trigger_price,
            "validity": kite_tif,
            "variety": variety,
            "asset_class": asset_class,
            "confirm": True,
        }

        try:
            res = self._run(args, is_confirmed_write=True)
        except KiteCLIError as exc:
            self.ledger.record(
                tool="KiteCLIClient.submit_order",
                inputs=inputs,
                output={
                    "ok": False,
                    "error_type": exc.error_type,
                    "message": exc.message,
                    "outcome": exc.outcome,
                    "exit_code": exc.exit_code,
                },
                source="Zerodha Kite CLI (Live)",
                ticker=ticker,
                currency="INR",
                notes=(
                    f"Confirmed order FAILED with outcome={exc.outcome}; check `kite orders list` before retrying"
                    if exc.is_outcome_unknown
                    else f"Confirmed order rejected: {exc.error_type}: {exc.message}"
                ),
            )
            raise

        payload = dict(res) if isinstance(res, dict) else {"raw": res}
        order_id = payload.get("order_id", "N/A")
        ledger_id = self.ledger.record(
            tool="KiteCLIClient.submit_order",
            inputs=inputs,
            output=copy.deepcopy(payload),
            source="Zerodha Kite CLI (Live)",
            ticker=ticker,
            currency="INR",
            notes=f"Live Kite order submitted: {kite_side} {qty_int} {ticker} (ID: {order_id})",
        )
        payload["provenance_ledger_id"] = ledger_id
        return True, f"Order submitted to Zerodha Kite [{order_id}]", payload

    def cancel_order(
        self,
        order_id: str,
        variety: str = "regular",
        parent_order_id: Optional[str] = None,
        confirm: bool = False,
    ) -> Tuple[bool, str]:
        """
        Cancel a Kite order (dry-run by default; kill-switch and triple-lock live guarded).
        """
        killed, kill_reason = is_kill_switch_active()
        if killed:
            logger.critical("Kite cancel_order blocked by global kill switch: %s", kill_reason)
            raise TradingKillSwitchError(kill_reason)

        clean_variety = str(variety or "regular").strip().lower()
        if clean_variety not in _VALID_VARIETIES:
            raise KiteCLIError("InvalidInput", f"Unsupported variety: {variety!r}", exit_code=2)

        clean_order_id = self._validate_regex("order_id", order_id, _ORDER_ID_RE)
        clean_parent_id: Optional[str] = None
        if parent_order_id is not None and str(parent_order_id).strip():
            clean_parent_id = self._validate_regex("parent_order_id", parent_order_id, _ORDER_ID_RE)

        if confirm:
            validate_trading_mode_guard(
                is_paper=False,
                base_url=KITE_LIVE_GUARD_URL,
                allow_live=self.allow_live,
            )

        args = [
            "orders",
            "cancel",
            "--variety",
            clean_variety,
            "--order-id",
            clean_order_id,
        ]
        if clean_parent_id:
            args.extend(["--parent-order-id", clean_parent_id])
        args.append("--confirm" if confirm else "--dry-run")

        inputs = {
            "order_id": clean_order_id,
            "variety": clean_variety,
            "parent_order_id": parent_order_id,
            "confirm": bool(confirm),
        }

        try:
            res = self._run(args, is_confirmed_write=bool(confirm))
        except KiteCLIError as exc:
            self.ledger.record(
                tool="KiteCLIClient.cancel_order",
                inputs=inputs,
                output={
                    "ok": False,
                    "error_type": exc.error_type,
                    "message": exc.message,
                    "outcome": exc.outcome,
                    "exit_code": exc.exit_code,
                },
                source="Zerodha Kite CLI (Live)" if confirm else "Zerodha Kite CLI (Dry-Run)",
                currency="INR",
                notes=f"Cancel order {clean_order_id} failed (outcome={exc.outcome})",
            )
            raise

        ledger_id = self.ledger.record(
            tool="KiteCLIClient.cancel_order",
            inputs=inputs,
            output=res,
            source="Zerodha Kite CLI (Live)" if confirm else "Zerodha Kite CLI (Dry-Run)",
            currency="INR",
            notes=f"{'Live' if confirm else 'DRY_RUN'} cancel order {clean_order_id}",
        )
        if not confirm:
            return True, f"DRY_RUN cancel preview for order {clean_order_id} [{ledger_id}]"
        return True, f"Order {clean_order_id} cancelled on Zerodha Kite [{ledger_id}]"
