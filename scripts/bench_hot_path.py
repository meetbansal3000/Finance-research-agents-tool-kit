"""
scripts/bench_hot_path.py
Benchmark `AutoPortfolioManager.run_fast_tick` hot-path latency offline.

Sets up an isolated temporary portfolio with:
- 5 open equity positions
- 15 cached candidates in `mc_stats_cache`
- Explicit `quotes_override` covering all 20 symbols (zero network I/O)

Measures 50 iterations and prints p50, p95, and p99 latency in milliseconds.
Never touches live `journal/paper_portfolio.json` or live production alerts.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

import numpy as np

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools.auto_portfolio_manager import (
    AutoPilotConfig,
    AutoPortfolioManager,
    save_auto_pilot_config,
    save_auto_pilot_state,
)
from tools.desk_config import DeskV2Config, save_desk_v2_config
from tools.paper_trading import PaperTradingEngine

OPEN_SYMBOLS = [
    ("AAPL", 225.0, 20.0),
    ("MSFT", 415.0, 10.0),
    ("NVDA", 135.0, 30.0),
    ("AMZN", 205.0, 20.0),
    ("GOOGL", 180.0, 25.0),
]

CACHED_CANDIDATES = [
    ("META", 590.0),
    ("AVGO", 185.0),
    ("AMD", 155.0),
    ("PLTR", 65.0),
    ("JPM", 235.0),
    ("GS", 545.0),
    ("V", 310.0),
    ("MA", 515.0),
    ("UNH", 580.0),
    ("LLY", 810.0),
    ("XOM", 118.0),
    ("CAT", 385.0),
    ("COST", 910.0),
    ("SPY", 595.0),
    ("QQQ", 510.0),
]


def run_benchmark(iterations: int = 50) -> dict[str, float]:
    now_et = datetime.datetime(2026, 12, 17, 11, 0, 0, tzinfo=ZoneInfo("America/New_York"))

    with tempfile.TemporaryDirectory(prefix="meridian_bench_") as tmp_dir:
        pf_path = os.path.join(tmp_dir, "paper_portfolio.json")
        cfg_path = os.path.join(tmp_dir, "auto_pilot_config.json")
        state_path = os.path.join(tmp_dir, "auto_pilot_state.json")
        log_path = os.path.join(tmp_dir, "auto_pilot_log.jsonl")
        desk_cfg_path = os.path.join(tmp_dir, "desk_v2_config.json")
        ai_cache_path = os.path.join(tmp_dir, "ai_committee_cache.json")

        save_desk_v2_config(DeskV2Config(), desk_cfg_path)
        with open(ai_cache_path, "w", encoding="utf-8") as fh:
            json.dump({"portfolio_stance": "NEUTRAL", "candidate_verdicts": {}, "position_verdicts": {}}, fh)

        engine = PaperTradingEngine(
            portfolio_file=pf_path,
            initial_capital=250_000.0,
            enforce_journal_gate=False,
            real_brokerage_mode=True,
        )

        quotes_override: dict[str, float] = {}
        for sym, px, qty in OPEN_SYMBOLS:
            ok, msg, _ = engine.execute_trade(
                symbol=sym,
                asset_class="Equities",
                side="BUY",
                quantity=qty,
                price=px,
                current_time=now_et,
                enforce_market_hours=False,
                queue_if_closed=False,
                apply_tca_to_cost_basis=False,
            )
            if not ok:
                raise RuntimeError(f"Failed to seed benchmark position {sym}: {msg}")
            quotes_override[sym] = round(px * 1.002, 2)

        mc_stats_cache: dict[str, dict[str, object]] = {}
        for idx, (sym, px) in enumerate(CACHED_CANDIDATES):
            quotes_override[sym] = round(px * 1.001, 2)
            mc_stats_cache[sym] = {
                "anchor_price": px,
                "mu_daily": 0.0005 + (idx % 3) * 0.0002,
                "sigma_daily": 0.014 + (idx % 4) * 0.003,
                "skewness": -0.1,
                "bias": "LONG",
                "trend": "UPTREND",
                "momentum_score": 65,
                "rsi14": 56.0,
                "avg_volume": 500_000.0,
                "atr14": round(px * 0.018, 2),
                "gs_vol_pct": 22.0,
                "gs_beta": 1.05,
            }

        cfg = AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=True,
            auto_deploy_cash=True,
            enable_mc_decision_engine=True,
            mc_fast_tick_invest=True,
            mc_paths=2000,
            mc_horizon_days=20,
            mirror_to_alpaca=False,
        )
        save_auto_pilot_config(cfg, cfg_path)
        save_auto_pilot_state(
            {
                "high_water_marks": {},
                "mc_stats_cache": mc_stats_cache,
                "daily_circuit_breakers": {
                    "date": now_et.date().isoformat(),
                    "day_open_equity": 250_000.0,
                    "tripped": False,
                    "triggers": [],
                    "alert_dispatched": False,
                },
                "symbol_exit_timestamps": {},
                "symbol_daily_entries": {},
            },
            state_path,
        )

        mgr = AutoPortfolioManager(
            engine=engine,
            config_path=cfg_path,
            state_path=state_path,
            log_path=log_path,
            desk_v2_config_path=desk_cfg_path,
            ai_cache_path=ai_cache_path,
        )

        # Warm-up tick to initialize NumPy noise bank and import caches
        mgr.run_fast_tick(
            execute_trades=False,
            force_after_hours=True,
            quotes_override=quotes_override,
            now_et_override=now_et,
        )

        latencies_ms: list[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            res = mgr.run_fast_tick(
                execute_trades=False,
                force_after_hours=True,
                quotes_override=quotes_override,
                now_et_override=now_et,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            if res["open_positions"] != len(OPEN_SYMBOLS):
                raise RuntimeError(f"Expected {len(OPEN_SYMBOLS)} open positions, got {res['open_positions']}")

        arr = np.array(latencies_ms, dtype=float)
        metrics = {
            "iterations": float(iterations),
            "open_positions": float(len(OPEN_SYMBOLS)),
            "cached_candidates": float(len(CACHED_CANDIDATES)),
            "p50_ms": float(np.percentile(arr, 50)),
            "p95_ms": float(np.percentile(arr, 95)),
            "p99_ms": float(np.percentile(arr, 99)),
            "min_ms": float(np.min(arr)),
            "max_ms": float(np.max(arr)),
            "mean_ms": float(np.mean(arr)),
        }
        print(
            f"run_fast_tick benchmark ({iterations} iterations, "
            f"{len(OPEN_SYMBOLS)} open positions, {len(CACHED_CANDIDATES)} cached candidates):"
        )
        print(
            f"  p50={metrics['p50_ms']:.2f} ms | p95={metrics['p95_ms']:.2f} ms | "
            f"p99={metrics['p99_ms']:.2f} ms | min={metrics['min_ms']:.2f} ms | "
            f"max={metrics['max_ms']:.2f} ms | mean={metrics['mean_ms']:.2f} ms"
        )
        return metrics


if __name__ == "__main__":
    run_benchmark(iterations=50)
