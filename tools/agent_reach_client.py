"""
tools/agent_reach_client.py
Fail-safe, read-only subprocess client and atomic TTL cache for Agent Reach (`agent-reach`).

Designed for asynchronous background committee due diligence and research pipelines:
- Invokes the Drive D `agent-reach` CLI strictly on demand (no background daemons).
- Enforces strict subprocess timeouts and degrades gracefully on NEED_LOGIN,
  RATE_LIMITED, PLATFORM_BLOCKED, or offline/missing binaries.
- Persists per-ticker results in `journal/agent_reach_cache.json` with a configurable TTL
  so `auto_portfolio_manager.py`'s sub-second Fast Risk Tick incurs zero latency.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tools.ledger import ProvenanceLedger

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_AGENT_REACH_BIN = r"D:\AI-Workspace\Tools\agy\bin\agent-reach.cmd"
DEFAULT_REACH_CACHE_PATH = os.path.join(PROJECT_DIR, "journal", "agent_reach_cache.json")

_TICKER_RE = re.compile(r"^[A-Za-z0-9._=-]{1,20}$")
_SAFE_CHANNEL_RE = re.compile(r"^[a-z0-9_-]{2,24}$")
_CACHE_LOCK = threading.Lock()


def _resolve_cli_bin(explicit_bin: Optional[str] = None) -> Optional[str]:
    candidates = [
        explicit_bin,
        os.environ.get("AGENT_REACH_BIN"),
        DEFAULT_AGENT_REACH_BIN,
        shutil.which("agent-reach"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def _atomic_write_json(path: str, payload: Any) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=str)
    os.replace(tmp_path, path)


def _score_and_classify_texts(texts: List[str]) -> Tuple[float, List[str]]:
    """Reuse google_news_scraper VADER & catalyst patterns when available."""
    combined = [str(t or "").strip() for t in texts if str(t or "").strip()]
    if not combined:
        return 0.0, []

    catalysts_set: set[str] = set()
    vader = None
    patterns: Dict[str, re.Pattern[str]] = {}
    try:
        from tools.google_news_scraper import CATALYST_PATTERNS, _get_vader

        patterns = CATALYST_PATTERNS
        vader = _get_vader()
    except Exception:
        patterns = {
            "REGULATORY": re.compile(r"\b(sec|doj|ftc|antitrust|fda|tariff|ban|probe|investigation|fine)\b", re.I),
            "LITIGATION_RISK": re.compile(r"\b(lawsuit|sued|fraud|recall|default|bankruptcy|layoffs)\b", re.I),
            "GUIDANCE": re.compile(r"\b(guidance|outlook|forecast|raises|cuts|lowers|warns)\b", re.I),
            "EARNINGS": re.compile(r"\b(earnings|eps|revenue|quarterly|beat|miss|results)\b", re.I),
        }

    scores: List[float] = []
    for text in combined:
        for cat, pat in patterns.items():
            if pat.search(text):
                catalysts_set.add(cat)
        if vader is not None:
            scores.append(float(vader.polarity_scores(text).get("compound", 0.0)))
        else:
            lower = text.lower()
            neg = sum(1 for w in ("lawsuit", "probe", "cut", "miss", "crash", "fraud", "recall", "warning") if w in lower)
            pos = sum(1 for w in ("beat", "surge", "growth", "upgrade", "breakthrough", "record") if w in lower)
            scores.append(max(-1.0, min(1.0, (pos - neg) * 0.35)))

    avg_score = round(sum(scores) / len(scores), 4) if scores else 0.0
    return avg_score, sorted(catalysts_set)


def _parse_cli_json(stdout: str) -> Optional[Dict[str, Any]]:
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Agent Reach emits one JSON object on the last non-empty line when warnings precede it.
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


class AgentReachClient:
    """Fail-safe CLI wrapper + atomic TTL cache for Agent Reach."""

    def __init__(
        self,
        cli_bin: Optional[str] = None,
        cache_path: str = DEFAULT_REACH_CACHE_PATH,
        ttl_seconds: float = 900.0,
        timeout: float = 15.0,
    ):
        self.cli_bin = _resolve_cli_bin(cli_bin)
        self.cache_path = cache_path
        self.ttl_seconds = float(ttl_seconds)
        self.timeout = float(timeout)

    def is_available(self) -> bool:
        return bool(self.cli_bin and os.path.isfile(self.cli_bin))

    def _load_cache(self) -> Dict[str, Any]:
        with _CACHE_LOCK:
            if os.path.isfile(self.cache_path):
                try:
                    with open(self.cache_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, dict):
                            return data
                except Exception:
                    pass
        return {"entries": {}}

    def _save_cache(self, data: Dict[str, Any]) -> None:
        with _CACHE_LOCK:
            _atomic_write_json(self.cache_path, data)

    def run_command(self, args: List[str], timeout: Optional[float] = None) -> Dict[str, Any]:
        """Execute an `agent-reach` subcommand and normalize its JSON envelope."""
        if not self.is_available():
            return {
                "ok": False,
                "items": [],
                "result": {},
                "error_code": "NOT_INSTALLED",
                "error_message": "agent-reach CLI binary not found",
            }

        cmd = [str(self.cli_bin), *[str(a) for a in args]]
        eff_timeout = float(timeout if timeout is not None else self.timeout)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=eff_timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "items": [],
                "result": {},
                "error_code": "TIMEOUT",
                "error_message": f"agent-reach timed out after {eff_timeout:.1f}s",
            }
        except OSError as exc:
            return {
                "ok": False,
                "items": [],
                "result": {},
                "error_code": "EXEC_ERROR",
                "error_message": str(exc),
            }

        payload = _parse_cli_json(proc.stdout)
        if payload is None:
            err_msg = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()[:300]
            return {
                "ok": False,
                "items": [],
                "result": {},
                "error_code": "BAD_OUTPUT",
                "error_message": err_msg,
            }

        if not payload.get("ok"):
            err = payload.get("error") or {}
            return {
                "ok": False,
                "items": [],
                "result": payload.get("result") or {},
                "error_code": str(err.get("code") or "UPSTREAM_ERROR"),
                "error_message": str(err.get("message") or err.get("hint") or "command failed"),
            }

        result = payload.get("result") or {}
        items = payload.get("items")
        if not isinstance(items, list):
            items = result.get("items") if isinstance(result, dict) and isinstance(result.get("items"), list) else []
        return {
            "ok": True,
            "items": items,
            "result": result,
            "error_code": None,
            "error_message": None,
        }

    def search_channel(self, channel: str, query: str, limit: int = 3) -> Dict[str, Any]:
        ch = str(channel or "").strip().lower()
        q = str(query or "").strip()
        if not _SAFE_CHANNEL_RE.match(ch) or not q:
            return {"ok": False, "items": [], "result": {}, "error_code": "BAD_INPUT", "error_message": "invalid channel or query"}
        action = "jobs" if ch == "linkedin" else "search"
        return self.run_command([ch, action, q, "--limit", str(max(1, min(10, int(limit))))])

    def read_url(self, url: str) -> Dict[str, Any]:
        clean = str(url or "").strip()
        if not clean.startswith(("http://", "https://")) or any(ch.isspace() or ord(ch) < 32 for ch in clean):
            return {"ok": False, "items": [], "result": {}, "error_code": "BAD_INPUT", "error_message": "invalid URL"}
        return self.run_command(["read", clean])

    @staticmethod
    def _normalize_youtube_target(target: str) -> Optional[str]:
        clean = str(target or "").strip()
        if not clean or any(ch.isspace() or ord(ch) < 32 for ch in clean):
            return None
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", clean):
            return f"https://www.youtube.com/watch?v={clean}"
        if clean.startswith(("http://", "https://")):
            return clean
        return None

    def fetch_youtube_subtitle(self, target: str, lang: str = "en") -> Dict[str, Any]:
        norm = self._normalize_youtube_target(target)
        if not norm:
            return {"ok": False, "items": [], "result": {}, "error_code": "BAD_INPUT", "error_message": "invalid YouTube target"}
        safe_lang = re.sub(r"[^A-Za-z0-9,_-]", "", str(lang or "en")) or "en"
        return self.run_command(["youtube", "subtitle", norm, "--lang", safe_lang], timeout=max(self.timeout, 25.0))

    def fetch_youtube_read(self, target: str) -> Dict[str, Any]:
        norm = self._normalize_youtube_target(target)
        if not norm:
            return {"ok": False, "items": [], "result": {}, "error_code": "BAD_INPUT", "error_message": "invalid YouTube target"}
        return self.run_command(["youtube", "read", norm], timeout=max(self.timeout, 20.0))

    def fetch_youtube_research_digest(
        self,
        ticker: str,
        query: Optional[str] = None,
        max_videos: int = 2,
        include_subtitles: bool = True,
        lang: str = "en",
        max_transcript_chars: int = 4000,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> Dict[str, Any]:
        """
        Fetch non-statutory YouTube qualitative research leads (CEO interviews, analyst coverage,
        company reviews) with bounded subtitles and ProvenanceLedger logging.
        Stops requesting further subtitles immediately if RATE_LIMITED is encountered.
        """
        sym = str(ticker or "").strip().upper()
        if not sym or not _TICKER_RE.match(sym):
            return {
                "ticker": sym,
                "videos": [],
                "video_count": 0,
                "sentiment": 0.0,
                "catalysts": [],
                "errors": [],
            }

        search_q = str(query or f"{sym} earnings call OR CEO interview OR stock analysis").strip()
        search_resp = self.search_channel("youtube", search_q, limit=max(1, min(5, int(max_videos))))
        if not search_resp.get("ok"):
            return {
                "ticker": sym,
                "videos": [],
                "video_count": 0,
                "sentiment": 0.0,
                "catalysts": [],
                "errors": [{"stage": "search", "code": str(search_resp.get("error_code") or "ERROR")}],
            }

        videos: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        texts_for_scoring: List[str] = []
        rate_limited = False

        for item in (search_resp.get("items") or [])[:max_videos]:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            author = str(item.get("author") or "").strip()
            snippet = str(item.get("text") or "").strip()
            raw_meta = item.get("raw") if isinstance(item.get("raw"), dict) else {}
            transcript_excerpt = ""
            transcript_source = "snippet"

            if include_subtitles and url and not rate_limited:
                sub_resp = self.fetch_youtube_subtitle(url, lang=lang)
                if sub_resp.get("ok") and sub_resp.get("items"):
                    sub_text = str(sub_resp["items"][0].get("text") or "").strip()
                    if sub_text:
                        transcript_excerpt = sub_text[:max_transcript_chars]
                        transcript_source = "subtitle"
                else:
                    code = str(sub_resp.get("error_code") or "SUBTITLE_ERROR")
                    errors.append({"stage": "subtitle", "url": url, "code": code})
                    if code == "RATE_LIMITED":
                        rate_limited = True

            if not transcript_excerpt and url and not snippet:
                read_resp = self.fetch_youtube_read(url)
                if read_resp.get("ok") and read_resp.get("items"):
                    desc = str(read_resp["items"][0].get("text") or "").strip()
                    if desc:
                        transcript_excerpt = desc[:max_transcript_chars]
                        transcript_source = "description"

            body = transcript_excerpt or snippet
            if title or body:
                texts_for_scoring.append(f"{title}. {body[:1200]}".strip(". "))

            videos.append({
                "title": title,
                "url": url,
                "author": author,
                "duration_sec": raw_meta.get("duration"),
                "view_count": raw_meta.get("view_count"),
                "transcript_source": transcript_source,
                "excerpt": body,
            })

        sentiment, catalysts = _score_and_classify_texts(texts_for_scoring)
        if ledger is not None and videos:
            try:
                ledger.record(
                    tool="AgentReachClient.fetch_youtube_research_digest",
                    inputs={"ticker": sym, "query": search_q, "max_videos": max_videos},
                    output={
                        "video_count": len(videos),
                        "sentiment": sentiment,
                        "catalysts": catalysts,
                        "urls": [v["url"] for v in videos if v.get("url")],
                    },
                    source="AGENT_REACH_CLI",
                    source_tag="AGENT_REACH_CLI",
                    ticker=sym,
                    url=videos[0].get("url") or None,
                    notes=f"YouTube qualitative digest for {sym} ({len(videos)} videos)",
                )
            except Exception:
                pass

        return {
            "ticker": sym,
            "query": search_q,
            "videos": videos,
            "video_count": len(videos),
            "sentiment": sentiment,
            "catalysts": catalysts,
            "errors": errors,
        }

    def ingest_youtube_to_knowledge_base(
        self,
        target_or_query: str,
        ticker: str = "GENERAL",
        category: str = "trader_playbook",
        is_query: bool = False,
        limit: int = 2,
        lang: str = "en",
        kb: Optional[Any] = None,
        transcripts_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Save YouTube transcripts/metadata (trader playbooks, analyst reviews, CEO interviews,
        news commentary) into `library/transcripts/` and index them into `LocalKnowledgeBase`
        (ChromaDB) so AnalystAgent and SkepticAgent learn from them persistently via RAG.
        """
        sym = re.sub(r"[^A-Za-z0-9._-]", "", str(ticker or "GENERAL").strip().upper()) or "GENERAL"
        safe_cat = re.sub(r"[^a-z0-9_-]", "_", str(category or "video").strip().lower()) or "video"
        clean_target = str(target_or_query or "").strip()
        if not clean_target:
            return {"ok": False, "ingested": [], "chunks_added": 0, "error": "empty target_or_query"}

        dest_dir = os.path.realpath(transcripts_dir or os.path.join(PROJECT_DIR, "library", "transcripts"))
        os.makedirs(dest_dir, exist_ok=True)

        candidates: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        if is_query:
            s_resp = self.search_channel("youtube", clean_target, limit=max(1, min(5, int(limit))))
            if not s_resp.get("ok"):
                return {
                    "ok": False,
                    "ingested": [],
                    "chunks_added": 0,
                    "error": s_resp.get("error_message") or s_resp.get("error_code"),
                }
            candidates = [it for it in (s_resp.get("items") or []) if isinstance(it, dict)]
        else:
            r_resp = self.fetch_youtube_read(clean_target)
            if r_resp.get("ok") and r_resp.get("items"):
                candidates = [r_resp["items"][0]]
            else:
                candidates = [{"url": clean_target, "title": "", "author": "", "published_at": "", "text": ""}]

        if kb is None:
            from tools.knowledge import LocalKnowledgeBase
            kb = LocalKnowledgeBase()

        ingested: List[Dict[str, Any]] = []
        total_chunks = 0
        rate_limited = False

        for idx, item in enumerate(candidates[:max(1, int(limit))], start=1):
            url = str(item.get("url") or clean_target).strip()
            title = str(item.get("title") or f"YouTube_{sym}_{idx}").strip()
            author = str(item.get("author") or "YouTube").strip()
            pub_date = str(item.get("published_at") or datetime.date.today().isoformat()).strip()
            desc = str(item.get("text") or "").strip()
            raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
            vid_id = re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("id") or f"v{idx}_{int(time.time())}"))

            transcript_text = ""
            source_kind = "metadata_description"
            if not rate_limited:
                sub_resp = self.fetch_youtube_subtitle(url, lang=lang)
                if sub_resp.get("ok") and sub_resp.get("items"):
                    sub_item = sub_resp["items"][0]
                    transcript_text = str(sub_item.get("text") or "").strip()
                    if not item.get("title") and sub_item.get("title"):
                        title = str(sub_item.get("title")).strip()
                    if transcript_text:
                        source_kind = "subtitle_transcript"
                else:
                    code = str(sub_resp.get("error_code") or "SUBTITLE_ERROR")
                    errors.append({"url": url, "code": code})
                    if code == "RATE_LIMITED":
                        rate_limited = True

            body_text = transcript_text or desc
            if not body_text:
                continue

            safe_name = f"{sym}_{safe_cat}_{vid_id}.md"
            target_path = os.path.realpath(os.path.join(dest_dir, safe_name))
            if not target_path.startswith(dest_dir + os.sep):
                raise ValueError(f"Unsafe transcript path: {safe_name!r}")

            md_content = (
                f"# {title}\n\n"
                f"- **Ticker / Scope:** {sym}\n"
                f"- **Category:** {safe_cat}\n"
                f"- **Channel / Speaker:** {author}\n"
                f"- **Published:** {pub_date}\n"
                f"- **Source URL:** {url}\n"
                f"- **Extraction Mode:** {source_kind} (Agent Reach qualitative training material; verify all figures against SEC filings)\n\n"
                f"## Transcript / Key Content\n\n{body_text}\n"
            )
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(md_content)

            chunks = kb.ingest_file(
                target_path,
                document_type="video_transcript",
                ticker=sym,
                company=author,
                date=pub_date,
                source_url=url,
            )
            total_chunks += chunks
            ingested.append({
                "title": title,
                "url": url,
                "filepath": target_path,
                "source_kind": source_kind,
                "chunks": chunks,
            })

        return {
            "ok": bool(ingested),
            "ticker": sym,
            "category": safe_cat,
            "ingested": ingested,
            "chunks_added": total_chunks,
            "errors": errors,
        }

    def fetch_ticker_due_diligence(
        self,
        ticker: str,
        channels: Tuple[str, ...] = ("youtube",),
        max_items: int = 3,
        force_refresh: bool = False,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> Dict[str, Any]:
        """
        Fetch cached or live qualitative signals for a ticker across safe read-only channels.
        Default channel is `youtube` (login-free, fast metadata search).
        Never raises; returns zeroed neutral summary when unavailable or rate-limited.
        """
        sym = str(ticker or "").strip().upper()
        if not sym or not _TICKER_RE.match(sym):
            return {
                "ticker": sym,
                "reach_count": 0,
                "reach_sentiment": 0.0,
                "reach_catalysts": [],
                "reach_titles": [],
                "reach_sources": [],
                "errors": [],
                "cached": False,
            }

        clean_channels = tuple(ch for ch in channels if _SAFE_CHANNEL_RE.match(str(ch or "").strip().lower()))
        if not clean_channels:
            clean_channels = ("youtube",)
        cache_key = f"{sym}:{'+'.join(clean_channels)}"

        cache = self._load_cache()
        entries = cache.setdefault("entries", {})
        entry = entries.get(cache_key)
        if not force_refresh and isinstance(entry, dict):
            age = time.time() - float(entry.get("updated_ts", 0.0) or 0.0)
            if age < self.ttl_seconds:
                return {**entry, "cached": True}

        collected_items: List[Dict[str, Any]] = []
        sources_used: List[str] = []
        errors: List[Dict[str, str]] = []

        for ch in clean_channels:
            query = f"{sym} stock earnings" if ch == "youtube" else sym
            resp = self.search_channel(ch, query, limit=max_items)
            if resp.get("ok"):
                sources_used.append(ch)
                for item in resp.get("items") or []:
                    if isinstance(item, dict):
                        collected_items.append({"channel": ch, **item})
            else:
                errors.append({"channel": ch, "code": str(resp.get("error_code") or "ERROR")})

        texts: List[str] = []
        titles: List[str] = []
        urls: List[str] = []
        for it in collected_items[: max_items * len(clean_channels)]:
            title = str(it.get("title") or "").strip()
            snippet = str(it.get("text") or "").strip()
            url = str(it.get("url") or "").strip()
            if title:
                titles.append(title)
            if title or snippet:
                texts.append(f"{title}. {snippet}".strip(". "))
            if url:
                urls.append(url)

        sentiment, catalysts = _score_and_classify_texts(texts)
        summary: Dict[str, Any] = {
            "ticker": sym,
            "updated_ts": time.time(),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "reach_count": len(collected_items),
            "reach_sentiment": sentiment,
            "reach_catalysts": catalysts,
            "reach_titles": titles[:4],
            "reach_urls": urls[:4],
            "reach_sources": sources_used,
            "errors": errors,
            "cached": False,
        }

        if collected_items or not errors:
            entries[cache_key] = summary
            # Bound cache growth to latest 150 ticker entries
            if len(entries) > 150:
                oldest = sorted(entries.items(), key=lambda kv: float((kv[1] or {}).get("updated_ts", 0.0)))
                for k, _ in oldest[: len(entries) - 150]:
                    entries.pop(k, None)
            try:
                self._save_cache(cache)
            except Exception:
                pass

        if ledger is not None and collected_items:
            try:
                ledger.record(
                    tool="AgentReachClient.fetch_ticker_due_diligence",
                    inputs={"ticker": sym, "channels": list(clean_channels)},
                    output={
                        "reach_count": summary["reach_count"],
                        "reach_sentiment": summary["reach_sentiment"],
                        "reach_catalysts": summary["reach_catalysts"],
                        "urls": summary["reach_urls"],
                    },
                    source="AGENT_REACH_CLI",
                    source_tag="AGENT_REACH_CLI",
                    ticker=sym,
                    url=urls[0] if urls else None,
                    notes=f"Agent Reach read-only enrichment for {sym}",
                )
            except Exception:
                pass

        return summary


def _cli_main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Agent Reach research & knowledge-base ingestion CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_vid = sub.add_parser("ingest-video", help="Ingest a YouTube URL into LocalKnowledgeBase (library/transcripts + ChromaDB)")
    p_vid.add_argument("target", help="YouTube video URL or 11-char ID")
    p_vid.add_argument("--ticker", default="GENERAL", help="Ticker symbol or GENERAL for trader/macro lessons")
    p_vid.add_argument("--category", default="ceo_interview", help="Category: ceo_interview | analyst_review | trader_playbook | news_channel")
    p_vid.add_argument("--lang", default="en", help="Subtitle language code (default: en)")

    p_top = sub.add_parser("ingest-topic", help="Search YouTube for a topic and ingest top transcripts into LocalKnowledgeBase")
    p_top.add_argument("query", help="Search query (e.g. 'NVDA CEO interview' or 'order flow trading playbook')")
    p_top.add_argument("--ticker", default="GENERAL", help="Ticker symbol or GENERAL")
    p_top.add_argument("--category", default="trader_playbook", help="Category tag")
    p_top.add_argument("--limit", type=int, default=2, help="Max videos to ingest (1-5)")
    p_top.add_argument("--lang", default="en", help="Subtitle language code (default: en)")

    args = parser.parse_args()
    client = AgentReachClient()
    if args.cmd == "ingest-video":
        res = client.ingest_youtube_to_knowledge_base(
            args.target, ticker=args.ticker, category=args.category, is_query=False, lang=args.lang
        )
    else:
        res = client.ingest_youtube_to_knowledge_base(
            args.query, ticker=args.ticker, category=args.category, is_query=True, limit=args.limit, lang=args.lang
        )
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _cli_main()
