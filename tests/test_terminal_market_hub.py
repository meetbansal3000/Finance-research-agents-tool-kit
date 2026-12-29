"""Offline tests for LiveBarAggregator, stitch_bars, MarketHub multi-client fan-out, and SIM mode."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List

from terminal.cache import SQLiteTTLCache
from terminal.config import TerminalConfig
from terminal.market_hub import LiveBarAggregator, MarketHub
from terminal.providers.base import OHLCVBar, TickEvent


class _FakeWebSocket:
    def __init__(self, fail_on_send: bool = False) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.fail_on_send = fail_on_send

    async def send_json(self, payload: Dict[str, Any]) -> None:
        if self.fail_on_send:
            raise RuntimeError("socket disconnected")
        self.sent.append(payload)


def test_live_bar_aggregator_bucket_rollover_1m_5m_1d():
    agg = LiveBarAggregator()
    # Base timestamp aligned to exact midnight UTC: 2026-12-23T00:00:00Z = 1798070400
    day0 = 86400 * 20810  # exact multiple of 86400, 300, 60

    # Tick 1 inside first 1m, 5m, 1D bucket
    agg.ingest_tick(
        TickEvent(symbol="SPY", price=590.0, size=100.0, timestamp=day0 + 10),
        timeframes=("1m", "5m", "1D"),
    )
    # Tick 2 inside same 1m bucket -> updates high/close/volume
    agg.ingest_tick(
        TickEvent(symbol="SPY", price=592.5, size=50.0, timestamp=day0 + 45),
        timeframes=("1m", "5m", "1D"),
    )
    bar_1m = agg.get_forming_bar("SPY", "1m")
    assert bar_1m is not None
    assert bar_1m.time == day0
    assert bar_1m.open == 590.0
    assert bar_1m.high == 592.5
    assert bar_1m.low == 590.0
    assert bar_1m.close == 592.5
    assert bar_1m.volume == 150.0

    # Tick 3 rolls over 1m bucket (+65s), stays in same 5m & 1D bucket
    agg.ingest_tick(
        TickEvent(symbol="SPY", price=589.0, size=25.0, timestamp=day0 + 65),
        timeframes=("1m", "5m", "1D"),
    )
    bar_1m_new = agg.get_forming_bar("SPY", "1m")
    bar_5m = agg.get_forming_bar("SPY", "5m")
    bar_1d = agg.get_forming_bar("SPY", "1D")
    assert bar_1m_new is not None and bar_1m_new.time == day0 + 60
    assert bar_1m_new.open == 589.0 and bar_1m_new.volume == 25.0
    assert bar_5m is not None and bar_5m.time == day0 and bar_5m.low == 589.0 and bar_5m.volume == 175.0
    assert bar_1d is not None and bar_1d.time == day0 and bar_1d.high == 592.5 and bar_1d.low == 589.0

    # Tick 4 rolls over 5m bucket (+310s), stays in same 1D bucket
    agg.ingest_tick(
        TickEvent(symbol="SPY", price=594.0, size=40.0, timestamp=day0 + 310),
        timeframes=("1m", "5m", "1D"),
    )
    bar_5m_new = agg.get_forming_bar("SPY", "5m")
    assert bar_5m_new is not None and bar_5m_new.time == day0 + 300
    assert bar_5m_new.open == 594.0 and bar_5m_new.volume == 40.0
    assert agg.get_forming_bar("SPY", "1D").time == day0
    assert agg.get_forming_bar("SPY", "1D").high == 594.0

    # Tick 5 rolls over 1D bucket (+86405s)
    agg.ingest_tick(
        TickEvent(symbol="SPY", price=596.0, size=10.0, timestamp=day0 + 86405),
        timeframes=("1m", "5m", "1D"),
    )
    bar_1d_new = agg.get_forming_bar("SPY", "1D")
    assert bar_1d_new is not None and bar_1d_new.time == day0 + 86400
    assert bar_1d_new.open == 596.0 and bar_1d_new.volume == 10.0

    # Out-of-order stale tick before active bucket is ignored
    res_stale = agg.ingest_tick(
        TickEvent(symbol="SPY", price=500.0, size=999.0, timestamp=day0 + 10),
        timeframes=("1D",),
    )
    assert res_stale == {}
    assert agg.get_forming_bar("SPY", "1D").low == 596.0


def test_stitch_bars_deduplication_and_ordering():
    agg = LiveBarAggregator()
    history = [
        OHLCVBar(time=120, open=101.0, high=102.0, low=100.0, close=101.5, volume=10.0),
        OHLCVBar(time=60, open=100.0, high=101.0, low=99.0, close=100.5, volume=20.0),
        OHLCVBar(time=120, open=101.0, high=103.0, low=100.0, close=102.0, volume=15.0),  # duplicate time
    ]
    agg.seed_bars("AAPL", "1m", history)
    # Ingest live tick inside time=120 bucket (replaces historical bar at 120)
    agg.ingest_tick(TickEvent(symbol="AAPL", price=104.0, size=5.0, timestamp=125.0), timeframes=("1m",))
    stitched = agg.stitch_bars("AAPL", "1m", history)
    assert [b.time for b in stitched] == [60, 120]
    assert stitched[-1].high == 104.0
    assert stitched[-1].close == 104.0

    # Ingest live tick in next bucket time=180 (appends new bar)
    agg.ingest_tick(TickEvent(symbol="AAPL", price=105.0, size=8.0, timestamp=185.0), timeframes=("1m",))
    stitched2 = agg.stitch_bars("AAPL", "1m", history)
    assert [b.time for b in stitched2] == [60, 120, 180]
    assert stitched2[-1].open == 105.0


def test_market_hub_multi_client_ws_fanout_and_dead_client_cleanup(tmp_path: Path):
    async def _run():
        cfg = TerminalConfig(cache_db=tmp_path / "hub_fanout.db", alpaca_api_key="", alpaca_secret_key="")
        cache = SQLiteTTLCache(cfg.cache_db)
        hub = MarketHub(config=cfg, cache=cache, sim_interval=0.05)

        ws_a = _FakeWebSocket()
        ws_b = _FakeWebSocket()
        ws_dead = _FakeWebSocket(fail_on_send=True)

        cid_a = await hub.register_client(ws_a, sim=False)
        cid_b = await hub.register_client(ws_b, sim=False)
        cid_dead = await hub.register_client(ws_dead, sim=False)

        await hub.subscribe(cid_a, ["SPY", "BTC/USD"], timeframe="1m")
        await hub.subscribe(cid_b, ["SPY"], timeframe="5m")
        await hub.subscribe(cid_dead, ["SPY"], timeframe="1m")

        assert hub.status()["connected_clients"] == 3
        assert hub.get_subscribed_symbols() == ["BTC/USD", "SPY"]

        await hub.publish_tick(
            TickEvent(symbol="SPY", price=590.5, size=20.0, timestamp=1798070410.0, asset_class="equity", source="sim")
        )
        await hub.publish_tick(
            TickEvent(
                symbol="BTC/USD", price=95100.0, size=0.5, timestamp=1798070415.0, asset_class="crypto", source="sim"
            )
        )

        # Dead client auto-removed on failed send
        assert hub.status()["connected_clients"] == 2

        # Client A receives SPY tick+bar and BTC/USD tick+bar (4 frames)
        assert len(ws_a.sent) == 4
        assert [m["type"] for m in ws_a.sent] == ["tick", "bar", "tick", "bar"]
        assert ws_a.sent[1]["timeframe"] == "1m"
        assert ws_a.sent[2]["symbol"] == "BTC/USD"

        # Client B receives ONLY SPY tick+bar with 5m timeframe (2 frames)
        assert len(ws_b.sent) == 2
        assert ws_b.sent[0]["symbol"] == "SPY"
        assert ws_b.sent[1]["timeframe"] == "5m"

        await hub.unsubscribe(cid_a, ["BTC/USD"])
        assert hub.get_subscribed_symbols() == ["SPY"]

        await hub.unregister_client(cid_a)
        await hub.unregister_client(cid_b)
        assert hub.status()["connected_clients"] == 0
        await hub.stop()
        cache.close()

    asyncio.run(_run())


def test_market_hub_synthetic_sim_mode_ticks_and_bars(tmp_path: Path):
    async def _run():
        cfg = TerminalConfig(
            cache_db=tmp_path / "hub_sim.db",
            alpaca_api_key="",
            alpaca_secret_key="",
            sim_mode=False,
        )
        cache = SQLiteTTLCache(cfg.cache_db)
        hub = MarketHub(config=cfg, cache=cache, sim_interval=0.03)
        await hub.start()

        try:
            ws = _FakeWebSocket()
            cid = await hub.register_client(ws, sim=True)
            assert hub.sim_mode is True

            await hub.subscribe(cid, ["SPY", "BTC/USD"], timeframe="1m")
            # Wait briefly for synthetic SIM loop to emit frames
            await asyncio.sleep(0.15)

            assert len(ws.sent) >= 2
            tick_frames = [m for m in ws.sent if m["type"] == "tick"]
            bar_frames = [m for m in ws.sent if m["type"] == "bar"]
            assert len(tick_frames) >= 1
            assert len(bar_frames) >= 1
            assert all(f["source"] == "sim" for f in tick_frames)

            # Historical synthetic SIM bars work 100% offline when Alpaca keys missing
            res = await hub.get_bars("BTC/USD", timeframe="1h", limit=25, sim=True)
            assert res["symbol"] == "BTC/USD"
            assert res["source"] == "sim"
            assert len(res["bars"]) == 25
            times = [b["time"] for b in res["bars"]]
            assert times == sorted(set(times))
        finally:
            await hub.stop()
            cache.close()

    asyncio.run(_run())


def test_market_hub_extended_timeframes_and_range_sim_bars(tmp_path: Path):
    async def _run():
        cfg = TerminalConfig(
            cache_db=tmp_path / "hub_ranges.db",
            alpaca_api_key="",
            alpaca_secret_key="",
            sim_mode=True,
        )
        cache = SQLiteTTLCache(cfg.cache_db)
        hub = MarketHub(config=cfg, cache=cache, sim_interval=0.05)

        try:
            res_1w = await hub.get_bars("NVDA", timeframe="1W", limit=52, sim=True)
            assert res_1w["timeframe"] == "1W"
            assert len(res_1w["bars"]) == 52

            res_1m = await hub.get_bars("NVDA", timeframe="1M", limit=300, sim=True)
            assert res_1m["timeframe"] == "1M"
            assert len(res_1m["bars"]) == 22

            res_3m = await hub.get_bars("NVDA", timeframe="3M", limit=300, sim=True)
            assert res_3m["timeframe"] == "3M"
            assert len(res_3m["bars"]) == 65

            res_6m = await hub.get_bars("NVDA", timeframe="6M", limit=300, sim=True)
            assert res_6m["timeframe"] == "6M"
            assert len(res_6m["bars"]) == 130

            res_all = await hub.get_bars("NVDA", timeframe="ALL", limit=240, sim=True)
            assert res_all["timeframe"] == "ALL"
            assert len(res_all["bars"]) == 240

            # Weekly & monthly tick aggregation updates active bar without errors
            updated = hub.aggregator.ingest_tick(
                TickEvent(symbol="NVDA", price=140.0, size=100.0, timestamp=time.time() + 10.0)
            )
            assert {"1m", "5m", "15m", "1h", "1D", "1W", "1M", "3M", "6M", "ALL"}.issubset(
                updated.keys()
            )
        finally:
            await hub.stop()
            cache.close()

    asyncio.run(_run())


def test_market_hub_blends_consolidated_volume_non_blocking(tmp_path: Path, monkeypatch):
    """Daily+ IEX bars return immediately and blend cached consolidated yfinance volumes."""
    from terminal.providers.alpaca_feed import AlpacaMarketProvider
    from terminal.providers.base import OHLCVBar

    async def _run():
        cfg = TerminalConfig(
            cache_db=tmp_path / "hub_vol_blend.db",
            alpaca_api_key="test-key",
            alpaca_secret_key="test-secret",
            market_feed="iex",
            sim_mode=False,
        )
        cache = SQLiteTTLCache(cfg.cache_db)

        class _FakeRealAlpaca(AlpacaMarketProvider):
            async def get_bars(self, symbol: str, timeframe: str = "1D", limit: int = 300):
                # 2026-12-29T05:00:00Z = 1798520400 with partial IEX volume
                return {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bars": [
                        OHLCVBar(
                            time=1798520400,
                            open=344.2,
                            high=345.1,
                            low=341.6,
                            close=343.4,
                            volume=563_206.0,
                            symbol=symbol,
                            timeframe=timeframe,
                        )
                    ],
                    "warnings": [],
                    "source": "alpaca",
                }

        monkeypatch.setattr(
            "terminal.market_hub._fetch_yf_consolidated_volumes",
            lambda sym, tf: {"2026-12-29": 41_500_000.0},
        )

        alpaca = _FakeRealAlpaca(config=cfg, cache=cache)
        hub = MarketHub(config=cfg, cache=cache, alpaca_provider=alpaca, sim_interval=0.1)
        try:
            # First call returns immediately (non-blocking) while scheduling background warm
            first = await hub.get_bars("AAPL", timeframe="1D", limit=10)
            assert first["source"] == "alpaca"
            assert first["bars"][0]["volume"] == 563_206.0

            # Allow background task to finish warming SQLite cache
            await asyncio.sleep(0.05)

            second = await hub.get_bars("AAPL", timeframe="1D", limit=10)
            assert second["volume_source"] == "consolidated_yfinance"
            assert second["bars"][0]["close"] == 343.4
            assert second["bars"][0]["volume"] == 41_500_000.0
        finally:
            await hub.stop()
            await alpaca.aclose()
            cache.close()

    asyncio.run(_run())
