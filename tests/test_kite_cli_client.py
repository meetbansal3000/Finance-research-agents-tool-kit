"""
tests/test_kite_cli_client.py
Thorough mocked unit tests for tools/kite_cli_client.py:
- Binary discovery across env, PATH, and standard Windows/user install paths
- Forbidden interactive/credential command guards
- Doctor states (missing, unauthenticated exit 1 JSON, authenticated exit 0)
- JSON parsing, exit codes 0/1/2, and "outcome": "unknown" non-retry preservation
- Read, offline instrument search/resolve, quotes, option chain, historical candles, margins
- Dry-run default, kill-switch blocking, triple-lock live guard, and HMAC ProvenanceLedger verification
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock

import pytest

from tools.broker_client import BaseBrokerClient, TradingKillSwitchError
from tools.kite_cli_client import KiteCLIClient, KiteCLIError
from tools.ledger import ProvenanceLedger


def _completed(
    returncode: int = 0,
    stdout: Any = None,
    stderr: str = "",
) -> subprocess.CompletedProcess:
    if stdout is None:
        out_str = ""
    elif isinstance(stdout, str):
        out_str = stdout
    else:
        out_str = json.dumps(stdout)
    return subprocess.CompletedProcess(
        args=["kite"],
        returncode=returncode,
        stdout=out_str,
        stderr=stderr,
    )


@pytest.fixture
def isolated_ledger() -> ProvenanceLedger:
    return ProvenanceLedger(run_id="test_kite_cli")


@pytest.fixture
def mock_kite_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_exe = tmp_path / "kite.exe"
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setenv("KITE_CLI_BIN", str(fake_exe))
    return fake_exe


# =============================================================================
# 1. BINARY DISCOVERY & SUBCLASS CONTRACT
# =============================================================================


def test_is_base_broker_subclass():
    assert issubclass(KiteCLIClient, BaseBrokerClient)


def test_binary_discovery_priority_and_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("KITE_CLI_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    local_app = tmp_path / "localappdata"
    user_prof = tmp_path / "userprofile"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("USERPROFILE", str(user_prof))

    client = KiteCLIClient()
    assert client.is_installed() is False
    assert client.find_binary() is None

    # 1. %USERPROFILE%\.cargo\bin\kite.exe
    cargo_bin = user_prof / ".cargo" / "bin" / "kite.exe"
    cargo_bin.parent.mkdir(parents=True, exist_ok=True)
    cargo_bin.write_bytes(b"MZ")
    assert client.find_binary() == str(cargo_bin)

    # 2. %USERPROFILE%\.local\bin\kite.exe takes precedence over .cargo
    local_bin = user_prof / ".local" / "bin" / "kite.exe"
    local_bin.parent.mkdir(parents=True, exist_ok=True)
    local_bin.write_bytes(b"MZ")
    assert client.find_binary() == str(local_bin)

    # 3. %LOCALAPPDATA%\kite\kite.exe takes precedence over user profile bins
    lad_bin = local_app / "kite" / "kite.exe"
    lad_bin.parent.mkdir(parents=True, exist_ok=True)
    lad_bin.write_bytes(b"MZ")
    assert client.find_binary() == str(lad_bin)

    # 4. shutil.which("kite") takes precedence over standard install dirs
    which_bin = tmp_path / "path_kite.exe"
    which_bin.write_bytes(b"MZ")
    monkeypatch.setattr(shutil, "which", lambda _name: str(which_bin))
    assert client.find_binary() == str(which_bin)

    # 5. KITE_CLI_BIN env overrides everything else
    env_bin = tmp_path / "env_kite.exe"
    env_bin.write_bytes(b"MZ")
    monkeypatch.setenv("KITE_CLI_BIN", str(env_bin))
    assert client.find_binary() == str(env_bin)
    assert client.is_installed() is True


def test_binary_discovery_supports_programs_kite_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("KITE_CLI_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    local_app = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "empty_user"))

    prog_bin = local_app / "Programs" / "kite" / "kite.exe"
    prog_bin.parent.mkdir(parents=True, exist_ok=True)
    prog_bin.write_bytes(b"MZ")

    client = KiteCLIClient()
    assert client.find_binary() == str(prog_bin)


# =============================================================================
# 2. FORBIDDEN INTERACTIVE COMMANDS & SUBPROCESS SAFETY
# =============================================================================


@pytest.mark.parametrize(
    "bad_args",
    [
        [],
        ["tui"],
        ["stream", "tui"],
        ["auth", "login"],
        ["auth", "login", "AB1234"],
        ["config", "show", "--reveal"],
    ],
)
def test_forbidden_commands_rejected_before_subprocess(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_args: List[str],
):
    run_mock = MagicMock()
    monkeypatch.setattr(subprocess, "run", run_mock)
    client = KiteCLIClient()

    with pytest.raises(KiteCLIError) as exc_info:
        client._run(bad_args)

    assert exc_info.value.error_type == "ForbiddenCommand"
    assert exc_info.value.exit_code == 2
    assert run_mock.call_count == 0


def test_subprocess_uses_devnull_stdin_and_global_json(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _completed(0, {"user_id": "AB1234"})

    monkeypatch.setattr(subprocess, "run", fake_run)
    client = KiteCLIClient()
    profile = client.get_profile()

    assert profile["user_id"] == "AB1234"
    assert captured["cmd"][0] == str(mock_kite_bin)
    assert captured["cmd"][1] == "--json"
    assert captured["cmd"][2:] == ["user", "profile"]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["capture_output"] is True
    assert captured["kwargs"]["text"] is True


# =============================================================================
# 3. VERSION, DOCTOR STATES & JSON / EXIT CODE PARSING
# =============================================================================


def test_version_and_doctor_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("KITE_CLI_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "none"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "none"))

    client = KiteCLIClient()
    assert client.version() is None
    doc_missing = client.doctor()
    assert doc_missing["ok"] is False
    assert doc_missing["installed"] is False

    fake_exe = tmp_path / "kite.exe"
    fake_exe.write_bytes(b"MZ")
    monkeypatch.setenv("KITE_CLI_BIN", str(fake_exe))

    # Version check
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _completed(0, "kite 0.3.1\n"))
    assert client.version() == "0.3.1"

    # Unauthenticated doctor returns exit code 1 with valid JSON
    unauth_doc = {
        "ok": False,
        "version": "0.3.1",
        "auth": {"user_id": {"present": False, "value": None}, "access_token": {"present": False, "value": None}},
        "api": {"checked": False, "reason": "not logged in"},
        "setup": ["run `kite auth login`"],
    }
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _completed(1, unauth_doc))
    res = client.doctor(no_live=True)
    assert res["ok"] is False
    assert res["installed"] is True
    assert res["version"] == "0.3.1"
    assert res["setup"] == ["run `kite auth login`"]

    # Authenticated doctor returns exit code 0
    auth_doc = {
        "ok": True,
        "version": "0.3.1",
        "auth": {"user_id": {"present": True, "value": "AB**34"}, "access_token": {"present": True, "value": "abcd…wxyz"}},
        "api": {"checked": True, "ok": True, "endpoint": "/user/margins"},
        "setup": [],
    }
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _completed(0, auth_doc))
    res_ok = client.doctor()
    assert res_ok["ok"] is True
    assert res_ok["api"]["ok"] is True


def test_json_error_exit_1_and_usage_exit_2_and_timeout(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    client = KiteCLIClient()

    # Exit 1 with MissingSession JSON
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: _completed(
            1,
            {"ok": False, "error": {"type": "MissingSession", "message": "not logged in; run `kite auth login`"}},
        ),
    )
    with pytest.raises(KiteCLIError) as exc_auth:
        client.get_holdings()
    assert exc_auth.value.error_type == "MissingSession"
    assert exc_auth.value.is_auth_error is True
    assert exc_auth.value.exit_code == 1
    assert exc_auth.value.outcome is None

    # Exit 2 usage error (plain text stderr)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: _completed(2, "", "error: unexpected argument '--bad'"),
    )
    with pytest.raises(KiteCLIError) as exc_usage:
        client._run(["orders", "list", "--bad"])
    assert exc_usage.value.error_type == "UsageError"
    assert exc_usage.value.exit_code == 2

    # Timeout
    def raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd=["kite"], timeout=5.0)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(KiteCLIError) as exc_to:
        client._run(["user", "profile"], timeout=5.0)
    assert exc_to.value.error_type == "TimeoutError"
    assert exc_to.value.outcome is None


# =============================================================================
# 4. READ METHODS, OFFLINE SEARCH/RESOLVE & BASE BROKER CONTRACT
# =============================================================================


def test_offline_search_and_resolve_including_empty_resolve(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    client = KiteCLIClient()

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _completed(
            0,
            {
                "query": "infosys",
                "exchange": "NSE",
                "matches": [{"exchange": "NSE", "tradingsymbol": "INFY", "instrument_token": 408065}],
            },
        ),
    )
    search_res = client.search_instruments("infosys", exchange="NSE", limit=5)
    assert search_res["matches"][0]["tradingsymbol"] == "INFY"
    assert search_res["matches"][0]["instrument_token"] == 408065

    # resolve returns exit 1 when matches is empty
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _completed(
            1,
            {"symbol": "NONEXISTENT", "exchange": None, "matches": []},
        ),
    )
    resolve_empty = client.resolve_instrument("NONEXISTENT")
    assert resolve_empty["matches"] == []


def test_account_positions_and_read_endpoints(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    client = KiteCLIClient()

    def fake_run(cmd, **kw):
        sub = cmd[2:]
        if sub[:2] == ["user", "margins"]:
            return _completed(
                0,
                {
                    "equity": {"net": 250000.5, "available": {"live_balance": 200000.0}},
                    "commodity": {"net": 50000.0, "available": {"cash": 50000.0}},
                },
            )
        if sub[:2] == ["portfolio", "positions"]:
            return _completed(
                0,
                {
                    "net": [
                        {
                            "exchange": "NSE",
                            "tradingsymbol": "INFY",
                            "product": "CNC",
                            "quantity": 10,
                            "average_price": 1500.0,
                            "last_price": 1550.0,
                            "pnl": 500.0,
                            "unrealised": 500.0,
                            "realised": 0.0,
                        }
                    ],
                    "day": [],
                    "groups": {"net": [{"key": "INFY"}]},
                },
            )
        if sub[:2] == ["portfolio", "holdings"]:
            assert "--mtf" in sub
            return _completed(0, [{"tradingsymbol": "TCS", "quantity": 2}])
        if sub[:2] == ["portfolio", "summary"]:
            return _completed(0, {"available_equity_margin": 200000.0, "open_positions": 1})
        if sub[:2] == ["orders", "list"]:
            return _completed(0, [{"order_id": "24001", "status": "OPEN"}])
        if sub[:2] == ["orders", "get"]:
            return _completed(0, [{"order_id": "24001", "status": "COMPLETE"}])
        if sub[:2] == ["orders", "trades"]:
            return _completed(0, [{"trade_id": "T1", "order_id": "24001"}])
        if sub[:2] == ["gtt", "list"]:
            return _completed(0, [{"id": 99}])
        if sub[:2] == ["alerts", "list"]:
            return _completed(0, [{"uuid": "u1"}])
        if sub[:2] == ["mf", "holdings"]:
            return _completed(0, [{"fund": "Nifty 50 Index"}])
        if sub[:2] == ["mf", "sips"]:
            return _completed(0, [{"sip_id": "S1"}])
        if sub[:2] == ["mf", "orders"]:
            return _completed(0, [{"order_id": "MO1"}])
        if sub[:2] == ["market", "ltp"]:
            return _completed(0, {"NSE:INFY": {"instrument_token": 408065, "last_price": 1550.0}})
        if sub[:2] == ["market", "ohlc"]:
            return _completed(0, {"NSE:INFY": {"last_price": 1550.0, "ohlc": {"open": 1540.0}}})
        if sub[:2] == ["market", "quote"]:
            return _completed(0, {"NSE:INFY": {"last_price": 1550.0, "depth": {"buy": [], "sell": []}}})
        if sub[:2] == ["options", "chain"]:
            return _completed(0, {"underlying": "NIFTY", "spot": 24500.0, "window_pcr": 1.12, "rows": []})
        if sub[:2] == ["historical", "candles"]:
            return _completed(0, {"candles": [["2026-01-01T09:15:00+0530", 1500, 1520, 1495, 1515, 10000]]})
        if sub[:2] == ["margins", "orders"]:
            return _completed(0, [{"total": 1500.0}])
        if sub[:2] == ["margins", "basket"]:
            assert "--consider-positions" in sub
            return _completed(0, {"initial": {"total": 3000.0}})
        if sub[:2] == ["margins", "charges"]:
            return _completed(0, [{"charges": {"total": 12.34}}])
        raise AssertionError(f"Unexpected command: {sub}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    acct = client.get_account()
    assert acct["broker"] == "Zerodha Kite"
    assert acct["currency"] == "INR"
    assert acct["status"] == "ACTIVE"
    assert acct["equity_inr"] == 250000.5
    assert acct["equity_available_inr"] == 200000.0
    assert acct["commodity_inr"] == 50000.0

    pos_list = client.get_positions()
    assert len(pos_list) == 1
    assert pos_list[0]["symbol"] == "NSE:INFY"
    assert pos_list[0]["side"] == "LONG"
    assert pos_list[0]["market_value_inr"] == 15500.0

    pos_raw = client.get_positions_raw(group_by="underlying", include_groups=True)
    assert "groups" in pos_raw

    assert client.get_holdings(mtf_only=True)[0]["tradingsymbol"] == "TCS"
    assert client.get_portfolio_summary()["open_positions"] == 1
    assert client.get_orders(status="OPEN")[0]["order_id"] == "24001"
    assert client.get_order_history("24001")[0]["status"] == "COMPLETE"
    assert client.get_trades("24001")[0]["trade_id"] == "T1"
    assert client.get_gtts()[0]["id"] == 99
    assert client.get_alerts()[0]["uuid"] == "u1"
    assert client.get_mf_holdings()[0]["fund"] == "Nifty 50 Index"
    assert client.get_mf_sips()[0]["sip_id"] == "S1"
    assert client.get_mf_orders()[0]["order_id"] == "MO1"
    assert client.get_ltp(["NSE:INFY"])["NSE:INFY"]["last_price"] == 1550.0
    assert client.get_ohlc(["NSE:INFY"])["NSE:INFY"]["ohlc"]["open"] == 1540.0
    assert "depth" in client.get_quote(["NSE:INFY"])["NSE:INFY"]
    assert client.get_option_chain("NIFTY", strikes=5)["window_pcr"] == 1.12
    assert len(client.get_historical_candles(408065, "day", "2026-01-01 00:00:00", "2026-01-10 23:59:59")["candles"]) == 1
    assert client.calculate_order_margins([{"tradingsymbol": "INFY"}])[0]["total"] == 1500.0
    assert client.calculate_basket_margins([{"tradingsymbol": "INFY"}])["initial"]["total"] == 3000.0
    assert client.calculate_order_charges([{"tradingsymbol": "INFY"}])[0]["charges"]["total"] == 12.34


def test_get_account_degrades_gracefully_when_unauthenticated(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    client = KiteCLIClient()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: _completed(
            1,
            {"ok": False, "error": {"type": "TokenException", "message": "Invalid session"}},
        ),
    )
    acct = client.get_account()
    assert acct["broker"] == "Zerodha Kite"
    assert acct["currency"] == "INR"
    assert acct["status"] == "UNAUTHENTICATED"
    assert acct["configured"] is False


# =============================================================================
# 5. DRY-RUN DEFAULT, KILL SWITCH, TRIPLE-LOCK LIVE GUARD, OUTCOME UNKNOWN & LEDGER
# =============================================================================


def test_preview_and_submit_order_dry_run_default_with_hmac_ledger(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_ledger: ProvenanceLedger,
):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    captured_cmds: List[List[str]] = []

    def fake_run(cmd, **kw):
        captured_cmds.append(cmd)
        return _completed(
            0,
            {
                "dry_run": True,
                "method": "POST",
                "path": "/orders/regular",
                "body": {"form": {"tradingsymbol": "INFY", "quantity": "1"}},
            },
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    client = KiteCLIClient(ledger=isolated_ledger)

    # 1. Explicit preview_order
    preview = client.preview_order(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        order_type="LIMIT",
        quantity=1,
        price=1500.0,
    )
    assert preview["dry_run"] is True
    assert "--dry-run" in captured_cmds[-1]
    assert "--confirm" not in captured_cmds[-1]
    assert isolated_ledger.verify_entry_integrity(preview["provenance_ledger_id"]) is True

    # 2. submit_order defaults to confirm=False (dry-run only)
    ok, msg, payload = client.submit_order(
        symbol="NSE:INFY",
        quantity=2,
        side="buy",
        order_type="market",
    )
    assert ok is True
    assert "DRY_RUN" in msg
    assert payload["dry_run"] is True
    assert "--dry-run" in captured_cmds[-1]
    assert "--confirm" not in captured_cmds[-1]
    assert "--market-protection" in captured_cmds[-1]
    assert isolated_ledger.verify_entry_integrity(payload["provenance_ledger_id"]) is True


def test_kill_switch_blocks_submit_and_cancel_before_subprocess(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_ledger: ProvenanceLedger,
):
    monkeypatch.setenv("TRADING_KILL_SWITCH", "true")
    run_mock = MagicMock()
    monkeypatch.setattr(subprocess, "run", run_mock)
    client = KiteCLIClient(allow_live=True, ledger=isolated_ledger)

    with pytest.raises(TradingKillSwitchError):
        client.submit_order(symbol="NSE:INFY", quantity=1, side="buy", confirm=False)

    with pytest.raises(TradingKillSwitchError):
        client.cancel_order("24001", confirm=False)

    assert run_mock.call_count == 0


def test_triple_lock_live_guard_on_confirmed_submit_and_cancel(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_ledger: ProvenanceLedger,
):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.delenv("TRADING_MODE", raising=False)
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)

    run_mock = MagicMock()
    monkeypatch.setattr(subprocess, "run", run_mock)

    # Lock 1 missing: allow_live=False
    c_no_allow = KiteCLIClient(allow_live=False, ledger=isolated_ledger)
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        c_no_allow.submit_order("NSE:INFY", 1, "buy", confirm=True)
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        c_no_allow.cancel_order("24001", confirm=True)
    assert run_mock.call_count == 0

    # Lock 2/3 missing: TRADING_MODE != live or LIVE_TRADING_ENABLED != true
    c_allow = KiteCLIClient(allow_live=True, ledger=isolated_ledger)
    monkeypatch.setenv("TRADING_MODE", "paper")
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        c_allow.submit_order("NSE:INFY", 1, "buy", confirm=True)

    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "false")
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        c_allow.submit_order("NSE:INFY", 1, "buy", confirm=True)
    assert run_mock.call_count == 0

    # All 3 locks active -> passes --confirm (and NOT --dry-run)
    captured_cmds: List[List[str]] = []

    def fake_live_run(cmd, **kw):
        captured_cmds.append(cmd)
        return _completed(0, {"order_id": "240999"})

    monkeypatch.setattr(subprocess, "run", fake_live_run)
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")

    ok, msg, payload = c_allow.submit_order("NSE:INFY", 1, "buy", order_type="limit", price=1500.0, confirm=True)
    assert ok is True
    assert "240999" in msg
    assert "--confirm" in captured_cmds[-1]
    assert "--dry-run" not in captured_cmds[-1]
    assert isolated_ledger.verify_entry_integrity(payload["provenance_ledger_id"]) is True

    ok_c, msg_c = c_allow.cancel_order("240999", confirm=True)
    assert ok_c is True
    assert "--confirm" in captured_cmds[-1]
    assert "240999" in msg_c


def test_outcome_unknown_preserved_without_retry_and_logged_to_ledger(
    mock_kite_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_ledger: ProvenanceLedger,
):
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")

    calls = 0

    def fake_ambiguous(cmd, **kw):
        nonlocal calls
        calls += 1
        return _completed(
            1,
            {
                "ok": False,
                "error": {
                    "type": "NetworkException",
                    "message": "the write outcome is unknown; check `kite orders list` before retrying: HTTP 503",
                    "outcome": "unknown",
                },
            },
        )

    monkeypatch.setattr(subprocess, "run", fake_ambiguous)
    client = KiteCLIClient(allow_live=True, ledger=isolated_ledger)

    with pytest.raises(KiteCLIError) as exc_info:
        client.submit_order("NSE:INFY", 1, "buy", confirm=True)

    # Must NEVER retry an ambiguous confirmed write
    assert calls == 1
    assert exc_info.value.error_type == "NetworkException"
    assert exc_info.value.outcome == "unknown"
    assert exc_info.value.is_outcome_unknown is True

    # Verify the ambiguous failure was logged in HMAC ProvenanceLedger
    assert len(isolated_ledger.entries) == 1
    lid = next(iter(isolated_ledger.entries))
    assert isolated_ledger.verify_entry_integrity(lid) is True
    entry = isolated_ledger.get_entry(lid)
    assert entry["output"]["outcome"] == "unknown"
