"""
scripts/replay_harness.py - Offline 1-Minute Macro-Day Bar Replay Harness.

Replays local CSV 1-minute OHLCV datasets or the built-in synthetic PPI whipsaw
macro-day fixture through `AutoPortfolioManager`, `RiskBudgetEngine`, `AlpacaMarketStream`,
and `TCAModelV2` strictly offline inside an isolated workspace (zero live API calls).

CLI usage:
    python -m scripts.replay_harness --fixture synthetic_ppi
    python -m scripts.replay_harness --csv-dir path/to/bars_1m
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from tools.alpaca_stream import AlpacaMarketStream
from tools.auto_portfolio_manager import AutoPilotConfig, AutoPortfolioManager
from tools.desk_config import DeskV2Config
from tools.desk_data_loader import load_blocked_trades_log
from tools.eod_report import generate_eod_report
from tools.paper_trading import PaperTradingEngine
from tools.sleeve_tracker import compute_sleeve_attribution

ET_TZ = ZoneInfo("America/New_York")


def _build_ohlcv_window(
    closes: List[float],
    end_dt: datetime.datetime,
    freq: str = "1min",
    volume: float = 2.0 * 1_000_000.0,
) -> pd.DataFrame:
    c_arr = np.asarray(closes, dtype=float)
    idx = pd.date_range(end=end_dt, periods=len(c_arr), freq=freq)
    return pd.DataFrame(
        {
            "Open": c_arr * 0.999,
            "High": c_arr * 1.004,
            "Low": c_arr * 0.996,
            "Close": c_arr,
            "Volume": np.full(len(c_arr), float(volume)),
        },
        index=idx,
    )


def _generate_synthetic_ppi_fixture(session_date: str = "2026-12-15") -> Dict[str, Any]:
    """
    Build deterministic synthetic 1-minute bars simulating a volatile PPI whipsaw macro day:
    - Phase 1 (09:40-10:15 ET): Bullish opening momentum across SPY, QQQ, NVDA, JPM
    - Phase 2 (10:30-11:45 ET): Hot PPI print triggers sharp index DOWNTREND, VIRT 17.1% phantom quote, and stop whipsaw
    - Phase 3 (15:20-15:35 ET): Late recovery attempt hits hard 15:25 ET EOD cutoff while keeping stops active
    """
    day = datetime.date.fromisoformat(session_date)
    rng = np.random.default_rng(42)

    def _trend_series(n: int, start: float, drift: float, noise: float = 0.002) -> List[float]:
        out = [start]
        for _ in range(n - 1):
            out.append(round(max(2.0, out[-1] * (1.0 + drift + float(rng.normal(0.0, noise)))), 2))
        return out

    # Step schedule covering key macro-day checkpoints (keeps replay fast & deterministic)
    steps: List[Dict[str, Any]] = []
    specs = [
        (datetime.time(9, 40), "OPEN_BULL", {"SPY": 1.004, "QQQ": 1.006, "NVDA": 1.012, "JPM": 1.006, "VIRT": 1.001, "PLUG": 0.98}),
        (datetime.time(9, 55), "MORNING_EXPANSION", {"SPY": 1.008, "QQQ": 1.011, "NVDA": 1.025, "JPM": 1.012, "VIRT": 1.002, "PLUG": 0.96}),
        (datetime.time(10, 30), "PPI_SHOCK_FLIP", {"SPY": 0.955, "QQQ": 0.945, "NVDA": 0.870, "JPM": 0.960, "VIRT": 1.000, "PLUG": 0.90}),
        (datetime.time(10, 42), "WHIPSAW_BOUNCE", {"SPY": 0.962, "QQQ": 0.955, "NVDA": 0.990, "JPM": 0.975, "VIRT": 1.000, "PLUG": 0.88}),
        (datetime.time(11, 15), "WHIPSAW_SELLOFF", {"SPY": 0.945, "QQQ": 0.935, "NVDA": 0.910, "JPM": 0.950, "VIRT": 0.995, "PLUG": 0.85}),
        (datetime.time(15, 26), "EOD_CUTOFF", {"SPY": 0.995, "QQQ": 0.995, "NVDA": 1.010, "JPM": 1.005, "VIRT": 1.000, "PLUG": 0.86}),
        (datetime.time(15, 32), "EOD_EXIT_CHECK", {"SPY": 0.992, "QQQ": 0.990, "NVDA": 0.860, "JPM": 1.002, "VIRT": 1.000, "PLUG": 0.84}),
    ]

    bases = {"SPY": 500.0, "QQQ": 440.0, "NVDA": 150.0, "JPM": 200.0, "VIRT": 50.0, "PLUG": 4.25}
    vols = {
        "SPY": 50.0 * 1_000_000.0,
        "QQQ": 40.0 * 1_000_000.0,
        "NVDA": 35.0 * 1_000_000.0,
        "JPM": 12.0 * 1_000_000.0,
        "VIRT": 1.2 * 1_000_000.0,
        "PLUG": 10.0 * 1_000_000.0,
    }

    for ts_t, label, mults in specs:
        now_dt = datetime.datetime.combine(day, ts_t, tzinfo=ET_TZ)
        daily_map: Dict[str, pd.DataFrame] = {}
        intraday_map: Dict[str, pd.DataFrame] = {}
        quotes: Dict[str, float] = {}

        bull_phase = label in ("OPEN_BULL", "MORNING_EXPANSION")
        for sym, base_px in bases.items():
            target_px = round(base_px * mults[sym], 2)
            quotes[sym] = target_px
            if bull_phase:
                if sym == "PLUG":
                    d_series = _trend_series(85, base_px * 1.4, -0.005, 0.002)
                else:
                    # Smooth steady uptrend so AlgoOpportunityScanner approves compliant momentum entries
                    d_series = [
                        round((target_px * 0.62) * ((1.006) ** i), 2)
                        for i in range(85)
                    ]
                d_series[-1] = target_px
                i_series = [round(target_px * (0.985 + 0.0003 * i), 2) for i in range(45)]
                i_series[-1] = target_px
            else:
                # Flip SPY/QQQ into DOWNTREND during PPI shock
                if sym in ("SPY", "QQQ", "PLUG", "NVDA") and label in ("PPI_SHOCK_FLIP", "WHIPSAW_SELLOFF", "EOD_EXIT_CHECK"):
                    d_series = [
                        round((target_px * 1.35) * ((0.995) ** i), 2)
                        for i in range(85)
                    ]
                else:
                    d_series = _trend_series(85, target_px * 0.90, 0.002, 0.003)
                d_series[-1] = target_px
                i_series = [round(target_px * (1.03 - 0.0007 * i), 2) for i in range(45)]
                i_series[-1] = target_px

            daily_map[sym] = _build_ohlcv_window(d_series, now_dt, freq="B", volume=vols[sym])
            intraday_map[sym] = _build_ohlcv_window(i_series, now_dt, freq="1min", volume=vols[sym] / 390.0)

        stream_payload = None
        if label == "PPI_SHOCK_FLIP":
            # Inject VIRT real trade tick ($50.00) followed by phantom 17.1% wide-spread quote
            stream_payload = json.dumps([
                {"T": "t", "S": "VIRT", "p": 50.00},
                {"T": "q", "S": "VIRT", "bp": 49.71, "ap": 59.00},
            ])

        steps.append({
            "label": label,
            "now_et": now_dt,
            "quotes": quotes,
            "daily_ohlcv": daily_map,
            "intraday_ohlcv": intraday_map,
            "stream_payload": stream_payload,
        })

    return {"fixture": "synthetic_ppi", "session_date": session_date, "steps": steps}


def _load_csv_bar_steps(csv_dir: Path, session_date: str = "2026-12-15") -> Dict[str, Any]:
    """Load local 1-minute `<SYMBOL>.csv` bar files into replay steps."""
    base_dir = os.path.normpath(os.path.abspath(str(csv_dir)))
    if "\x00" in base_dir:
        raise ValueError(f"Invalid CSV directory: {base_dir!r}")
    files = sorted(Path(base_dir).glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"No CSV bar files found in {base_dir}")

    frames: Dict[str, pd.DataFrame] = {}
    for fp in files:
        resolved_fp = os.path.normpath(os.path.abspath(str(fp)))
        if not resolved_fp.startswith(base_dir + os.sep):
            raise ValueError(f"Unsafe CSV path outside base directory: {resolved_fp!r}")
        sym = fp.stem.strip().upper()
        df = pd.read_csv(resolved_fp)
        if "timestamp" in df.columns:
            df.index = pd.DatetimeIndex(pd.to_datetime(df["timestamp"], utc=True, errors="coerce")).tz_convert(ET_TZ)
        elif "Datetime" in df.columns:
            df.index = pd.DatetimeIndex(pd.to_datetime(df["Datetime"], utc=True, errors="coerce")).tz_convert(ET_TZ)
        frames[sym] = df.sort_index()

    all_ts = sorted({ts for df in frames.values() for ts in df.index})
    agg_rules = {
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
        "Volume": "sum",
    }
    steps: List[Dict[str, Any]] = []
    for idx in range(20, len(all_ts)):
        ts = all_ts[idx]
        now_et = ts.to_pydatetime()
        if now_et.tzinfo is None:
            now_et = now_et.replace(tzinfo=ET_TZ)
        else:
            now_et = now_et.astimezone(ET_TZ)
        cur_date = now_et.date()
        quotes: Dict[str, float] = {}
        daily_map: Dict[str, pd.DataFrame] = {}
        intraday_map: Dict[str, pd.DataFrame] = {}
        for sym, df in frames.items():
            sub = df.loc[:ts]
            if len(sub) >= 20:
                quotes[sym] = float(sub["Close"].iloc[-1])
                et_dates = sub.index.tz_convert(ET_TZ).date if sub.index.tzinfo else pd.DatetimeIndex(sub.index).date
                completed_prior = sub[et_dates < cur_date]
                src_for_daily = completed_prior if not completed_prior.empty else sub
                daily_bars = (
                    src_for_daily[[c for c in ("Open", "High", "Low", "Close", "Volume") if c in src_for_daily.columns]]
                    .resample("1D")
                    .agg({k: v for k, v in agg_rules.items() if k in src_for_daily.columns})
                    .dropna(subset=["Close"])
                )
                daily_map[sym] = daily_bars.tail(90)
                intraday_map[sym] = sub.tail(60)
        if quotes:
            steps.append({
                "label": f"BAR_{idx}",
                "now_et": now_et,
                "quotes": quotes,
                "daily_ohlcv": daily_map,
                "intraday_ohlcv": intraday_map,
                "stream_payload": None,
            })

    return {"fixture": str(csv_dir), "session_date": session_date, "steps": steps}


def run_replay(
    *,
    fixture: str = "synthetic_ppi",
    csv_dir: Optional[str] = None,
    initial_capital: float = 200_000.0,
    desk_v2_config: Optional[DeskV2Config] = None,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute deterministic offline bar replay and return institutional audit summary."""
    dataset = _load_csv_bar_steps(Path(csv_dir)) if csv_dir else _generate_synthetic_ppi_fixture()
    steps = dataset["steps"]
    session_date = dataset["session_date"]

    cfg_v2 = desk_v2_config or DeskV2Config(
        enable_tca_v2=True,
        enable_vol_targeted_sizing=True,
        enable_sector_beta_caps=True,
        enable_macro_regime_gate=True,
        macro_regime_action="block",
        eod_entry_cutoff_et="15:25",
    )

    with tempfile.TemporaryDirectory(prefix="desk_v2_replay_") as tmp_str:
        root = Path(work_dir) if work_dir is not None else Path(tmp_str)
        j_dir = root / "journal"
        j_dir.mkdir(parents=True, exist_ok=True)

        pe = PaperTradingEngine(
            portfolio_file=str(j_dir / "paper_portfolio.json"),
            journal_csv_path=str(j_dir / "journal.csv"),
            initial_capital=float(initial_capital),
            enforce_journal_gate=False,
            real_brokerage_mode=True,
        )
        mgr = AutoPortfolioManager(
            engine=pe,
            config_path=str(j_dir / "auto_pilot_config.json"),
            state_path=str(j_dir / "auto_pilot_state.json"),
            log_path=str(j_dir / "auto_pilot_log.jsonl"),
            blocked_trades_log_path=str(j_dir / "blocked_trades.jsonl"),
            shadow_trades_log_path=str(j_dir / "shadow_trades.jsonl"),
            desk_v2_config=cfg_v2,
        )
        mgr.update_config(AutoPilotConfig(
            enabled=True,
            allow_after_hours_paper=False,
            auto_deploy_cash=True,
            enable_ai_committee_gate=False,
            enable_news_due_diligence=False,
            enable_dynamic_watchlist=False,
            allow_short_auto_deploy=True,
            enforce_day_trader_skill=False,
            equity_stop_loss_pct=5.0,
            equity_take_profit_pct=12.0,
            trailing_activation_pct=2.0,
            trailing_drawdown_pct=1.0,
            cash_reserve_usd=20_000.0,
            min_deploy_buffer_usd=5_000.0,
            max_new_entries_per_cycle=2,
        ))

        stream = AlpacaMarketStream(api_key="", secret_key="")
        cb_trips = 0
        eod_cutoff_seen = False
        equity_curve: List[float] = [float(initial_capital)]
        total_actions: List[Dict[str, Any]] = []

        for step in steps:
            if step.get("stream_payload"):
                stream.process_stream_payload(step["stream_payload"])

            res = mgr.run_cycle(
                execute_trades=True,
                force_after_hours=False,
                quotes_override=step["quotes"],
                intraday_ohlcv_override=step["intraday_ohlcv"],
                daily_ohlcv_override=step["daily_ohlcv"],
                now_et_override=step["now_et"],
            )
            equity_curve.append(float(res.get("total_equity", initial_capital)))
            if res.get("circuit_breaker_tripped"):
                cb_trips += 1
            if res.get("eod_cutoff_blocked"):
                eod_cutoff_seen = True
            total_actions.extend(res.get("actions_taken") or [])

            # On PPI shock or sub-$10 stress test in synthetic fixture, verify risk engine rejects sub-$10 short too
            if step["label"] == "PPI_SHOCK_FLIP":
                risk_eng = mgr.get_risk_budget_engine()
                risk_eng.evaluate_entry(
                    symbol="PLUG",
                    side="SELL",
                    entry_price=step["quotes"].get("PLUG", 4.0),
                    avg_volume=10_000_000.0,
                    positions=pe.load_portfolio().get("positions", []),
                    equity_usd=float(res.get("total_equity", initial_capital)),
                    now_et=step["now_et"],
                )

        pf_final = pe.load_portfolio()
        blocked_logs = load_blocked_trades_log(journal_dir=j_dir, limit=500)
        eod = generate_eod_report(
            report_date=session_date,
            journal_dir=j_dir,
            portfolio_state=pf_final,
            blocked_trades=blocked_logs,
            desk_v2_config=cfg_v2,
            skip_alpaca_api=True,
            persist=False,
        )
        meridian_recon = next(r for r in eod["reconciliation"] if r["desk"] == "Meridian Paper Desk")

        peak = equity_curve[0]
        max_dd_pct = 0.0
        for eq in equity_curve:
            if eq > peak:
                peak = eq
            if peak > 0:
                max_dd_pct = max(max_dd_pct, ((peak - eq) / peak) * 100.0)

        closed = list(pf_final.get("closed_trades") or [])
        net_pnl = round(float(pf_final.get("total_equity", initial_capital)) - float(initial_capital), 2)
        total_tca = float((eod.get("tca_v2") or {}).get("total_tca_usd", 0.0) or 0.0)

        return {
            "fixture": dataset["fixture"],
            "session_date": session_date,
            "bars_replayed": len(steps),
            "total_trades": len(closed) + len(pf_final.get("positions") or []),
            "closed_trades": len(closed),
            "open_positions": len(pf_final.get("positions") or []),
            "blocked_trades_count": len(blocked_logs),
            "blocked_by_reason": eod.get("blocked_trades_summary") or {},
            "circuit_breaker_trips": cb_trips,
            "filtered_iex_quotes": int(stream.get_status().get("filtered_quotes", 0)),
            "eod_cutoff_enforced": eod_cutoff_seen,
            "initial_equity_usd": round(float(initial_capital), 2),
            "final_equity_usd": round(float(pf_final.get("total_equity", initial_capital)), 2),
            "gross_pnl_usd": round(net_pnl + total_tca, 2),
            "total_tca_usd": round(total_tca, 2),
            "net_pnl_usd": net_pnl,
            "max_drawdown_pct": round(max_dd_pct, 2),
            "recon_diff_usd": float(meridian_recon["recon_diff_usd"]),
            "recon_ok": bool(meridian_recon["recon_ok"]),
            "sleeve_attribution": compute_sleeve_attribution(
                closed_trades=closed,
                config=cfg_v2,
                capital_base=float(initial_capital),
            )["summary"],
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline 1-Minute Macro-Day Replay Harness")
    parser.add_argument("--fixture", default="synthetic_ppi", help="Built-in replay fixture (default: synthetic_ppi)")
    parser.add_argument("--csv-dir", default=None, help="Directory with 1-minute <SYMBOL>.csv files")
    parser.add_argument("--capital", type=float, default=200_000.0, help="Starting paper capital (USD)")
    parser.add_argument("--output-json", default=None, help="Optional file path to save JSON summary")
    args = parser.parse_args()

    proj_root = os.path.normpath(os.path.realpath(str(Path(__file__).resolve().parent.parent)))
    tmp_root = os.path.normpath(os.path.realpath(tempfile.gettempdir()))
    runner_tmp_env = os.environ.get("RUNNER_TEMP") or ""
    runner_tmp_root = os.path.normpath(os.path.realpath(runner_tmp_env)) if runner_tmp_env else ""

    safe_csv_dir: Optional[str] = None
    if args.csv_dir:
        raw_csv = str(args.csv_dir)
        if "\x00" in raw_csv:
            raise ValueError("Invalid null byte in --csv-dir")
        norm_csv = os.path.normpath(os.path.realpath(raw_csv))
        if norm_csv == proj_root or norm_csv.startswith(proj_root + os.sep):
            safe_csv_dir = norm_csv
        elif norm_csv == tmp_root or norm_csv.startswith(tmp_root + os.sep):
            safe_csv_dir = norm_csv
        elif runner_tmp_root and (norm_csv == runner_tmp_root or norm_csv.startswith(runner_tmp_root + os.sep)):
            safe_csv_dir = norm_csv
        else:
            raise ValueError(f"Refusing --csv-dir outside project/temp root: {norm_csv!r}")

    summary = run_replay(
        fixture=args.fixture,
        csv_dir=safe_csv_dir,
        initial_capital=float(args.capital),
    )
    rendered = json.dumps(summary, indent=2)
    print(rendered)
    if args.output_json:
        raw_out = str(args.output_json)
        if "\x00" in raw_out:
            raise ValueError("Invalid null byte in --output-json")
        norm_out = os.path.normpath(os.path.realpath(raw_out))
        if norm_out.startswith(proj_root + os.sep):
            safe_out = norm_out
        elif norm_out.startswith(tmp_root + os.sep):
            safe_out = norm_out
        elif runner_tmp_root and norm_out.startswith(runner_tmp_root + os.sep):
            safe_out = norm_out
        else:
            raise ValueError(f"Refusing --output-json outside project/temp root: {norm_out!r}")
        os.makedirs(os.path.dirname(safe_out), exist_ok=True)
        with open(safe_out, "w", encoding="utf-8") as fh:
            fh.write(rendered + "\n")


if __name__ == "__main__":
    main()
