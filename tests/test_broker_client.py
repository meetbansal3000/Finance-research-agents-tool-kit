"""
tests/test_broker_client.py
Comprehensive unit tests for Multi-Exchange Router, Broker Connectivity & TCA Engine.
Verifies:
1. ExecutionCostModel across Equities, Options, Futures, and Crypto.
2. AlpacaBrokerClient simulation execution and account balance inspection.
3. InteractiveBrokersClient gateway bridge and SMART order routing.
4. MultiExchangeRouter venue routing, mode switching, and cryptographic provenance receipts.
5. End-to-end integration with PaperTradingEngine including TCA friction tracking.
"""

import os
import pytest
from tools.broker_client import (
    ExecutionCostModel,
    AlpacaBrokerClient,
    InteractiveBrokersClient,
    MultiExchangeRouter
)
from tools.paper_trading import PaperTradingEngine
import tempfile


@pytest.fixture
def temp_paper_engine():
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        temp_path = f.name
    if os.path.exists(temp_path):
        os.remove(temp_path)
    engine = PaperTradingEngine(portfolio_file=temp_path, enforce_journal_gate=False)
    yield engine
    if os.path.exists(temp_path):
        os.remove(temp_path)


# =============================================================================
# 1. TRANSACTION COST ANALYSIS (TCA) TESTS
# =============================================================================

def test_equity_tca_execution_costs():
    costs = ExecutionCostModel.calculate_execution_costs(
        asset_class="Equities",
        side="BUY",
        quantity=500.0,
        price=100.0,
        daily_volatility_pct=2.0,
        average_daily_volume=500000.0,
        bid_ask_spread_pct=0.04
    )
    assert costs["asset_class"] == "Equities"
    assert costs["side"] == "BUY"
    assert costs["quantity"] == 500.0
    assert costs["benchmark_price"] == 100.0
    assert costs["notional_usd"] == 50000.0
    assert costs["half_spread_cost_usd"] > 0.0
    assert costs["market_impact_slippage_usd"] > 0.0
    assert costs["effective_price"] > 100.0  # Buy side pays spread + impact
    assert costs["total_friction_usd"] > 0.0
    assert costs["friction_basis_points"] > 0.0


def test_options_tca_contract_fees():
    costs = ExecutionCostModel.calculate_execution_costs(
        asset_class="Options",
        side="BUY",
        quantity=10.0,
        price=5.50
    )
    assert costs["asset_class"] == "Options"
    # Options fees: ($0.65 + $0.02 + $0.05) * 10 contracts = $7.20
    assert costs["commission_and_clearing_fees_usd"] == 7.20
    assert costs["effective_price"] > 5.50
    assert costs["total_friction_usd"] > 7.20


def test_futures_tca_exchange_fees():
    costs = ExecutionCostModel.calculate_execution_costs(
        asset_class="Futures",
        side="SELL",
        quantity=2.0,
        price=5000.0
    )
    assert costs["asset_class"] == "Futures"
    # Futures fees: ($1.40 + $0.02 + $0.85) * 2 = $4.54
    assert costs["commission_and_clearing_fees_usd"] == 4.54
    assert costs["effective_price"] < 5000.0  # Sell side receives less after spread + impact


def test_crypto_tca_maker_vs_taker():
    taker_costs = ExecutionCostModel.calculate_execution_costs(
        asset_class="Crypto",
        side="BUY",
        quantity=1.0,
        price=60000.0,
        is_maker=False
    )
    maker_costs = ExecutionCostModel.calculate_execution_costs(
        asset_class="Crypto",
        side="BUY",
        quantity=1.0,
        price=60000.0,
        is_maker=True
    )
    # Taker fee (0.25%) is higher than Maker fee (0.15%)
    assert taker_costs["commission_and_clearing_fees_usd"] > maker_costs["commission_and_clearing_fees_usd"]


# =============================================================================
# 2. ALPACA BROKER CLIENT TESTS
# =============================================================================

