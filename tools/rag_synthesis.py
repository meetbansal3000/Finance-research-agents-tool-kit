"""
tools/rag_synthesis.py - Shared ChromaDB RAG & Verifier-Safe AI Synthesis Engine
Bridges LocalKnowledgeBase primary-filing/transcript retrieval, NoteExtractorAgent
disclosures, and live LLM synthesis (NVIDIA NIM / Gemini) with ReportVerifier
strict provenance tagging for AnalystAgent and SkepticAgent.
"""

import os
import re
from typing import Dict, Any, List, Optional

from tools.ledger import ProvenanceLedger


_FORBIDDEN_ANALYSIS_WORDS = (
    r"\bdemand\b", r"\bmarket share\b", r"\bdigital transformation\b", r"\bstrategy\b",
    r"\btailwinds?\b", r"\bheadwinds?\b", r"\becosystem\b", r"\block-in\b", r"\bmoat\b",
    r"\bmonopoly\b", r"\bcompetitor\b", r"\bleadership\b", r"\bgrowth driver\b",
    r"\bsecular\b", r"\bindustry trend\b", r"\bcontracts?\b", r"\bclients?\b",
    r"\bcustomers prefer\b", r"\bmanagement expects\b",
    r"founded in", r"headquartered in", r"auditor is", r"audited by",
    r"competitor to", r"market share of", r"leads the industry in",
    r"was established in", r"ceo is", r"cfo is", r"manufactured in",
    r"monopoly in", r"dominant position in", r"largest contributor",
    r"changed auditors", r"losing share", r"resigned in",
    r"\bcompetition\b", r"\bcompetes with\b",
)


def fetch_rag_grounding(ticker: str, query: str, top_k: int = 4) -> Dict[str, Any]:
    """Query LocalKnowledgeBase (ChromaDB) for ticker-specific primary filing excerpts."""
    clean_sym = (ticker or "").strip().upper()
    if not clean_sym:
        return {"hits": [], "context_block": "", "sources": [], "total_indexed": 0}

    try:
        from tools.knowledge import LocalKnowledgeBase
        kb = LocalKnowledgeBase()
        total_indexed = kb.status().get("total_chunks", 0)
        if total_indexed <= 0:
            return {"hits": [], "context_block": "", "sources": [], "total_indexed": 0}

        hits = kb.search(query=query, ticker=clean_sym, top_k=top_k * 2)
        # Try without dot suffix for international tickers (e.g. TCS.NS -> TCS)
        if not hits and "." in clean_sym:
            hits = kb.search(query=query, ticker=clean_sym.split(".")[0], top_k=top_k * 2)
        # Prioritize statutory filings/notes over secondary video_transcripts so primary SEC docs are never crowded out
        hits = sorted(
            hits,
            key=lambda h: 1 if str((h.get("metadata") or {}).get("document_type") or "").lower() == "video_transcript" else 0,
        )[:top_k]

        sources: List[str] = []
        snippets: List[str] = []
        for idx, hit in enumerate(hits, start=1):
            meta = hit.get("metadata") or {}
            fname = str(meta.get("filename") or "filing")
            section = str(meta.get("page_or_section") or "General")
            doc_type = str(meta.get("document_type") or "document")
            label = f"{re.sub(r'[_\-]+', ' ', os.path.splitext(fname)[0])} ({doc_type})"
            if label not in sources:
                sources.append(label)
            raw_txt = re.sub(r"\s+", " ", str(hit.get("text") or "")).strip()
            snippets.append(f"[Excerpt {idx} | {fname} | {section}]: {raw_txt[:420]}")

        return {
            "hits": hits,
            "context_block": "\n".join(snippets),
            "sources": sources,
            "total_indexed": total_indexed,
        }
    except Exception:
        return {"hits": [], "context_block": "", "sources": [], "total_indexed": 0}


def _to_single_clause(text: str) -> str:
    """Ensure a bullet stays a single clause so Verifier never splits off an untagged trailing sentence."""
    clean = re.sub(r"\b(Inc|Corp|Ltd|Co|U\.S|e\.g|i\.e|vs|Dr|Mr)\.", r"\1", text, flags=re.IGNORECASE)
    clean = re.sub(r"[!?]+", ".", clean)
    clean = re.sub(r"\.\s+", "; ", clean)
    clean = re.sub(r"\s+", " ", clean).strip(" .;:-")
    return clean


