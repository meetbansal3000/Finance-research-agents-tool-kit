"""
tools/awesome_quant_catalog.py - Connector & Search Index for wilsonfreitas/awesome-quant

Connects the local clone at `D:\\AI-Workspace\\Tools\\awesome-quant\\README.md`
(with automatic GitHub raw fallback when deployed remotely, e.g. Streamlit Cloud)
into both the Finance Research Workstation web app (`dashboard.py`) and CLI/agent workflows.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

DEFAULT_LOCAL_AWESOME_QUANT_README = r"D:\AI-Workspace\Tools\awesome-quant\README.md"
RAW_AWESOME_QUANT_URL = "https://raw.githubusercontent.com/wilsonfreitas/awesome-quant/main/README.md"

_ENTRY_RE = re.compile(r"^\s*-\s*\[([^\]]+)\]\(([^)]+)\)\s*-\s*(.*)$")
_HEADING_RE = re.compile(r"^(#+)\s+(.*)$")
_LANG_PREFIX_RE = re.compile(r"^((?:`[^`]+`\s*)+)-\s*(.*)$")
_GITHUB_LINK_RE = re.compile(r"\[GitHub\]\((https://github\.com/[\w-]+/[-\w.]+)\)")

_CACHE: Dict[str, Any] = {"entries": None, "source": "", "loaded_at": 0.0}
_CACHE_TTL_SECONDS = 3600.0


def parse_awesome_quant_markdown(markdown_text: str) -> List[Dict[str, Any]]:
    """Parse Awesome Quant README Markdown into structured catalog records."""
    entries: List[Dict[str, Any]] = []
    current_section = ""

    for line in (markdown_text or "").splitlines():
        hm = _HEADING_RE.match(line.strip())
        if hm:
            hashes, title = hm.group(1), hm.group(2).strip()
            if hashes == "##" and title != "Contents":
                current_section = title
            elif hashes == "#":
                current_section = ""
            continue

        if not current_section:
            continue

        em = _ENTRY_RE.match(line)
        if not em:
            continue

        name, url, tail = em.group(1).strip(), em.group(2).strip(), em.group(3).strip()
        languages: List[str] = []
        desc = tail
        lm = _LANG_PREFIX_RE.match(tail)
        if lm:
            languages = re.findall(r"`([^`]+)`", lm.group(1))
            desc = lm.group(2).strip()

        github_url = ""
        parsed_host = (urlparse(url).hostname or "").lower()
        if parsed_host in ("github.com", "www.github.com") or parsed_host.endswith(".github.com"):
            github_url = url
        else:
            gm = _GITHUB_LINK_RE.search(desc)
            if gm:
                github_url = gm.group(1)

        entries.append(
            {
                "name": name,
                "category": current_section,
                "languages": languages,
                "language_label": ", ".join(languages) if languages else "General",
                "url": url,
                "github_url": github_url,
                "description": desc,
            }
        )

    return entries


def _resolve_local_readme_path() -> Optional[pathlib.Path]:
    candidates = [
        os.environ.get("AWESOME_QUANT_README_PATH", "").strip(),
        DEFAULT_LOCAL_AWESOME_QUANT_README,
        str(pathlib.Path(__file__).resolve().parents[2] / "Tools" / "awesome-quant" / "README.md"),
    ]
    for raw in candidates:
        if raw:
            p = pathlib.Path(raw)
            if p.is_file():
                return p
    return None


def load_awesome_quant_catalog(
    allow_remote: bool = True,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Load and cache Awesome Quant catalog entries from local clone or GitHub raw fallback."""
    now = time.time()
    if (
        not force_refresh
        and _CACHE["entries"] is not None
        and (now - float(_CACHE["loaded_at"])) < _CACHE_TTL_SECONDS
    ):
        return {"entries": _CACHE["entries"], "source": _CACHE["source"]}

    local_path = _resolve_local_readme_path()
    if local_path is not None:
        text = local_path.read_text(encoding="utf-8", errors="ignore")
        entries = parse_awesome_quant_markdown(text)
        source = f"local:{local_path}"
        _CACHE.update({"entries": entries, "source": source, "loaded_at": now})
        return {"entries": entries, "source": source}

    if allow_remote:
        try:
            resp = httpx.get(RAW_AWESOME_QUANT_URL, headers={"User-Agent": "awesome-quant-connector/1.0"}, timeout=8.0)
            if resp.status_code == 200 and resp.text:
                entries = parse_awesome_quant_markdown(resp.text)
                source = f"github:{RAW_AWESOME_QUANT_URL}"
                _CACHE.update({"entries": entries, "source": source, "loaded_at": now})
                return {"entries": entries, "source": source}
        except Exception:
            pass

    return {"entries": [], "source": "unavailable"}


def get_awesome_quant_summary(allow_remote: bool = True) -> Dict[str, Any]:
    """Return catalog counts, available categories, and language tags."""
    loaded = load_awesome_quant_catalog(allow_remote=allow_remote)
    entries: List[Dict[str, Any]] = loaded["entries"]
    categories = list(dict.fromkeys(e["category"] for e in entries))
    langs = sorted({lang for e in entries for lang in e["languages"]})
    return {
        "total_entries": len(entries),
        "categories": categories,
        "languages": langs,
        "source": loaded["source"],
    }


def search_awesome_quant(
    query: str = "",
    category: Optional[str] = None,
    language: Optional[str] = None,
    limit: int = 50,
    allow_remote: bool = True,
) -> Dict[str, Any]:
    """Filter Awesome Quant libraries by keyword, section category, and programming language."""
    loaded = load_awesome_quant_catalog(allow_remote=allow_remote)
    entries: List[Dict[str, Any]] = loaded["entries"]
    q_tokens = [t for t in query.lower().strip().split() if t]
    cat_filter = (category or "").strip()
    lang_filter = (language or "").strip().lower()

    matches: List[Dict[str, Any]] = []
    for item in entries:
        if cat_filter and cat_filter.lower() != "all" and item["category"].lower() != cat_filter.lower():
            continue
        if lang_filter and lang_filter != "all":
            if not any(lang.lower() == lang_filter for lang in item["languages"]):
                continue
        if q_tokens:
            haystack = f"{item['name']} {item['category']} {item['language_label']} {item['description']}".lower()
            if not all(tok in haystack for tok in q_tokens):
                continue
        matches.append(item)
        if len(matches) >= max(1, limit):
            break

    return {
        "total_catalog": len(entries),
        "returned": len(matches),
        "source": loaded["source"],
        "results": matches,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Search local wilsonfreitas/awesome-quant catalog")
    parser.add_argument("--query", "-q", default="", help="Space-separated search keywords")
    parser.add_argument("--category", "-c", default="", help="Section category filter")
    parser.add_argument("--language", "-l", default="", help="Language tag filter (e.g. Python, R)")
    parser.add_argument("--limit", "-n", type=int, default=20, help="Max results")
    args = parser.parse_args()

    res = search_awesome_quant(
        query=args.query,
        category=args.category,
        language=args.language,
        limit=args.limit,
        allow_remote=True,
    )
    print(f"Source: {res['source']} | Total: {res['total_catalog']} | Matches: {res['returned']}")
    for row in res["results"]:
        print(f"- {row['name']} [{row['language_label']}] ({row['category']}) -> {row['url']}")
        print(f"  {row['description'][:140]}")


if __name__ == "__main__":
    main()