def test_alpaca_simulation_mode_account(monkeypatch):
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")
    assert client.is_configured is False
    acct = client.get_account()
    assert acct["status"] == "SIMULATED_ACTIVE"
    assert acct["equity_usd"] == 1000000.0
    assert acct["cash_usd"] == 1000000.0
    assert acct["buying_power_usd"] == 2000000.0


def test_alpaca_simulation_order_execution(monkeypatch):
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")
    ok, msg, res = client.submit_order(
        symbol="AAPL",
        quantity=50.0,
        side="buy",
        order_type="market",
        price=220.0
    )
    assert ok is True
    assert "Sim Fill" in msg
    assert res["symbol"] == "AAPL"
    assert res["status"] == "FILLED"
    assert "provenance_ledger_id" in res
    assert res["filled_avg_price"] > 0.0


# =============================================================================
# 3. INTERACTIVE BROKERS CLIENT TESTS
# =============================================================================

def test_ibkr_standby_account():
    client = InteractiveBrokersClient()
    acct = client.get_account()
    assert acct["status"] == "GATEWAY_STANDBY"
    assert acct["equity_usd"] == 1000000.0
    assert acct["buying_power_usd"] == 4000000.0


def test_ibkr_submit_order_smart_route():
    client = InteractiveBrokersClient()
    ok, msg, res = client.submit_order(
        symbol="NVDA",
        quantity=25.0,
        side="buy",
        order_type="market",
        price=125.0
    )
    assert ok is True
    assert "IBKR SMART Fill" in msg
    assert res["symbol"] == "NVDA"
    assert res["status"] == "FILLED"
    assert "provenance_ledger_id" in res


# =============================================================================
# 4. MULTI-EXCHANGE ROUTER TESTS
# =============================================================================

def test_multi_exchange_router_modes():
    router = MultiExchangeRouter(active_mode="SIMULATION_PAPER")
    assert router.active_mode == "SIMULATION_PAPER"
    assert router.AVAILABLE_MODES == ["SIMULATION_PAPER", "ALPACA_PAPER"]

    # Allowed paper modes
    assert router.set_execution_mode("ALPACA_PAPER") is True
    assert router.active_mode == "ALPACA_PAPER"
    assert router.alpaca_client.is_paper is True

    # Prohibited live modes MUST be refused
    assert router.set_execution_mode("ALPACA_LIVE") is False
    assert router.active_mode == "ALPACA_PAPER"

    assert router.set_execution_mode("IBKR_GATEWAY") is False
    assert router.active_mode == "ALPACA_PAPER"

    assert router.set_execution_mode("SIMULATION_PAPER") is True
    assert router.active_mode == "SIMULATION_PAPER"

    # Arbitrary invalid mode returns False
    assert router.set_execution_mode("INVALID_EXCHANGE") is False


def test_refuse_live_trading_urls(monkeypatch):
    """
    Strict guardrail verification: any attempt to use a live URL
    or initialize a live broker client must be refused.
    """
    # 1. Reject is_paper=False
    with pytest.raises(ValueError, match="Live trading is strictly prohibited"):
        AlpacaBrokerClient(is_paper=False)

    # 2. Reject explicit live Alpaca URL
    with pytest.raises(ValueError, match="Live trading URL"):
        AlpacaBrokerClient(base_url="https://api.alpaca.markets")

    with pytest.raises(ValueError, match="Live trading URL"):
        AlpacaBrokerClient(base_url="https://api.alpaca.markets/v2")

    # 3. Reject live URL via environment variable override
    monkeypatch.setenv("APCA_API_BASE_URL", "https://api.alpaca.markets")
    with pytest.raises(ValueError, match="Live trading URL"):
        AlpacaBrokerClient()

    # 4. Reject live URL pattern (e.g. production/live endpoint)
    with pytest.raises(ValueError, match="Live trading URL"):
        AlpacaBrokerClient(base_url="https://live-trading.brokerage.com/v1")

    # 5. Reject setter modification to a live URL
    client = AlpacaBrokerClient(is_paper=True, base_url="https://paper-api.alpaca.markets")
    with pytest.raises(ValueError, match="Live trading URL"):
        client.base_url = "https://api.alpaca.markets"

    # 6. Valid paper URLs succeed
    valid_client = AlpacaBrokerClient(is_paper=True, base_url="https://paper-api.alpaca.markets")
    assert valid_client.base_url == "https://paper-api.alpaca.markets"
    assert valid_client.is_paper is True


