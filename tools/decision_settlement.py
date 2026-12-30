"""
tools/decision_settlement.py - Automated Post-Hoc Decision Settlement & PIT-Safe Lesson Memory.

Settles open entries from `DecisionJournal` (`journal/journal.csv`) and/or SQLite
`pit_research_signals` over configurable trading-session horizons (default T+5, T+20)
against a benchmark (default SPY) using **single-source final daily closes**.

Key invariants:
- Single-source guard: ticker and benchmark closes MUST come from the same provider;
  mixed sources are marked `unsettleable` rather than silently blended.
- Entry session is the first trading close STRICTLY after `decided_at` (`session_date > decided_date`).
- Append-only lessons saved to `journal/lessons.jsonl`.
- Strict PIT reader `load_pit_lessons(as_of_date, ...)` returns ONLY lessons with
  `resolved_date <= as_of_date` so historical backtests never leak future outcomes.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from tools.journal import DecisionJournal, JOURNAL_DIR

DEFAULT_LESSONS_PATH = os.path.join(JOURNAL_DIR, "lessons.jsonl")

# Provider signature: (symbol, start_date_iso, end_date_iso) -> (provider_name, {date_iso: close})
PriceProvider = Callable[[str, str, str], Tuple[str, Dict[str, float]]]
LessonGenerator = Callable[["SettlementRecord", Dict[str, Any]], str]


@dataclass
class SettlementRecord:
    """Outcome record for a single (decision_id, horizon_sessions) evaluation."""

    decision_id: str
    source_kind: str  # "journal" | "pit_signal"
    ticker: str
    direction: str  # "LONG" | "SHORT" | "FLAT"
    decided_at: str  # YYYY-MM-DD
    horizon_sessions: int
    benchmark: str
    status: str  # "settled" | "immature" | "gap" | "unsettleable"
    provider: Optional[str] = None
    entry_date: Optional[str] = None
    entry_close: Optional[float] = None
    exit_date: Optional[str] = None
    exit_close: Optional[float] = None
    benchmark_entry_close: Optional[float] = None
    benchmark_exit_close: Optional[float] = None
    raw_return: Optional[float] = None
    benchmark_return: Optional[float] = None
    alpha: Optional[float] = None
    resolved_date: Optional[str] = None
    reason: Optional[str] = None


@dataclass
class LessonRecord:
    """Concise anti-hindsight post-hoc lesson persisted append-only as JSONL."""

    decision_id: str
    ticker: str
    horizon_sessions: int
    decided_at: str
    resolved_date: str
    direction: str
    benchmark: str
    raw_return: float
    benchmark_return: float
    alpha: float
    lesson_text: str
    provider: str
    created_at_utc: str


def _normalize_date(raw: str) -> str:
    text = str(raw or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return datetime.date.fromisoformat(text).isoformat()


def _infer_direction(action_or_score: Any) -> str:
    if isinstance(action_or_score, (int, float)):
        if action_or_score > 0:
            return "LONG"
        if action_or_score < 0:
            return "SHORT"
        return "FLAT"
    label = str(action_or_score or "").upper().strip()
    if label in ("SELL", "SHORT", "REDUCE", "BEAR", "UNDERWEIGHT"):
        return "SHORT"
    if label in ("HOLD", "NEUTRAL", "FLAT", "PASS"):
        return "FLAT"
    return "LONG"


def _synthesize_deterministic_lesson(record: SettlementRecord, context: Dict[str, Any]) -> str:
    """Generate a concise 2-4 sentence anti-hindsight lesson without calling any LLM."""
    raw_pct = (record.raw_return or 0.0) * 100.0
    bench_pct = (record.benchmark_return or 0.0) * 100.0
    alpha_pct = (record.alpha or 0.0) * 100.0
    outcome = "outperformed" if alpha_pct >= 0 else "underperformed"
    thesis = str(context.get("thesis") or "").strip()
    thesis_note = f" Recorded thesis noted: \"{thesis[:120]}\"." if thesis else ""
    horizon_note = (
        f"Because T+{record.horizon_sessions} measures a short-term realized window, "
        f"do not equate this price move alone with thesis validation or falsification."
    )
    return (
        f"{record.ticker} ({record.direction}) {outcome} {record.benchmark} by "
        f"{alpha_pct:+.2f}% over T+{record.horizon_sessions} sessions "
        f"({record.entry_date} to {record.exit_date}: raw {raw_pct:+.2f}% vs "
        f"{record.benchmark} {bench_pct:+.2f}%).{thesis_note} {horizon_note}"
    )


def _default_yfinance_provider(symbol: str, start_date: str, end_date: str) -> Tuple[str, Dict[str, float]]:
    import yfinance as yf

    hist = yf.Ticker(symbol).history(start=start_date, end=end_date, auto_adjust=True)
    closes: Dict[str, float] = {}
    if hist is not None and not hist.empty and "Close" in hist.columns:
        for idx, val in hist["Close"].dropna().items():
            d_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
            closes[d_str] = float(val)
    return "yfinance", closes


class DecisionSettler:
    """Settles open research decisions against single-source final daily closes."""

    def __init__(
        self,
        price_provider: Optional[PriceProvider] = None,
        sessions: Sequence[int] = (5, 20),
        benchmark: str = "SPY",
        lessons_path: str = DEFAULT_LESSONS_PATH,
        grace_sessions: int = 5,
        llm_router: Optional[Any] = None,
        lesson_generator: Optional[LessonGenerator] = None,
    ) -> None:
        self.price_provider = price_provider or _default_yfinance_provider
        self.sessions = tuple(sorted({int(s) for s in sessions if int(s) > 0}))
        if not self.sessions:
            raise ValueError("sessions must contain at least one positive trading-session horizon")
        self.benchmark = benchmark.upper().strip()
        self.lessons_path = lessons_path
        self.grace_sessions = max(0, int(grace_sessions))
        self.llm_router = llm_router
        self.lesson_generator = lesson_generator

    def _build_lesson_text(self, record: SettlementRecord, context: Dict[str, Any]) -> str:
        if self.lesson_generator is not None:
            return self.lesson_generator(record, context).strip()
        if self.llm_router is not None:
            try:
                prompt = (
                    "Write a concise 2-3 sentence anti-hindsight investment lesson from this "
                    "settled decision. Explicitly note horizon mismatch and do NOT claim "
                    "'price moved therefore thesis was right'.\n"
                    f"Record: {json.dumps(asdict(record))}\n"
                    f"Thesis context: {str(context.get('thesis') or '')[:300]}"
                )
                resp = self.llm_router.generate_text(prompt=prompt)
                text = str(resp.get("text") if isinstance(resp, dict) else resp).strip()
                if text:
                    return text
            except Exception:
                pass
        return _synthesize_deterministic_lesson(record, context)

    def _existing_lesson_keys(self) -> set[Tuple[str, int]]:
        keys: set[Tuple[str, int]] = set()
        if not os.path.exists(self.lessons_path):
            return keys
        with open(self.lessons_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    keys.add((str(row.get("decision_id", "")), int(row.get("horizon_sessions", 0))))
                except Exception:
                    continue
        return keys

    def _append_lesson(self, lesson: LessonRecord) -> None:
        parent = os.path.dirname(os.path.abspath(self.lessons_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.lessons_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(lesson)) + "\n")

    def settle_decision(
        self,
        *,
        decision_id: str,
        ticker: str,
        decided_at: str,
        direction: str,
        horizon_sessions: int,
        as_of_date: str,
        source_kind: str = "journal",
        context: Optional[Dict[str, Any]] = None,
        ticker_series: Optional[Tuple[str, Dict[str, float]]] = None,
        benchmark_series: Optional[Tuple[str, Dict[str, float]]] = None,
    ) -> SettlementRecord:
        decided_iso = _normalize_date(decided_at)
        as_of_iso = _normalize_date(as_of_date)
        sym = ticker.upper().strip()
        dir_norm = _infer_direction(direction)

        # Fetch end_date exclusive buffer (+1 day) for standard close providers
        fetch_end = (datetime.date.fromisoformat(as_of_iso) + datetime.timedelta(days=1)).isoformat()

        t_prov, t_closes = ticker_series if ticker_series is not None else self.price_provider(sym, decided_iso, fetch_end)
        b_prov, b_closes = benchmark_series if benchmark_series is not None else self.price_provider(self.benchmark, decided_iso, fetch_end)

        # Single-source enforcement: never mix providers across ticker and benchmark.
        if not t_prov or not b_prov or t_prov != b_prov:
            return SettlementRecord(
                decision_id=decision_id,
                source_kind=source_kind,
                ticker=sym,
                direction=dir_norm,
                decided_at=decided_iso,
                horizon_sessions=horizon_sessions,
                benchmark=self.benchmark,
                status="unsettleable",
                provider=f"{t_prov}!={b_prov}",
                reason=f"Single-source violation: ticker provider '{t_prov}' != benchmark provider '{b_prov}'.",
            )

        # Filter closes strictly up to as_of_date and strictly after decided_at.
        bench_dates = sorted(d for d in b_closes.keys() if decided_iso < d <= as_of_iso)
        ticker_dates = sorted(d for d in t_closes.keys() if decided_iso < d <= as_of_iso)

        if not bench_dates:
            return SettlementRecord(
                decision_id=decision_id,
                source_kind=source_kind,
                ticker=sym,
                direction=dir_norm,
                decided_at=decided_iso,
                horizon_sessions=horizon_sessions,
                benchmark=self.benchmark,
                status="immature",
                provider=t_prov,
                reason=f"No trading session close after {decided_iso} on or before {as_of_iso}.",
            )

        # Horizon index: entry is session 0 (first close strictly after decided_at);
        # T+N exit is session N (N trading sessions after entry).
        needed_sessions = horizon_sessions + 1
        if len(bench_dates) < needed_sessions:
            return SettlementRecord(
                decision_id=decision_id,
                source_kind=source_kind,
                ticker=sym,
                direction=dir_norm,
                decided_at=decided_iso,
                horizon_sessions=horizon_sessions,
                benchmark=self.benchmark,
                status="immature",
                provider=t_prov,
                entry_date=bench_dates[0],
                reason=f"Only {len(bench_dates)}/{needed_sessions} benchmark sessions elapsed after {decided_iso}.",
            )

        entry_date = bench_dates[0]
        exit_date = bench_dates[horizon_sessions]

        if entry_date not in t_closes or exit_date not in t_closes:
            extra_sessions = len(bench_dates) - needed_sessions
            if not ticker_dates and extra_sessions >= self.grace_sessions:
                return SettlementRecord(
                    decision_id=decision_id,
                    source_kind=source_kind,
                    ticker=sym,
                    direction=dir_norm,
                    decided_at=decided_iso,
                    horizon_sessions=horizon_sessions,
                    benchmark=self.benchmark,
                    status="unsettleable",
                    provider=t_prov,
                    entry_date=entry_date,
                    exit_date=exit_date,
                    reason=f"No ticker closes found for {sym} past grace window ({self.grace_sessions} sessions).",
                )
            if extra_sessions >= self.grace_sessions:
                return SettlementRecord(
                    decision_id=decision_id,
                    source_kind=source_kind,
                    ticker=sym,
                    direction=dir_norm,
                    decided_at=decided_iso,
                    horizon_sessions=horizon_sessions,
                    benchmark=self.benchmark,
                    status="unsettleable",
                    provider=t_prov,
                    entry_date=entry_date,
                    exit_date=exit_date,
                    reason=f"Missing {sym} close on entry ({entry_date}) or exit ({exit_date}) beyond grace window.",
                )
            return SettlementRecord(
                decision_id=decision_id,
                source_kind=source_kind,
                ticker=sym,
                direction=dir_norm,
                decided_at=decided_iso,
                horizon_sessions=horizon_sessions,
                benchmark=self.benchmark,
                status="gap",
                provider=t_prov,
                entry_date=entry_date,
                exit_date=exit_date,
                reason=f"Data gap: missing {sym} close for entry={entry_date} or exit={exit_date}.",
            )

        entry_close = float(t_closes[entry_date])
        exit_close = float(t_closes[exit_date])
        bench_entry = float(b_closes[entry_date])
        bench_exit = float(b_closes[exit_date])

        if entry_close <= 0 or bench_entry <= 0:
            return SettlementRecord(
                decision_id=decision_id,
                source_kind=source_kind,
                ticker=sym,
                direction=dir_norm,
                decided_at=decided_iso,
                horizon_sessions=horizon_sessions,
                benchmark=self.benchmark,
                status="unsettleable",
                provider=t_prov,
                entry_date=entry_date,
                exit_date=exit_date,
                reason="Non-positive entry close cannot produce valid return.",
            )

        raw_ret = (exit_close - entry_close) / entry_close
        bench_ret = (bench_exit - bench_entry) / bench_entry
        if dir_norm == "SHORT":
            alpha = (-raw_ret) - bench_ret
        elif dir_norm == "FLAT":
            alpha = 0.0 - bench_ret
        else:
            alpha = raw_ret - bench_ret

        record = SettlementRecord(
            decision_id=decision_id,
            source_kind=source_kind,
            ticker=sym,
            direction=dir_norm,
            decided_at=decided_iso,
            horizon_sessions=horizon_sessions,
            benchmark=self.benchmark,
            status="settled",
            provider=t_prov,
            entry_date=entry_date,
            entry_close=round(entry_close, 6),
            exit_date=exit_date,
            exit_close=round(exit_close, 6),
            benchmark_entry_close=round(bench_entry, 6),
            benchmark_exit_close=round(bench_exit, 6),
            raw_return=round(raw_ret, 6),
            benchmark_return=round(bench_ret, 6),
            alpha=round(alpha, 6),
            resolved_date=exit_date,
        )

        existing = self._existing_lesson_keys()
        if (decision_id, horizon_sessions) not in existing:
            lesson = LessonRecord(
                decision_id=decision_id,
                ticker=sym,
                horizon_sessions=horizon_sessions,
                decided_at=decided_iso,
                resolved_date=exit_date,
                direction=dir_norm,
                benchmark=self.benchmark,
                raw_return=record.raw_return,
                benchmark_return=record.benchmark_return,
                alpha=record.alpha,
                lesson_text=self._build_lesson_text(record, context or {}),
                provider=t_prov,
                created_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            )
            self._append_lesson(lesson)

        return record

    def settle_journal(
        self,
        journal: Optional[DecisionJournal] = None,
        as_of_date: Optional[str] = None,
    ) -> List[SettlementRecord]:
        j = journal or DecisionJournal()
        as_of = _normalize_date(as_of_date or datetime.date.today().isoformat())
        results: List[SettlementRecord] = []
        open_items = j.list_open_decisions()
        if not open_items:
            return results

        cache: Dict[str, Tuple[str, Dict[str, float]]] = {}
        min_date = min(_normalize_date(d["date"]) for d in open_items if d.get("date"))
        fetch_end = (datetime.date.fromisoformat(as_of) + datetime.timedelta(days=1)).isoformat()
        bench_series = self.price_provider(self.benchmark, min_date, fetch_end)

        for item in open_items:
            sym = str(item.get("ticker", "")).upper().strip()
            if sym not in cache:
                cache[sym] = self.price_provider(sym, min_date, fetch_end)
            for h in self.sessions:
                results.append(
                    self.settle_decision(
                        decision_id=str(item.get("decision_id", "")),
                        ticker=sym,
                        decided_at=str(item.get("date", as_of)),
                        direction=str(item.get("action", "BUY")),
                        horizon_sessions=h,
                        as_of_date=as_of,
                        source_kind="journal",
                        context={"thesis": item.get("thesis", ""), "risks": item.get("risks", "")},
                        ticker_series=cache[sym],
                        benchmark_series=bench_series,
                    )
                )
        return results

    def settle_pit_signals(
        self,
        db_path: str | Path,
        as_of_date: Optional[str] = None,
        limit: int = 200,
    ) -> List[SettlementRecord]:
        path = Path(db_path)
        if not path.exists():
            return []
        as_of = _normalize_date(as_of_date or datetime.date.today().isoformat())
        conn = sqlite3.connect(str(path), timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT id, ticker, conviction_score, as_of_utc, summary FROM pit_research_signals "
                "ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return []

        results: List[SettlementRecord] = []
        min_date = min(_normalize_date(r[3]) for r in rows if r[3])
        fetch_end = (datetime.date.fromisoformat(as_of) + datetime.timedelta(days=1)).isoformat()
        bench_series = self.price_provider(self.benchmark, min_date, fetch_end)
        cache: Dict[str, Tuple[str, Dict[str, float]]] = {}

        for row_id, ticker, score, as_of_utc, summary in rows:
            sym = str(ticker or "").upper().strip()
            if not sym:
                continue
            if sym not in cache:
                cache[sym] = self.price_provider(sym, min_date, fetch_end)
            for h in self.sessions:
                results.append(
                    self.settle_decision(
                        decision_id=f"PIT_{row_id}",
                        ticker=sym,
                        decided_at=str(as_of_utc),
                        direction=_infer_direction(float(score or 0.0)),
                        horizon_sessions=h,
                        as_of_date=as_of,
                        source_kind="pit_signal",
                        context={"thesis": str(summary or "")},
                        ticker_series=cache[sym],
                        benchmark_series=bench_series,
                    )
                )
        return results


def load_pit_lessons(
    as_of_date: str,
    lessons_path: str = DEFAULT_LESSONS_PATH,
    ticker: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Strict Point-in-Time lesson loader.

    Returns ONLY lessons whose `resolved_date <= as_of_date` (ISO YYYY-MM-DD),
    preventing lookahead leakage in historical backtests.
    """
    cutoff = _normalize_date(as_of_date)
    sym_filter = ticker.upper().strip() if ticker else None
    if not os.path.exists(lessons_path):
        return []

    lessons: List[Dict[str, Any]] = []
    with open(lessons_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            resolved = row.get("resolved_date")
            if not resolved:
                continue
            if _normalize_date(resolved) > cutoff:
                continue
            if sym_filter and str(row.get("ticker", "")).upper().strip() != sym_filter:
                continue
            lessons.append(row)

    lessons.sort(key=lambda r: (str(r.get("resolved_date", "")), str(r.get("decision_id", ""))))
    if limit is not None and limit > 0:
        return lessons[-limit:]
    return lessons
