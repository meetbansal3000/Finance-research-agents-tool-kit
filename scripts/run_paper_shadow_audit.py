"""
scripts/run_paper_shadow_audit.py - Read-Only Phase 10A 20-Day Paper Shadow Audit CLI.

Reads `journal/` paper portfolio state, Alpaca-vs-Meridian drift summaries,
fast risk daemon status, blocked-trade logs, and shadow-mode executions via
strictly read-only loaders from `tools/desk_data_loader.py` (never mutating
`journal/paper_portfolio.json` or any runtime journal artifact) and writes a
structured institutional Markdown scorecard to `reports/paper_shadow_scorecard.md`.

Usage:
  python scripts/run_paper_shadow_audit.py
  python scripts/run_paper_shadow_audit.py --output reports/paper_shadow_scorecard.md
  python scripts/run_paper_shadow_audit.py --journal-dir journal --reports-dir reports
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.desk_data_loader import (
    DEFAULT_JOURNAL_DIR,
    load_auto_pilot_snapshot,
    load_blocked_trades_log,
    load_drift_summaries,
    load_portfolio_state,
    load_shadow_trades,
)
from tools.promotion_scorecard import (
    DEFAULT_REPORTS_DIR,
    PaperShadowConfig,
    PaperShadowEvaluator,
    evaluate_promotion_scorecard,
    render_paper_shadow_markdown,
)

DEFAULT_OUTPUT_PATH = DEFAULT_REPORTS_DIR / "paper_shadow_scorecard.md"


def _atomic_write_text(path: Union[str, Path], content: str) -> Path:
    raw = str(path)
    if "\x00" in raw:
        raise ValueError("Invalid null byte in output path")
    target_path = os.path.normpath(os.path.abspath(raw))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe output path outside parent directory: {target_path!r}")

    os.makedirs(base_dir, exist_ok=True)
    target_name = os.path.basename(target_path)
    tmp_path = os.path.normpath(
        os.path.abspath(os.path.join(base_dir, f"{target_name}.tmp.{os.getpid()}.{threading.get_ident()}"))
    )
    if not tmp_path.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe temp output path: {tmp_path!r}")

    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp_path, target_path)
    return Path(target_path)


def run_paper_shadow_audit(
    *,
    journal_dir: Optional[Union[str, Path]] = None,
    reports_dir: Optional[Union[str, Path]] = None,
    output_path: Optional[Union[str, Path]] = None,
    config: Optional[PaperShadowConfig] = None,
    include_legacy_scorecard: bool = True,
    write_report: bool = True,
) -> Dict[str, Any]:
    """
    Execute a strictly read-only Phase 10A 20-day paper shadow audit and render
    the Markdown scorecard. Never writes to `journal/`.
    """
    j_dir = Path(journal_dir) if journal_dir is not None else DEFAULT_JOURNAL_DIR
    r_dir = Path(reports_dir) if reports_dir is not None else DEFAULT_REPORTS_DIR
    out_path = Path(output_path) if output_path is not None else DEFAULT_OUTPUT_PATH

    # Strictly read-only loads via tools/desk_data_loader.py
    portfolio_state = load_portfolio_state(journal_dir=j_dir)
    drift_summaries = load_drift_summaries(journal_dir=j_dir, limit=60)
    auto_pilot = load_auto_pilot_snapshot(journal_dir=j_dir, log_limit=200)
    blocked_trades = load_blocked_trades_log(journal_dir=j_dir, limit=500)
    shadow_trades = load_shadow_trades(journal_dir=j_dir, limit=500)

    evaluator = PaperShadowEvaluator(config=config)
    evaluation = evaluator.evaluate(
        journal_dir=j_dir,
        reports_dir=r_dir,
        portfolio_state=portfolio_state,
        drift_summaries=drift_summaries,
        blocked_trades=blocked_trades,
        shadow_trades=shadow_trades,
        daemon_status=auto_pilot.get("daemon_status"),
        recent_logs=auto_pilot.get("recent_logs"),
    )

    legacy_scorecard: Optional[Dict[str, Any]] = None
    if include_legacy_scorecard:
        legacy_scorecard = evaluate_promotion_scorecard(
            journal_dir=j_dir,
            reports_dir=r_dir,
            portfolio_state=portfolio_state,
            drift_summaries=drift_summaries,
            blocked_trades=blocked_trades,
            shadow_trades=shadow_trades,
        )

    markdown = render_paper_shadow_markdown(
        evaluation,
        legacy_scorecard=legacy_scorecard,
        daemon_status=auto_pilot.get("daemon_status"),
        portfolio_source=str(portfolio_state.get("_data_source") or "unknown"),
    )

    written_path: Optional[Path] = None
    if write_report:
        written_path = _atomic_write_text(out_path, markdown)

    return {
        "evaluation": evaluation,
        "legacy_scorecard": legacy_scorecard,
        "markdown": markdown,
        "output_path": str(written_path) if written_path is not None else None,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run strictly read-only Phase 10A 20-Day Paper Shadow & Live TCA Audit."
    )
    parser.add_argument(
        "--journal-dir",
        default=str(DEFAULT_JOURNAL_DIR),
        help="Path to journal directory (read-only; never mutated).",
    )
    parser.add_argument(
        "--reports-dir",
        default=str(DEFAULT_REPORTS_DIR),
        help="Path to reports directory containing optional eod_audit_*.json snapshots.",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT_PATH),
        help="Output Markdown scorecard path (default: reports/paper_shadow_scorecard.md).",
    )
    parser.add_argument(
        "--target-days",
        type=int,
        default=20,
        help="Required paper shadow trading days (default: 20).",
    )
    parser.add_argument(
        "--max-tca-bps",
        type=float,
        default=25.0,
        help="Maximum allowed empirical slippage in basis points (default: 25.0).",
    )
    parser.add_argument(
        "--max-p99-ms",
        type=float,
        default=150.0,
        help="Strict upper bound for hot-path p99 latency in milliseconds (default: 150.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON evaluation summary to stdout.",
    )
    args = parser.parse_args(argv)

    cfg = PaperShadowConfig(
        target_shadow_days=args.target_days,
        max_allowed_tca_bps=args.max_tca_bps,
        max_hot_path_p99_ms=args.max_p99_ms,
    )
    result = run_paper_shadow_audit(
        journal_dir=args.journal_dir,
        reports_dir=args.reports_dir,
        output_path=args.output,
        config=cfg,
    )
    ev = result["evaluation"]
    if args.json:
        print(json.dumps(ev, indent=2, default=str))
    else:
        print(
            f"[PaperShadowAudit] status={ev['status']} "
            f"shadow_days={ev['shadow_days']}/{ev['target_shadow_days']} "
            f"all_gates_passed={ev['all_gates_passed']} "
            f"report={result['output_path']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