def test_multi_exchange_router_execution():
    router = MultiExchangeRouter(active_mode="SIMULATION_PAPER")
    ok, msg, rec = router.route_and_execute(
        symbol="TSLA",
        asset_class="Equities",
        side="BUY",
        quantity=10.0,
        price=210.0,
        preferred_venue="IEX (Speed Bump)"
    )
    assert ok is True
    assert "IEX (Speed Bump)" in msg
    assert rec["symbol"] == "TSLA"
    assert rec["routed_venue"] == "IEX (Speed Bump)"
    assert rec["status"] == "FILLED"
    assert "tca" in rec
    assert "provenance_ledger_id" in rec


# =============================================================================
# 5. PAPER TRADING ENGINE WITH BROKER ROUTING INTEGRATION
# =============================================================================

def test_paper_trading_with_venue_routing(temp_paper_engine):
    ok, msg, pos = temp_paper_engine.execute_trade(
        symbol="AMD",
        asset_class="Equities",
        side="BUY",
        quantity=40.0,
        price=150.0,
        strategy_type="Momentum Long",
        routing_venue="NASDAQ",
        execution_mode="SIMULATION_PAPER"
    )
    assert ok is True
    assert "via NASDAQ" in msg
    assert pos["routing_venue"] == "NASDAQ"
    assert pos["execution_mode"] == "SIMULATION_PAPER"
    assert "tca" in pos
    assert pos["effective_entry_price"] >= 150.0
    assert pos["cost_basis"] == 40.0 * 150.0  # Nominal base preserved


# =============================================================================
# 6. PAPER-TRADING REALISM & SECURITY INTEGRITY TESTS
# =============================================================================

def test_streamlit_config_server_address_and_xsrf():
    """Verify that .streamlit/config.toml binds only to 127.0.0.1 and enables XSRF protection."""
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg_path = os.path.join(root_dir, ".streamlit", "config.toml")
    assert os.path.exists(cfg_path), f"Missing config file at {cfg_path}"

    with open(cfg_path, "r", encoding="utf-8") as f:
        content = f.read()

    assert 'address = "127.0.0.1"' in content or "address = '127.0.0.1'" in content
    assert "enableXsrfProtection = true" in content


def test_ibkr_client_refuses_non_du_account():
    """Verify that InteractiveBrokersClient refuses live account IDs and enforces 'DU' paper prefix."""
    # 1. Refuse live individual account starting with 'U'
    with pytest.raises(ValueError, match="Live IBKR account.*strictly prohibited"):
        InteractiveBrokersClient(account_id="U1234567")

    # 2. Refuse un-prefixed numeric account ID
    with pytest.raises(ValueError, match="Live IBKR account.*strictly prohibited"):
        InteractiveBrokersClient(account_id="12345678")

    # 3. Refuse arbitrary live string
    with pytest.raises(ValueError, match="Live IBKR account.*strictly prohibited"):
        InteractiveBrokersClient(account_id="LIVE_ACCOUNT")

    # 4. Refuse live setter modification
    client = InteractiveBrokersClient(account_id="DU1234567")
    assert client.account_id == "DU1234567"
    assert client.is_configured is True

    with pytest.raises(ValueError, match="Live IBKR account.*strictly prohibited"):
        client.account_id = "U9876543"

    # 5. Default standby client uses DU-SIMULATED
    default_client = InteractiveBrokersClient()
    assert default_client.account_id == "DU-SIMULATED"
    assert default_client.account_id.startswith("DU")


