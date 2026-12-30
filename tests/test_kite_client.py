"""Tests for tools/kite_client.py."""

from __future__ import annotations

import json
import os
import subprocess

from tools.kite_client import (
    KiteClient,
    is_indian_symbol,
    to_kite_instrument,
    to_yahoo_indian_symbol,
)


def test_kite_symbol_mapping():
    assert is_indian_symbol("RELIANCE.NS")
    assert is_indian_symbol("TCS.BO")
    assert is_indian_symbol("NSE:INFY")
    assert is_indian_symbol("^NSEI")
    assert not is_indian_symbol("AAPL")

    assert to_kite_instrument("RELIANCE.NS") == "NSE:RELIANCE"
    assert to_kite_instrument("TCS.BO") == "BSE:TCS"
    assert to_kite_instrument("^NSEI") == "NSE:NIFTY 50"
    assert to_kite_instrument("^NSEBANK") == "NSE:NIFTY BANK"
    assert to_kite_instrument("INFY") == "NSE:INFY"

    assert to_yahoo_indian_symbol("NSE:RELIANCE") == "RELIANCE.NS"
    assert to_yahoo_indian_symbol("BSE:TCS") == "TCS.BO"
    assert to_yahoo_indian_symbol("NSE:NIFTY 50") == "^NSEI"


def test_kite_safety_blocks_auth_tui_and_confirm(tmp_path):
    fake_bin = tmp_path / "kite.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    kc = KiteClient(binary_path=str(fake_bin))

    res_auth = kc._run_json(["auth", "login"])
    assert res_auth["ok"] is False
    assert res_auth["error"]["type"] == "SafetyBlocked"

    res_tui = kc._run_json(["tui"])
    assert res_tui["ok"] is False
    assert res_tui["error"]["type"] == "SafetyBlocked"


def test_kite_client_ltp_quotes_candles_and_dry_run(monkeypatch, tmp_path):
    fake_bin = tmp_path / "kite.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    captured_cmds = []

    def _fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        sub = cmd[2:4]
        if sub == ["doctor", "--no-live"] or sub == ["doctor"]:
            payload = {"ok": True, "version": "0.3.1", "auth": {"access_token": {"present": True}}}
        elif sub == ["market", "ltp"]:
            payload = {"NSE:RELIANCE": {"instrument_token": 738561, "last_price": 1245.5}}
        elif sub == ["market", "quote"]:
            payload = {
                "NSE:RELIANCE": {
                    "last_price": 1245.5,
                    "volume": 4200000,
                    "ohlc": {"open": 1230.0, "high": 1250.0, "low": 1225.0, "close": 1235.0},
                    "depth": {"buy": [{"price": 1245.4}], "sell": [{"price": 1245.6}]},
                }
            }
        elif sub == ["market", "resolve"]:
            payload = {"matches": [{"instrument_token": 738561, "tradingsymbol": "RELIANCE"}]}
        elif sub == ["historical", "candles"]:
            payload = {
                "candles": [
                    {"date": "2026-12-28T09:15:00+05:30", "open": 1230, "high": 1240, "low": 1228, "close": 1236, "volume": 100000},
                    {"date": "2026-12-29T09:15:00+05:30", "open": 1236, "high": 1250, "low": 1234, "close": 1245.5, "volume": 120000},
                ]
            }
        elif sub == ["orders", "place"]:
            payload = {"dry_run": True, "method": "POST", "path": "/orders/regular"}
        else:
            payload = {}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    kc = KiteClient(binary_path=str(fake_bin))

    doc = kc.get_doctor(force_refresh=True)
    assert doc["ok"] is True
    assert kc.is_authenticated() is True

    ltp = kc.get_ltp(["RELIANCE.NS"])
    assert ltp["RELIANCE.NS"] == 1245.5

    quotes = kc.get_quotes(["RELIANCE.NS"])
    assert quotes["RELIANCE.NS"]["bid"] == 1245.4
    assert quotes["RELIANCE.NS"]["ask"] == 1245.6

    df = kc.get_historical_candles("RELIANCE.NS", interval="1d", lookback_days=5)
    assert len(df) == 2
    assert float(df["Close"].iloc[-1]) == 1245.5

    preview = kc.preview_order(
        symbol="RELIANCE.NS",
        side="BUY",
        quantity=5,
        order_type="MARKET",
        product="CNC",
    )
    assert preview["dry_run"] is True
    assert preview["exchange"] == "NSE"
    assert preview["tradingsymbol"] == "RELIANCE"
    assert preview["cli_ok"] is True
    last_cmd = captured_cmds[-1]
    assert "--dry-run" in last_cmd
    assert "--confirm" not in last_cmd


def test_kite_stream_ticks_bounds_and_terminal_launcher(tmp_path, monkeypatch):
    from tools.kite_client import launch_kite_terminal

    fake_bin = tmp_path / "kite.exe"
    fake_bin.write_text("", encoding="utf-8")

    seen_runs = []

    def _fake_run(cmd, **_kwargs):
        seen_runs.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"count": 1, "mode": "ltp", "ticks": [{"instrument_token": 738561, "last_price": 1245.5}]}),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    kc = KiteClient(binary_path=str(fake_bin))
    # Even if caller passes 0 or negative values, safety bounds clamp strictly >= 1 limit / >= 2s timeout
    snap = kc.stream_ticks_snapshot("RELIANCE.NS", limit=0, timeout_seconds=0)
    assert snap["ok"] is True
    assert snap["instrument"] == "NSE:RELIANCE"
    tick_cmd = seen_runs[-1]
    lim_idx = tick_cmd.index("--limit") + 1
    tmo_idx = tick_cmd.index("--timeout-seconds") + 1
    assert int(tick_cmd[lim_idx]) >= 1
    assert int(tick_cmd[tmo_idx]) >= 2

    popens = []

    class _FakeProc:
        def __init__(self, args, **kwargs):
            self.pid = 42424
            popens.append((list(args), kwargs))

    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: _FakeProc(args, **kw))
    ok_bad, _ = launch_kite_terminal("invalid_mode", explicit_path=str(fake_bin))
    assert ok_bad is False

    if os.name == "nt":
        ok_tui, msg_tui = launch_kite_terminal("tui", explicit_path=str(fake_bin))
        assert ok_tui is True
        assert "42424" in msg_tui
        assert popens[-1][0] == [str(fake_bin), "tui"]

        ok_sh, _ = launch_kite_terminal("shell", symbol="TCS.NS", explicit_path=str(fake_bin))
        assert ok_sh is True
        assert "-NoExit" in popens[-1][0]

        ok_lg, _ = launch_kite_terminal("login", explicit_path=str(fake_bin))
        assert ok_lg is True
        assert "auth login" in " ".join(popens[-1][0])