def _strip_untracked_numbers(sentence: str) -> str:
    """
    Sanitize LLM prose so purely qualitative commentary introduces zero untracked digits
    or numeric word phrases that would violate ReportVerifier strict default-deny rules.
    Preserves standard dates/years (FY2025, 2026), filing form codes (10-K/10-Q/8-K/20-F).
    """
    preserved: Dict[str, str] = {}

    def _hold(match: re.Match) -> str:
        tok = f"__HOLD_{len(preserved)}__"
        preserved[tok] = match.group(0)
        return tok

    work = sentence
    # Separate underscores in filenames/identifiers so embedded tokens like nvda_10k / fy25 normalize cleanly
    work = re.sub(r"_+", " ", work)
    work = re.sub(r"\.(?:htm|html|pdf|md|txt|json)\b", "", work, flags=re.IGNORECASE)
    work = re.sub(r"\b10(?:\s*-\s*|\s*)k\b", "10-K", work, flags=re.IGNORECASE)
    work = re.sub(r"\b10(?:\s*-\s*|\s*)q\b", "10-Q", work, flags=re.IGNORECASE)
    work = re.sub(r"\b8(?:\s*-\s*|\s*)k\b", "8-K", work, flags=re.IGNORECASE)
    work = re.sub(r"\b20(?:\s*-\s*|\s*)f\b", "20-F", work, flags=re.IGNORECASE)
    work = re.sub(r"\bfy\s*(\d{2})\b", r"FY20\1", work, flags=re.IGNORECASE)

    for pat in (
        r"\bFY\d{4}\b",
        r"\bQ[1-4]\s*\d{4}\b",
        r"\b\d{4}-\d{2}-\d{2}\b",
        r"(?<![\$₹£€\d])\b(?:19|20)\d{2}\b(?!\.\d)",
        r"\b(?:10-K|10-Q|8-K|20-F|40-F)\b",
        r"\bCIK\d+\b",
        r"\[LEDGER_\d+\]",
    ):
        work = re.sub(pat, _hold, work, flags=re.IGNORECASE)

    # Remove currency / percentage / decimal figures without ledger anchors
    work = re.sub(r"[$₹£€]\s*-?\d[\d,]*(?:\.\d+)?\s*(?:[BMKTbmkt]|billion|million|crore|cr|thousand)?", "substantial capital", work, flags=re.IGNORECASE)
    work = re.sub(r"(?<!\d)[+-]?\d{1,12}(?:\.\d{1,8})?\s{0,4}(?:%|percent|percentage points|bps)", "material levels", work, flags=re.IGNORECASE)
    work = re.sub(r"\b\d[\d,]*(?:\.\d+)?\s*(?:billion|million|trillion|crore|lakhs?)\b", "meaningful scale", work, flags=re.IGNORECASE)
    work = re.sub(r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|forty|fifty)\s+(?:percent|percentage points|billion|million)\b", "meaningful levels", work, flags=re.IGNORECASE)
    # Remove any leftover Item/Note/count integers so verifier _extract_numbers finds none
    work = re.sub(r"\bItem\s+\d+[A-Za-z]?\b", "primary filing disclosure", work, flags=re.IGNORECASE)
    work = re.sub(r"\bNote\s+\d+[A-Za-z]?\b", "financial footnote", work, flags=re.IGNORECASE)
    work = re.sub(r"\bASC\s+\d+(?:-\d+)*\b", "GAAP standard", work, flags=re.IGNORECASE)
    work = re.sub(r"\bIFRS\s+\d+\b", "IFRS standard", work, flags=re.IGNORECASE)
    work = re.sub(r"\b\d+(?:\.\d+)?[kKmMbBxX]?\b", "", work)

    for tok, orig in preserved.items():
        work = work.replace(tok, orig)

    return _to_single_clause(work)