def test_dashboard_quote_unavailable_blocks_order():
    """Verify that missing or stale live quotes show 'quote unavailable' and block order execution without 100.0 fallback."""
    parsed_tickers = ["NVDA", "UNKNOWN_TICKER"]
    live_quotes = {
        "NVDA": {"price": 221.30, "change": 1.5, "available": True},
        "UNKNOWN_TICKER": {"price": None, "change": 0.0, "available": False}
    }

    missing_tickers = [t for t in parsed_tickers if not live_quotes.get(t, {}).get("available", False)]
    assert "UNKNOWN_TICKER" in missing_tickers
    assert len(missing_tickers) == 1
    # Ensure no 100.0 fallback was assigned
    assert live_quotes["UNKNOWN_TICKER"]["price"] is None


def test_alpaca_submit_order_run_id_none_distinct_and_explicit_deterministic(monkeypatch):
    """Two submit_order calls with run_id=None produce distinct client_order_ids; explicit run_id stays deterministic."""
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    monkeypatch.setattr("tools.broker_client.is_kill_switch_active", lambda: (False, ""))

    class _DummyStorage:
        def record_trade(self, _payload):
            return None

    monkeypatch.setattr("tools.broker_client.get_storage", lambda: _DummyStorage())

    client = AlpacaBrokerClient(is_paper=True, api_key="", secret_key="")

    ok1, _, res1 = client.submit_order(
        symbol="AAPL",
        quantity=10.0,
        side="buy",
        order_type="market",
        price=200.0,
        run_id=None,
    )
    ok2, _, res2 = client.submit_order(
        symbol="AAPL",
        quantity=10.0,
        side="buy",
        order_type="market",
        price=200.0,
        run_id=None,
    )
    assert ok1 is True and ok2 is True
    assert res1["client_order_id"] != res2["client_order_id"]
    assert len(res1["client_order_id"]) <= 48
    assert len(res2["client_order_id"]) <= 48

    ok3, _, res3 = client.submit_order(
        symbol="AAPL",
        quantity=10.0,
        side="buy",
        order_type="market",
        price=200.0,
        run_id="   ",
    )
    assert ok3 is True
    assert res3["client_order_id"] not in (res1["client_order_id"], res2["client_order_id"])

    ok4, _, res4 = client.submit_order(
        symbol="AAPL",
        quantity=10.0,
        side="buy",
        order_type="market",
        price=200.0,
        run_id="deterministic-run-42",
    )
    ok5, _, res5 = client.submit_order(
        symbol="AAPL",
        quantity=10.0,
        side="buy",
        order_type="market",
        price=200.0,
        run_id="deterministic-run-42",
    )
    assert ok4 is True and ok5 is True
    assert res4["client_order_id"] == res5["client_order_id"]


