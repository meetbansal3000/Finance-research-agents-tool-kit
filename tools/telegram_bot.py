"""
tools/telegram_bot.py
Read-only Two-Way Telegram Bot Command Listener for the Meridian Finance Desk.

Polls Telegram Bot API `getUpdates` on a background daemon thread (or standalone CLI)
and replies to authorized chat IDs with live portfolio, daemon, position, risk, and
recent webhook alert status without mutating portfolio state or blocking fast ticks.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Set

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from tools.alert_dispatcher import WebhookAlertDispatcher, get_alert_dispatcher
from tools.auto_portfolio_manager import (
    _CACHE_LOCK,
    _LAST_SIGNAL_CACHE,
    DEFAULT_DAEMON_STATUS_PATH,
    AutoPortfolioManager,
    evaluate_position_risk_and_chart,
    load_auto_pilot_state,
    load_fast_daemon_status,
)
from tools.broker_client import is_kill_switch_active
from tools.paper_trading import PaperTradingEngine, get_paper_trading_engine

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_MAX_MESSAGE_CHARS = 4096
DEFAULT_POLL_TIMEOUT_SECONDS = 25
DEFAULT_REQUEST_TIMEOUT_SECONDS = 35
_TG_BOT_TOKEN_RE = re.compile(r"/bot[^/\s\"'<>]+/")


def _scrub_token(text: Any, token: str = "") -> str:
    """Redact Telegram bot tokens from log/error strings."""
    out = str(text or "")
    if token:
        out = out.replace(token, "***")
    return _TG_BOT_TOKEN_RE.sub("/bot***/", out)


def _parse_allowed_chat_ids(
    primary_chat_id: Optional[str] = None,
    extra_chat_ids: Optional[Iterable[str]] = None,
) -> Set[str]:
    """Build normalized allowlist of authorized Telegram chat IDs."""
    allowed: Set[str] = set()
    candidates: List[str] = []
    if primary_chat_id:
        candidates.extend(str(primary_chat_id).split(","))
    if extra_chat_ids:
        for item in extra_chat_ids:
            candidates.extend(str(item).split(","))
    for raw in candidates:
        cleaned = str(raw).strip()
        if cleaned:
            allowed.add(cleaned)
    return allowed


def chunk_telegram_message(text: str, max_len: int = TELEGRAM_MAX_MESSAGE_CHARS) -> List[str]:
    """Split a long Telegram message into chunks <= max_len on line boundaries."""
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip("\n"))
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


class TelegramCommandBot:
    """Thread-safe, read-only Telegram long-polling command handler."""

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
        allowed_chat_ids: Optional[Iterable[str]] = None,
        engine: Optional[PaperTradingEngine] = None,
        mgr: Optional[AutoPortfolioManager] = None,
        status_path: str = DEFAULT_DAEMON_STATUS_PATH,
        dispatcher: Optional[WebhookAlertDispatcher] = None,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT_SECONDS,
        request_timeout: int = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self.token = (token if token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        primary_chat = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        env_extra = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "")
        extra_list: List[str] = list(allowed_chat_ids) if allowed_chat_ids is not None else []
        if env_extra:
            extra_list.append(env_extra)
        self.allowed_chat_ids = _parse_allowed_chat_ids(primary_chat, extra_list)

        self.engine = engine or get_paper_trading_engine()
        self.mgr = mgr or AutoPortfolioManager(engine=self.engine)
        self.status_path = status_path
        self.dispatcher = dispatcher or get_alert_dispatcher()
        self.poll_timeout = max(0, int(poll_timeout))
        self.request_timeout = max(5, int(request_timeout))

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._offset: Optional[int] = None
        self._consecutive_errors = 0

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.allowed_chat_ids)

    def is_authorized(self, chat_id: Any) -> bool:
        return str(chat_id or "").strip() in self.allowed_chat_ids

    def start(self) -> bool:
        """Start background polling thread if configured and not already running."""
        if not self.is_configured:
            logger.info("TelegramCommandBot not configured (missing token or allowed chat ID); skipping.")
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="telegram-command-bot",
            daemon=True,
        )
        self._thread.start()
        logger.info("TelegramCommandBot polling thread started.")
        return True

    def stop(self, timeout: float = 5.0) -> None:
        """Signal polling thread to stop and wait briefly for clean exit."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def _api_call(
        self,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> Dict[str, Any]:
        url = f"{TELEGRAM_API_BASE}/bot{self.token}/{method}"
        req_timeout = timeout if timeout is not None else self.request_timeout
        if payload is not None:
            data_bytes = json.dumps(payload).encode("utf-8")
            headers = {"Content-Type": "application/json", "User-Agent": "MeridianTelegramBot/1.0"}
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")
        else:
            req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=req_timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"ok": False, "result": None}

    def send_message(self, chat_id: str, text: str, parse_mode: str = "HTML") -> List[Dict[str, Any]]:
        """Send one or more chunked messages to an authorized Telegram chat."""
        responses: List[Dict[str, Any]] = []
        for chunk in chunk_telegram_message(text):
            body = {
                "chat_id": str(chat_id),
                "text": chunk,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            }
            responses.append(self._api_call("sendMessage", payload=body))
        return responses

    def _read_daemon_status(self) -> Dict[str, Any]:
        for attempt in range(3):
            try:
                st = load_fast_daemon_status(self.status_path)
                if isinstance(st, dict):
                    return st
            except PermissionError:
                if attempt < 2:
                    time.sleep(0.03)
            except Exception:
                break
        return {"running": False, "pid": None, "ticks": 0}

    def _format_help(self) -> str:
        return (
            "<b>Meridian Finance Desk Bot</b>\n\n"
            "<b>Available Commands:</b>\n"
            "• /status — Daemon health, equity, cash, P&amp;L, and kill switch\n"
            "• /positions — List all open positions and open orders count\n"
            "• /position &lt;SYMBOL&gt; — Position details, HWM, and SL/TP levels\n"
            "• /risk — Leverage, exposure, circuit breakers, and risk limits\n"
            "• /alerts — Last 5 dispatched risk/system alerts\n"
            "• /help — Show this help message"
        )

    def _format_status(self) -> str:
        st = self._read_daemon_status()
        pf = self.engine.load_portfolio()
        cfg = self.mgr.get_config()
        ap_state = load_auto_pilot_state(self.mgr.state_path)
        killed, kill_reason = is_kill_switch_active()

        cb = ap_state.get("daily_circuit_breakers") or {}
        cb_tripped = bool(cb.get("tripped", False))
        cb_triggers = cb.get("triggers") or []
        cb_label = (
            f"TRIPPED ({html.escape(', '.join(str(t) for t in cb_triggers))})"
            if cb_tripped
            else "OK"
        )

        ccy = html.escape(str(pf.get("currency_symbol") or "$"))
        equity = float(pf.get("total_equity", 0.0) or 0.0)
        cash = float(pf.get("cash_balance", 0.0) or 0.0)
        bp = float(pf.get("buying_power", cash) or 0.0)
        upnl = float(pf.get("total_unrealized_pnl", 0.0) or 0.0)
        rpnl = float(pf.get("total_realized_pnl", 0.0) or 0.0)
        positions = pf.get("positions") or []
        open_orders = int(pf.get("open_orders_count", len(pf.get("open_orders") or [])) or 0)

        daemon_running = bool(st.get("running", False))
        pid = st.get("pid")
        mode = html.escape(str(st.get("mode") or "N/A"))
        ticks = int(st.get("ticks", 0) or 0)
        latency_ms = float(st.get("last_latency_ms", 0.0) or 0.0)
        last_tick = html.escape(str(st.get("last_tick_at") or "N/A")[:19])
        mkt_open = "OPEN" if st.get("market_open") else "CLOSED"
        stream_ok = "CONNECTED" if st.get("alpaca_stream_connected") else "DISCONNECTED"
        kill_str = f"ACTIVE ({html.escape(kill_reason)})" if killed else "INACTIVE"

        return (
            "<b>Meridian Desk Status</b>\n\n"
            f"<b>Daemon:</b> {'RUNNING' if daemon_running else 'STOPPED'}"
            f"{f' (PID {pid})' if pid else ''}\n"
            f"<b>Mode:</b> <code>{mode}</code> | <b>Ticks:</b> {ticks} | <b>Latency:</b> {latency_ms:.1f} ms\n"
            f"<b>Last Tick (UTC):</b> <code>{last_tick}</code>\n"
            f"<b>Market:</b> {mkt_open} | <b>Alpaca Stream:</b> {stream_ok}\n"
            f"<b>Auto-Pilot:</b> {'ENABLED' if cfg.enabled else 'DISABLED'} | "
            f"<b>Execution:</b> {'ON' if st.get('execution_enabled') else 'OFF'}\n"
            f"<b>Kill Switch:</b> {kill_str}\n"
            f"<b>Daily Circuit Breaker:</b> {cb_label}\n\n"
            f"<b>Total Equity:</b> {ccy}{equity:,.2f}\n"
            f"<b>Cash Balance:</b> {ccy}{cash:,.2f}\n"
            f"<b>Buying Power:</b> {ccy}{bp:,.2f}\n"
            f"<b>Unrealized P&amp;L:</b> {ccy}{upnl:+,.2f}\n"
            f"<b>Realized P&amp;L:</b> {ccy}{rpnl:+,.2f}\n"
            f"<b>Open Positions:</b> {len(positions)} | <b>Open Orders:</b> {open_orders}"
        )

    def _format_positions(self) -> str:
        pf = self.engine.load_portfolio()
        ccy = html.escape(str(pf.get("currency_symbol") or "$"))
        positions = pf.get("positions") or []
        open_orders = int(pf.get("open_orders_count", len(pf.get("open_orders") or [])) or 0)

        if not positions:
            return (
                "<b>Open Positions</b>\n\n"
                "No open positions.\n"
                f"<b>Open Orders:</b> {open_orders}"
            )

        lines = [f"<b>Open Positions ({len(positions)})</b>\n"]
        for pos in positions:
            sym = html.escape(str(pos.get("contract_symbol") or pos.get("symbol") or "?"))
            pid = html.escape(str(pos.get("position_id") or ""))
            side = html.escape(str(pos.get("side") or "BUY").upper())
            qty = float(pos.get("quantity", 0.0) or 0.0)
            entry_px = float(pos.get("entry_price", 0.0) or 0.0)
            curr_px = float(pos.get("current_price", entry_px) or entry_px)
            mv = float(pos.get("market_value", 0.0) or 0.0)
            pnl = float(pos.get("unrealized_pnl", 0.0) or 0.0)
            pnl_pct = float(pos.get("unrealized_pnl_pct", 0.0) or 0.0)
            lines.append(
                f"• <code>{sym}</code> ({pid}) — {side} {qty:g} @ {ccy}{entry_px:,.2f} → "
                f"{ccy}{curr_px:,.2f} | MV {ccy}{mv:,.2f} | "
                f"P&amp;L {ccy}{pnl:+,.2f} ({pnl_pct:+.2f}%)"
            )
        lines.append(f"\n<b>Open Orders:</b> {open_orders}")
        return "\n".join(lines)

    def _format_position(self, query: str) -> str:
        target = str(query or "").strip()
        pf = self.engine.load_portfolio()
        positions = pf.get("positions") or []

        if not target:
            if not positions:
                return "No open positions. Usage: <code>/position &lt;SYMBOL&gt;</code>"
            syms = ", ".join(
                f"<code>{html.escape(str(p.get('contract_symbol') or p.get('symbol') or '?'))}</code>"
                for p in positions[:15]
            )
            return (
                "Please specify a symbol or position ID.\n"
                "Usage: <code>/position &lt;SYMBOL&gt;</code>\n"
                f"Open: {syms}"
            )

        q_upper = target.upper()
        matches = [
            p
            for p in positions
            if str(p.get("symbol") or "").strip().upper() == q_upper
            or str(p.get("contract_symbol") or "").strip().upper() == q_upper
            or str(p.get("position_id") or "").strip().upper() == q_upper
        ]
        if not matches:
            return f"No open position found matching <code>{html.escape(target)}</code>."

        cfg = self.mgr.get_config()
        ap_state = load_auto_pilot_state(self.mgr.state_path)
        hwm_copy = dict(ap_state.get("high_water_marks") or {})
        ccy = html.escape(str(pf.get("currency_symbol") or "$"))

        blocks: List[str] = []
        for pos in matches:
            sym = str(pos.get("symbol") or "").upper()
            with _CACHE_LOCK:
                cached_sig = dict(_LAST_SIGNAL_CACHE.get(sym, {"ticker": sym, "available": False}))
            ev = evaluate_position_risk_and_chart(pos, cached_sig, cfg, hwm_copy)

            disp_sym = html.escape(str(ev.get("display_symbol") or sym))
            pid = html.escape(str(ev.get("position_id") or ""))
            asset_cls = html.escape(str(ev.get("asset_class") or "Equities"))
            side = html.escape(str(ev.get("side") or "BUY"))
            stop_px = ev.get("stop_price")
            target_px = ev.get("target_price")
            trail_px = ev.get("trailing_price")

            stop_str = f"{ccy}{float(stop_px):,.2f}" if stop_px is not None else "N/A"
            target_str = f"{ccy}{float(target_px):,.2f}" if target_px is not None else "N/A"
            trail_str = f"{ccy}{float(trail_px):,.2f}" if trail_px is not None else "Not armed"
            trigger = html.escape(str(ev.get("trigger_type") or "HOLD"))
            trend = html.escape(str(ev.get("trend") or "UNAVAILABLE"))

            blocks.append(
                f"<b>Position: {disp_sym}</b> (<code>{pid}</code>)\n"
                f"<b>Class / Side:</b> {asset_cls} / {side} | <b>Qty:</b> {ev['quantity']:g}\n"
                f"<b>Entry → Current:</b> {ccy}{ev['entry_price']:,.2f} → {ccy}{ev['current_price']:,.2f}\n"
                f"<b>Unrealized P&amp;L:</b> {ccy}{ev['unrealized_pnl']:+,.2f} ({ev['unrealized_pnl_pct']:+.2f}%)\n"
                f"<b>Peak P&amp;L (HWM):</b> {ev['peak_pnl_pct']:+.2f}%\n"
                f"<b>Stop / Target:</b> {stop_str} / {target_str}\n"
                f"<b>Trailing Lock:</b> {trail_str}\n"
                f"<b>Dist to Stop / Target:</b> {ev['dist_to_stop_pct']:+.2f}% / {ev['dist_to_target_pct']:+.2f}%\n"
                f"<b>Signal / State:</b> {trend} (RSI14 {ev['rsi14']:.1f}) | <code>{trigger}</code>"
            )
        return "\n\n".join(blocks)

    def _format_risk(self) -> str:
        pf = self.engine.load_portfolio()
        cfg = self.mgr.get_config()
        ap_state = load_auto_pilot_state(self.mgr.state_path)
        killed, kill_reason = is_kill_switch_active()

        ccy = html.escape(str(pf.get("currency_symbol") or "$"))
        equity = float(pf.get("total_equity", 0.0) or 0.0)
        gross = float(pf.get("gross_exposure", 0.0) or 0.0)
        net = float(pf.get("net_exposure", 0.0) or 0.0)
        lev = float(pf.get("leverage_ratio", 0.0) or 0.0)
        max_lev = float(pf.get("max_leverage", 1.0) or 1.0)
        margin = float(pf.get("margin_used", 0.0) or 0.0)

        cb = ap_state.get("daily_circuit_breakers") or {}
        cb_tripped = bool(cb.get("tripped", False))
        cb_triggers = cb.get("triggers") or []
        cb_str = (
            f"TRIPPED ({html.escape(', '.join(str(t) for t in cb_triggers))})"
            if cb_tripped
            else "OK"
        )
        kill_str = f"ACTIVE ({html.escape(kill_reason)})" if killed else "INACTIVE"

        return (
            "<b>Meridian Risk Summary</b>\n\n"
            f"<b>Kill Switch:</b> {kill_str}\n"
            f"<b>Daily Circuit Breaker:</b> {cb_str}\n"
            f"<b>Total Equity:</b> {ccy}{equity:,.2f}\n"
            f"<b>Gross / Net Exposure:</b> {ccy}{gross:,.2f} / {ccy}{net:,.2f}\n"
            f"<b>Leverage:</b> {lev:.2f}x (Max {max_lev:.2f}x)\n"
            f"<b>Margin Used:</b> {ccy}{margin:,.2f}\n"
            f"<b>Equity SL / TP:</b> -{abs(cfg.equity_stop_loss_pct):.1f}% / +{abs(cfg.equity_take_profit_pct):.1f}%\n"
            f"<b>Trailing Stop:</b> {'ON' if cfg.enable_trailing_stop else 'OFF'} "
            f"(arm +{cfg.trailing_activation_pct:.1f}%, dd -{cfg.trailing_drawdown_pct:.1f}%)"
        )

    def _format_alerts(self) -> str:
        items = self.dispatcher.load_recent_dispatches(limit=5)
        if not items:
            return "<b>Recent Dispatched Alerts</b>\n\nNo recent alerts recorded."
        lines = ["<b>Recent Dispatched Alerts (latest 5)</b>\n"]
        for item in reversed(items):
            ts = html.escape(str(item.get("timestamp") or "")[:19])
            sev = html.escape(str(item.get("severity") or "INFO"))
            sym = html.escape(str(item.get("symbol") or "PORTFOLIO"))
            ev = html.escape(str(item.get("event_type") or "ALERT"))
            summary = html.escape(str(item.get("payload_summary") or ""))
            lines.append(f"• <code>{ts}</code> [{sev}] <code>{sym}</code> ({ev}): {summary}")
        return "\n".join(lines)

    def handle_command(self, chat_id: Any, text: str) -> Optional[str]:
        """Process a single incoming message and return HTML reply text (or None if unauthorized)."""
        if not self.is_authorized(chat_id):
            logger.warning("Ignoring Telegram message from unauthorized chat_id=%s", chat_id)
            return None

        raw = str(text or "").strip()
        if not raw:
            return self._format_help()

        parts = raw.split(None, 1)
        head = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""
        cmd = head.split("@", 1)[0].lower()

        if cmd in ("/start", "/help"):
            return self._format_help()
        if cmd == "/status":
            return self._format_status()
        if cmd == "/positions":
            return self._format_positions()
        if cmd == "/position":
            return self._format_position(arg)
        if cmd == "/risk":
            return self._format_risk()
        if cmd == "/alerts":
            return self._format_alerts()

        return (
            f"Unknown command: <code>{html.escape(cmd)}</code>\n\n"
            + self._format_help()
        )

    def poll_once(self) -> int:
        """Fetch and handle pending updates once; returns number of updates processed."""
        params: Dict[str, Any] = {
            "timeout": self.poll_timeout,
            "allowed_updates": json.dumps(["message", "edited_message"]),
        }
        if self._offset is not None:
            params["offset"] = self._offset

        qs = urllib.parse.urlencode(params)
        data = self._api_call(f"getUpdates?{qs}", timeout=self.request_timeout)
        if not data.get("ok"):
            return 0

        updates = data.get("result") or []
        processed = 0
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            uid = upd.get("update_id")
            if isinstance(uid, int):
                self._offset = max(self._offset or 0, uid + 1)

            msg = upd.get("message") or upd.get("edited_message")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            text = msg.get("text")
            if cid is None or not isinstance(text, str):
                continue

            try:
                reply = self.handle_command(cid, text)
                if reply:
                    self.send_message(str(cid), reply)
            except Exception as exc:
                logger.error(
                    "Failed handling Telegram command for chat_id=%s: %s",
                    cid,
                    _scrub_token(exc, self.token),
                )
                if self.is_authorized(cid):
                    try:
                        self.send_message(
                            str(cid),
                            f"<b>Error processing command:</b> <code>{html.escape(type(exc).__name__)}</code>",
                        )
                    except Exception:
                        pass
            processed += 1
        return processed

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
                self._consecutive_errors = 0
            except urllib.error.HTTPError as exc:
                self._consecutive_errors += 1
                if exc.code == 409:
                    wait_s = 15.0
                    logger.warning(
                        "Telegram getUpdates returned 409 Conflict (another poller is active on this token). "
                        "Backing off %.0fs.",
                        wait_s,
                    )
                else:
                    wait_s = min(30.0, float(2 ** min(self._consecutive_errors - 1, 4)))
                    logger.warning(
                        "Telegram getUpdates HTTP %s: %s (retry in %.0fs)",
                        exc.code,
                        _scrub_token(exc, self.token),
                        wait_s,
                    )
                self._stop_event.wait(wait_s)
            except Exception as exc:
                self._consecutive_errors += 1
                wait_s = min(30.0, float(2 ** min(self._consecutive_errors - 1, 4)))
                logger.warning(
                    "Telegram getUpdates error: %s (retry in %.0fs)",
                    _scrub_token(exc, self.token),
                    wait_s,
                )
                self._stop_event.wait(wait_s)


def _load_dotenv_if_available() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(PROJECT_DIR, ".env"), override=False)
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Meridian Finance Desk Two-Way Telegram Bot")
    parser.add_argument("--once", action="store_true", help="Poll Telegram updates once and exit")
    parser.add_argument("--poll-timeout", type=int, default=DEFAULT_POLL_TIMEOUT_SECONDS, help="Long-poll timeout seconds")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    _load_dotenv_if_available()

    bot = TelegramCommandBot(poll_timeout=0 if args.once else args.poll_timeout)
    if not bot.is_configured:
        logger.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or TELEGRAM_ALLOWED_CHAT_IDS) must be set.")
        sys.exit(1)

    if args.once:
        bot.poll_once()
        return

    stop_evt = threading.Event()

    def _sig(_signum: int, _frame: Any) -> None:
        stop_evt.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    bot.start()
    try:
        while not stop_evt.is_set():
            stop_evt.wait(1.0)
    finally:
        bot.stop()


if __name__ == "__main__":
    main()