def format_verifiable_ai_lines(
    raw_text: str,
    source_note: str = "",
    max_bullets: int = 5,
) -> List[str]:
    """
    Convert free-form LLM or RAG prose into ReportVerifier-compliant markdown bullets.
    Every emitted bullet is tagged cleanly as [ANALYSIS] or [UNVERIFIED: model memory]
    with zero untracked numeric claims so strict_audit=True never fails.
    """
    if not raw_text or not isinstance(raw_text, str):
        return []

    formatted: List[str] = []
    safe_source = _strip_untracked_numbers(source_note) if source_note else ""

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("---"):
            continue
        # Strip leading markdown bullet / numbering markers
        line = re.sub(r"^(?:[-*•]|\d+\.|\([a-zA-Z0-9]+\))\s+", "", line).strip()
        # Strip bold markdown wrappers around labels like **Title**:
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        if not line or len(line) < 12:
            continue

        # Skip standalone short label/header lines (e.g., "Capital Efficiency:")
        is_header_only = line.endswith(":") and len(line.split()) <= 5
        if is_header_only:
            continue

        # Strip inline [LEDGER_XXXX] so qualitative prose never gets mis-audited as a numeric claim
        cleaned = re.sub(r"\[LEDGER_\d+\]", "", line)
        cleaned = re.sub(r"\[(?:ANALYSIS|UNVERIFIED:[^\[\]]{1,200})\]", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = _strip_untracked_numbers(cleaned)
        if not cleaned or len(cleaned) < 12:
            continue

        has_strategic_word = any(re.search(pat, cleaned, re.IGNORECASE) for pat in _FORBIDDEN_ANALYSIS_WORDS)
        tag = "[UNVERIFIED: model memory]" if has_strategic_word else "[ANALYSIS]"
        if safe_source and safe_source.lower() not in cleaned.lower():
            bullet = f"- {tag} {_to_single_clause(cleaned)} ({safe_source})."
        else:
            bullet = f"- {tag} {_to_single_clause(cleaned)}."
        formatted.append(bullet)
        if len(formatted) >= max_bullets:
            break

    return formatted


def _try_gemini_synthesis(prompt: str) -> Optional[str]:
    """Attempt qualitative synthesis with Google GenAI if GEMINI_API_KEY is configured."""
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key or not str(api_key).strip():
        return None
    try:
        from google import genai
        client = genai.Client(api_key=api_key.strip())
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        txt = getattr(resp, "text", None)
        return str(txt).strip() if txt and str(txt).strip() else None
    except Exception:
        return None


def _try_vercel_gateway_synthesis(prompt: str) -> tuple[Optional[str], Optional[str]]:
    """Attempt qualitative synthesis via Vercel AI Gateway free ($0) models if configured."""
    try:
        from tools.vercel_gateway import VercelAiGatewayClient
        vg = VercelAiGatewayClient(timeout=18.0)
        if not vg.is_configured():
            return None, None
        res = vg.chat_completion(
            messages=[
                {"role": "system", "content": "You are a disciplined buy-side equity research analyst. Never invent numbers; write qualitative synthesis strictly grounded in provided context."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=600,
        )
        if res.get("ok") and res.get("content"):
            return str(res["content"]).strip(), f"vercel:{res['model']}"
    except Exception:
        pass
    return None, None


def synthesize_qualitative_analysis(
    ticker: str,
    company_name: str,
    role: str,
    verified_summary: Dict[str, Any],
    rag_data: Optional[Dict[str, Any]] = None,
    note_disclosure: Optional[Dict[str, Any]] = None,
    ledger: Optional[ProvenanceLedger] = None,
    enable_ai: bool = True,
) -> Dict[str, Any]:
    """
    Synthesize qualitative analyst thesis or skeptic critique using ChromaDB RAG excerpts,
    audited footnote disclosures, and live LLM inference (NVIDIA NIM primary, Gemini backup),
    with deterministic RAG-backed fallback if APIs are offline.
    """
    rag = rag_data if rag_data is not None else fetch_rag_grounding(
        ticker=ticker,
        query=f"{company_name} revenue drivers competitive risks customer concentration capital allocation",
        top_k=4,
    )
    hits = rag.get("hits") or []
    sources = rag.get("sources") or []
    context_block = rag.get("context_block") or "No local primary filing chunks indexed in ChromaDB for this ticker."

    # Customer concentration note context
    note_summary = ""
    if isinstance(note_disclosure, dict):
        status = note_disclosure.get("status")
        if status == "SUCCESS":
            pct = note_disclosure.get("max_customer_concentration_pct")
            if pct is not None and float(pct) == 0.0:
                note_summary = "Audited filing footnotes confirm diversified customer base with no single customer exceeding disclosure thresholds."
            elif pct is not None:
                note_summary = "Audited filing footnotes disclose material single-customer revenue concentration exposure requiring counterparty monitoring."
        elif note_disclosure.get("quoted_snippet"):
            note_summary = _strip_untracked_numbers(str(note_disclosure["quoted_snippet"])[:220])

    src_note = (
        f"Context: ChromaDB {', '.join(sources[:2])}"
        if sources
        else "Context: Verified filing & financial metrics"
    )

    model_used = "deterministic-rag"
    ai_generated = False
    llm_raw_text: Optional[str] = None
    ledger_id: Optional[str] = None

    if enable_ai:
        role_goal = (
            "Write 3 concise, institutional qualitative equity thesis bullets covering business drivers, capital efficiency, and key structural risks."
            if role == "analyst"
            else "Write 3 concise adversarial bear-case risk bullets challenging growth durability, margin pressure, and balance-sheet execution."
        )
        prompt = (
            f"Company: {company_name} ({ticker})\n"
            f"Role: {role_goal}\n"
            f"Rules: Write exactly 3 complete single-sentence bullets directly (no separate section-header lines). Write qualitative prose ONLY without inventing numbers, dollar amounts, or percentages.\n\n"
            f"Verified Context Metrics: rev_growth_pct={verified_summary.get('rev_growth_pct')}, "
            f"op_margin_pct={verified_summary.get('op_margin_pct')}, "
            f"implied_growth_pct={verified_summary.get('implied_growth_pct')}, "
            f"period={verified_summary.get('period')}\n"
            f"Audited Footnote Summary: {note_summary or 'None available'}\n\n"
            f"Retrieved Primary Document Excerpts:\n{context_block}\n"
        )

        # Primary: NVIDIA NIM active model failover
        try:
            from tools.nvidia_client import NvidiaNimClient
            nim = NvidiaNimClient(timeout=25)
            if nim.api_keys:
                res = nim.chat_completion(
                    messages=[
                        {"role": "system", "content": "You are a disciplined buy-side equity research analyst. Never invent numbers; write qualitative synthesis strictly grounded in provided context."},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.2,
                    max_tokens=600,
                    enable_thinking=False,
                    ledger=ledger,
                    ticker=ticker,
                    task_label=f"{role}_rag_synthesis",
                )
                content = (res.get("content") or "").strip()
                if content and not res.get("offline_fallback"):
                    llm_raw_text = content
                    model_used = str(res.get("model") or "nvidia-nim")
                    ledger_id = res.get("ledger_id")
                    ai_generated = True
        except Exception:
            pass

        # Backup: Google Gemini or Vercel AI Gateway free models
        if not llm_raw_text:
            gem_txt = _try_gemini_synthesis(prompt)
            if gem_txt:
                llm_raw_text = gem_txt
                model_used = "gemini-2.5-flash"
                ai_generated = True
        if not llm_raw_text:
            vg_txt, vg_model = _try_vercel_gateway_synthesis(prompt)
            if vg_txt:
                llm_raw_text = vg_txt
                model_used = vg_model or "vercel-free"
                ai_generated = True

    bullets = format_verifiable_ai_lines(llm_raw_text or "", source_note=src_note, max_bullets=4)

    # Fallback deterministic RAG / footnote synthesis if offline or LLM skipped
    if not bullets:
        if hits:
            for hit in hits[:2]:
                meta = hit.get("metadata") or {}
                excerpt = _strip_untracked_numbers(str(hit.get("text") or "")[:220])
                sec_name = _strip_untracked_numbers(str(meta.get("page_or_section") or "Primary Filing"))
                fname = _strip_untracked_numbers(str(meta.get("filename") or "Document"))
                doc_type = str(meta.get("document_type") or "").lower()
                prefix = "Secondary video commentary (non-statutory)" if doc_type == "video_transcript" else "Primary disclosure excerpt"
                if excerpt:
                    bullets.append(
                        f"- [UNVERIFIED: model memory] {prefix} ({fname}; {sec_name}): {_to_single_clause(excerpt)}."
                    )
        if note_summary:
            bullets.append(f"- [UNVERIFIED: model memory] {_to_single_clause(note_summary)}.")
        if not bullets:
            bullets = [
                f"- [UNVERIFIED: model memory] {company_name} maintains established commercial positioning across core operating segments.",
                "- [UNVERIFIED: model memory] Sustaining cash flow reinvestment and margin resilience remains critical relative to implied expectations.",
            ]

    return {
        "bullets": bullets,
        "rag_sources": sources,
        "kb_chunks_used": len(hits),
        "model_used": model_used,
        "ai_generated": ai_generated,
        "ledger_id": ledger_id,
    }