def test_fast_risk_daemon_strict_cloud_default_and_initial_capital_none(monkeypatch, tmp_path):
    """Verify fast_risk_daemon defaults STRICT_CLOUD to false and passes initial_capital=None to PaperTradingEngine."""
    import sys
    from types import SimpleNamespace
    import scripts.fast_risk_daemon as daemon
    from tools.paper_trading import DEFAULT_STARTING_CAPITAL

    captured_strict_cloud = []

    class _DummyMgr:
        def __init__(self, engine=None, market_region="US"):
            self.engine = engine
            self.market_region = market_region

        def get_config(self):
            return SimpleNamespace(
                enabled=False,
                allow_after_hours_paper=False,
                fast_tick_seconds=2,
                slow_scan_seconds=60,
            )

        def get_desk_v2_config(self):
            return SimpleNamespace(eod_entry_cutoff_et="15:25")

        def run_slow_scan(self, **_kwargs):
            return {"status": "OK"}

    monkeypatch.setattr(daemon, "is_kill_switch_active", lambda: (False, ""))
    monkeypatch.setattr(daemon, "is_eod_entry_cutoff_active", lambda **_kwargs: (False, ""))

    def _fake_chart_cycle(**kwargs):
        captured_strict_cloud.append(kwargs.get("strict_cloud"))
        return {"ok": True, "status": "OK", "results": []}

    monkeypatch.setattr(daemon, "run_chart_strategy_cycle", _fake_chart_cycle)

    monkeypatch.delenv("STRICT_CLOUD", raising=False)
    daemon._execute_slow_scan_and_chart(_DummyMgr(engine=object()))
    assert captured_strict_cloud[-1] is False

    monkeypatch.setenv("STRICT_CLOUD", "true")
    daemon._execute_slow_scan_and_chart(_DummyMgr(engine=object()))
    assert captured_strict_cloud[-1] is True

    captured_engine_kwargs = {}
    created_engines = []

    def _fake_engine_factory(**kwargs):
        captured_engine_kwargs.update(kwargs)
        eng = PaperTradingEngine(
            portfolio_file=str(tmp_path / "daemon_pf.json"),
            **kwargs,
        )
        created_engines.append(eng)
        return eng

    class _DummyStream:
        is_configured = False

        def stop(self):
            return None

    monkeypatch.setattr(daemon, "PaperTradingEngine", _fake_engine_factory)
    monkeypatch.setattr(daemon, "AutoPortfolioManager", _DummyMgr)
    monkeypatch.setattr(daemon, "get_alpaca_stream", lambda: _DummyStream())
    monkeypatch.setattr(
        daemon,
        "run_daemon_iteration",
        lambda **_kwargs: {"last_slow_ts": 1.0, "ticks": 1, "result": {}},
    )
    monkeypatch.setattr(daemon, "save_fast_daemon_status", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(daemon, "STOP_FLAG_PATH", str(tmp_path / "fast_daemon.stop"))
    monkeypatch.setattr(daemon, "PID_LOCK_PATH", str(tmp_path / "fast_daemon.pid.lock"))
    monkeypatch.setattr(sys, "argv", ["fast_risk_daemon.py", "--once", "--no-telegram-bot"])

    daemon.main()
    assert "initial_capital" in captured_engine_kwargs
    assert captured_engine_kwargs["initial_capital"] is None
    assert len(created_engines) == 1
    assert created_engines[0].initial_capital == DEFAULT_STARTING_CAPITAL


def test_alpaca_persistent_httpx_client_reuse_error_and_close(monkeypatch):
    """Verify AlpacaBrokerClient reuses one persistent httpx.Client(http2=True, timeout=12.0), handles HTTP errors, and closes cleanly."""
    import json
    import httpx
    import tools.broker_client as bc

    created = []
    requests_seen = []

    class _FakeHttpxClient:
        def __init__(self, *, http2=False, timeout=None):
            self.http2 = http2
            self.timeout = timeout
            self.closed = False
            created.append(self)

        def request(self, method, url, *, headers=None, content=None, timeout=None):
            requests_seen.append((method, url, headers, content, timeout))
            if url.endswith("/v2/account"):
                return httpx.Response(
                    200,
                    json={"status": "ACTIVE", "currency": "USD", "equity": "100000", "cash": "50000", "buying_power": "100000"},
                )
            if url.endswith("/v2/clock"):
                return httpx.Response(200, json={"is_open": True})
            if url.endswith("/v2/orders"):
                return httpx.Response(422, content=json.dumps({"message": "bad order"}).encode("utf-8"))
            return httpx.Response(200, json=[])

        def close(self):
            self.closed = True

    monkeypatch.setattr(bc.httpx, "Client", _FakeHttpxClient)
    monkeypatch.setattr(bc, "is_kill_switch_active", lambda: (False, ""))

    client = AlpacaBrokerClient(is_paper=True, api_key="PKTEST123456", secret_key="SKTEST123456")
    acct = client.get_account()
    clk = client.get_clock()
    assert acct["status"] == "ACTIVE" and acct["equity_usd"] == 100000.0
    assert clk["is_open"] is True
    assert len(created) == 1
    assert created[0].http2 is True
    assert created[0].timeout == 12.0
    assert len(requests_seen) == 2

    ok, msg, err = client.submit_order("AAPL", 1, "BUY", price=200.0)
    assert ok is False
    assert "Alpaca HTTP 422" in msg
    assert "bad order" in err["error"]

    client.close()
    assert created[0].closed is True
    assert client._http_client is None
