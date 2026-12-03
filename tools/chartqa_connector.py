"""
tools/chartqa_connector.py - Connector & Vision Benchmark Helper for HuggingFaceM4/ChartQA

Connects the local ChartQA Parquet dataset (`D:\\AI-Workspace\\Antigravity\\data\\ChartQA`)
to both the Finance Research Workstation (`dashboard.py`) and Antigravity CLI/agent workflows:
  - Fast split metadata & lazy row loading via PyArrow (avoids loading 919 MB into RAM)
  - Numeric/string relaxed accuracy scoring (`score_chartqa_answer`)
  - Multimodal inference via `$0` free providers:
    * Gemini 2.5 Flash (`google-genai`)
    * NVIDIA NIM VLMs (`moonshotai/kimi-k3.1-pro`, `minimaxai/minimax-m3.1-flash`)
    * NVIDIA Nemotron 3.5 Parse OCR (`parse_document_page`)
"""

from __future__ import annotations

import argparse
import base64
import io
import os
import pathlib
import re
import time
from typing import Any, Dict, List, Optional

from tools.ledger import ProvenanceLedger

DEFAULT_CHARTQA_DIR = r"D:\AI-Workspace\Antigravity\data\ChartQA"

VISION_PROVIDERS: Dict[str, str] = {
    "gemini": "Google Gemini 3 Flash ($0 Free)",
    "kimi": "NVIDIA NIM — moonshotai/kimi-k3.1-pro",
    "minimax": "NVIDIA NIM — minimaxai/minimax-m3.1-flash",
    "nemotron_parse": "NVIDIA Nemotron 3.5 Parse (Table/Label OCR)",
}


def resolve_chartqa_dir(custom_dir: Optional[str] = None) -> Optional[pathlib.Path]:
    """Locate the local ChartQA dataset directory on disk if present."""
    candidates = [
        (custom_dir or "").strip(),
        os.environ.get("CHARTQA_DATA_DIR", "").strip(),
        DEFAULT_CHARTQA_DIR,
        str(pathlib.Path(__file__).resolve().parents[2] / "Antigravity" / "data" / "ChartQA"),
    ]
    for raw in candidates:
        if not raw:
            continue
        p = pathlib.Path(raw)
        if (p / "data").is_dir():
            return p
    return None


def _split_files(root: pathlib.Path, split: str) -> List[pathlib.Path]:
    norm = split.strip().lower()
    if norm not in ("val", "test", "train"):
        raise ValueError(f"Unsupported ChartQA split: {split!r}")
    return sorted((root / "data").glob(f"{norm}-*.parquet"))


def get_chartqa_status(custom_dir: Optional[str] = None) -> Dict[str, Any]:
    """Return ChartQA availability and split row counts without loading full image columns."""
    root = resolve_chartqa_dir(custom_dir)
    if root is None:
        return {"available": False, "data_dir": DEFAULT_CHARTQA_DIR, "splits": {}, "total_examples": 0}

    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        return {"available": False, "data_dir": str(root), "error": f"pyarrow unavailable: {exc}", "splits": {}}

    splits: Dict[str, int] = {}
    total = 0
    for split in ("val", "test", "train"):
        cnt = 0
        for f in _split_files(root, split):
            cnt += pq.ParquetFile(f).metadata.num_rows
        splits[split] = cnt
        total += cnt

    return {
        "available": total > 0,
        "data_dir": str(root),
        "splits": splits,
        "total_examples": total,
    }


def search_chartqa_queries(
    split: str = "val",
    query_filter: str = "",
    limit: int = 50,
    custom_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Search ChartQA text queries/labels in a split without reading heavy image bytes."""
    root = resolve_chartqa_dir(custom_dir)
    if root is None:
        return []

    import pyarrow.parquet as pq

    tokens = [t for t in query_filter.lower().strip().split() if t]
    matches: List[Dict[str, Any]] = []
    global_idx = 0

    for fp in _split_files(root, split):
        tbl = pq.read_table(fp, columns=["query", "label", "human_or_machine"])
        queries = tbl["query"].to_pylist()
        labels = tbl["label"].to_pylist()
        origins = tbl["human_or_machine"].to_pylist()

        for q, lbl, org in zip(queries, labels, origins):
            lbl_list = [str(x) for x in (lbl or [])]
            if tokens:
                hay = f"{q} {' '.join(lbl_list)}".lower()
                if not all(tok in hay for tok in tokens):
                    global_idx += 1
                    continue
            matches.append(
                {
                    "split": split,
                    "index": global_idx,
                    "query": str(q),
                    "labels": lbl_list,
                    "origin": "human" if int(org or 0) == 0 else "machine",
                }
            )
            global_idx += 1
            if len(matches) >= max(1, limit):
                return matches

    return matches


def load_chartqa_example(
    split: str = "val",
    index: int = 0,
    custom_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Load one ChartQA example (image bytes + query + labels) cleanly by global split index."""
    root = resolve_chartqa_dir(custom_dir)
    if root is None:
        raise FileNotFoundError(f"ChartQA dataset directory not found (checked {DEFAULT_CHARTQA_DIR})")
    if index < 0:
        raise IndexError("ChartQA index must be >= 0")

    import pyarrow.parquet as pq

    remaining = index
    for fp in _split_files(root, split):
        pf = pq.ParquetFile(fp)
        nrows = pf.metadata.num_rows
        if remaining >= nrows:
            remaining -= nrows
            continue

        # Locate exact row group inside shard
        for rg_idx in range(pf.num_row_groups):
            rg_rows = pf.metadata.row_group(rg_idx).num_rows
            if remaining < rg_rows:
                rg_tbl = pf.read_row_group(rg_idx)
                row_slice = rg_tbl.slice(remaining, 1).to_pylist()[0]
                img_obj = row_slice.get("image") or {}
                img_bytes = img_obj.get("bytes") if isinstance(img_obj, dict) else b""
                labels = [str(x) for x in (row_slice.get("label") or [])]
                origin_code = int(row_slice.get("human_or_machine") or 0)
                return {
                    "split": split,
                    "index": index,
                    "query": str(row_slice.get("query") or ""),
                    "labels": labels,
                    "origin": "human" if origin_code == 0 else "machine",
                    "image_bytes": img_bytes or b"",
                    "image_path": str(img_obj.get("path") or "") if isinstance(img_obj, dict) else "",
                }
            remaining -= rg_rows

    raise IndexError(f"Index {index} out of bounds for ChartQA split '{split}'")


def _parse_numeric(text: str) -> Optional[float]:
    cleaned = re.sub(r"[,$%\s]", "", str(text or "").strip())
    if not cleaned:
        return None
    m = re.search(r"[-+]?\d*\.?\d+", cleaned)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def score_chartqa_answer(prediction: str, ground_truths: List[str]) -> Dict[str, Any]:
    """
    Evaluate prediction using standard ChartQA Relaxed Accuracy:
      - Case-insensitive normalized exact match, OR
      - Within 5% relative error for numeric targets.
    """
    pred_clean = re.sub(r"\s+", " ", str(prediction or "").strip().lower()).rstrip(".")
    golds = [str(g).strip() for g in (ground_truths or []) if str(g).strip()]
    if not golds:
        return {"passed": False, "reason": "no_ground_truth"}

    pred_num = _parse_numeric(pred_clean)
    for g in golds:
        g_clean = re.sub(r"\s+", " ", g.lower()).rstrip(".")
        if pred_clean == g_clean or (g_clean and g_clean in pred_clean.split()):
            return {"passed": True, "matched_label": g, "mode": "exact"}
        g_num = _parse_numeric(g_clean)
        if pred_num is not None and g_num is not None:
            if g_num == 0.0:
                if abs(pred_num) <= 1e-6:
                    return {"passed": True, "matched_label": g, "mode": "numeric_zero"}
            elif abs(pred_num - g_num) / abs(g_num) <= 0.05:
                return {"passed": True, "matched_label": g, "mode": "relaxed_5pct"}

    return {"passed": False, "matched_label": golds[0], "mode": "mismatch"}


def run_chartqa_inference(
    example: Dict[str, Any],
    provider: str = "gemini",
    custom_prompt: Optional[str] = None,
    ledger: Optional[ProvenanceLedger] = None,
) -> Dict[str, Any]:
    """Run multimodal chart question answering on one ChartQA example and score it."""
    img_bytes = example.get("image_bytes") or b""
    if not img_bytes:
        return {"ok": False, "error": "Missing image bytes in example."}

    question = (custom_prompt or example.get("query") or "Summarize the main values in this chart.").strip()
    prompt = (
        f"Answer this chart question accurately and concisely. "
        f"Give ONLY the direct final answer first (a single number, word, or short phrase), "
        f"and optionally a one-line explanation on a new line.\n\nQuestion: {question}"
    )
    t0 = time.time()
    prov = provider.strip().lower()

    try:
        answer_text = ""
        raw_full = ""

        if prov == "gemini":
            from google import genai
            from google.genai import types

            gem_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
            if not gem_key:
                return {"ok": False, "error": "GEMINI_API_KEY not configured."}
            client = genai.Client(api_key=gem_key, http_options=types.HttpOptions(timeout=25000))
            last_gem_err = None
            resp = None
            for gem_model in ("gemini-3-flash-preview", "gemini-3.8-flash"):
                try:
                    resp = client.models.generate_content(
                        model=gem_model,
                        contents=[
                            types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
                            prompt,
                        ],
                    )
                    break
                except Exception as ge:
                    last_gem_err = ge
                    err_str = str(ge).lower()
                    if not any(tok in err_str for tok in ("404", "504", "not available", "deadline")):
                        raise
            if resp is None and last_gem_err is not None:
                raise last_gem_err
            raw_full = str(getattr(resp, "text", "") or "").strip()
            answer_text = raw_full.splitlines()[0].strip() if raw_full else ""

        elif prov in ("kimi", "minimax"):
            from tools.nvidia_client import NvidiaNimClient

            nim = NvidiaNimClient()
            model_id = "moonshotai/kimi-k3.1-pro" if prov == "kimi" else "minimaxai/minimax-m3.1-flash"
            b64 = base64.b64encode(img_bytes).decode("ascii")
            res = nim.analyze_image_url(
                image_url=f"data:image/png;base64,{b64}",
                prompt=prompt,
                model=model_id,
                max_tokens=1024,
                ledger=ledger,
                ticker="CHARTQA",
            )
            raw_full = str(res.get("content") or "").strip()
            answer_text = raw_full.splitlines()[0].strip() if raw_full else ""

        elif prov == "nemotron_parse":
            from tools.nvidia_client import NvidiaNimClient

            nim = NvidiaNimClient()
            res = nim.parse_document_page(image_bytes=img_bytes, filename="chartqa.png", ticker="CHARTQA", ledger=ledger)
            if not res.get("ok"):
                return {"ok": False, "error": res.get("error", "Nemotron Parse failed"), "latency_ms": res.get("latency_ms", 0.0)}
            raw_full = str(res.get("content") or "").strip()
            answer_text = raw_full

        else:
            return {"ok": False, "error": f"Unknown ChartQA provider: {provider}"}

        latency_ms = (time.time() - t0) * 1000.0
        score = score_chartqa_answer(answer_text, example.get("labels") or [])
        return {
            "ok": True,
            "provider": prov,
            "answer": answer_text,
            "raw_response": raw_full,
            "score": score,
            "latency_ms": latency_ms,
        }
    except Exception as exc:
        return {
            "ok": False,
            "provider": prov,
            "error": str(exc)[:240],
            "latency_ms": (time.time() - t0) * 1000.0,
        }


def export_chartqa_image(split: str, index: int, out_path: str, custom_dir: Optional[str] = None) -> str:
    """Save a ChartQA example PNG to disk for visual inspection."""
    ex = load_chartqa_example(split=split, index=index, custom_dir=custom_dir)
    dest = pathlib.Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(ex["image_bytes"])
    return str(dest)


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect and run ChartQA examples locally")
    parser.add_argument("--status", action="store_true", help="Print ChartQA dataset split counts")
    parser.add_argument("--split", default="val", choices=["val", "test", "train"])
    parser.add_argument("--search", default="", help="Filter questions/labels by keywords")
    parser.add_argument("--index", type=int, default=0, help="Row index within split")
    parser.add_argument("--export-png", default="", help="Optional path to save chart PNG")
    parser.add_argument("--run-model", default="", choices=["", "gemini", "kimi", "minimax", "nemotron_parse"])
    args = parser.parse_args()

    if args.status:
        print(get_chartqa_status())
        return

    if args.search:
        hits = search_chartqa_queries(split=args.split, query_filter=args.search, limit=15)
        for h in hits:
            print(f"[{h['split']} #{h['index']}] ({h['origin']}) Q: {h['query']} | A: {h['labels']}")
        return

    ex = load_chartqa_example(split=args.split, index=args.index)
    print(f"ChartQA {ex['split']} #{ex['index']} ({ex['origin']}) | Image bytes: {len(ex['image_bytes'])}")
    print("Query:", ex["query"])
    print("Ground Truth:", ex["labels"])

    if args.export_png:
        saved = export_chartqa_image(args.split, args.index, args.export_png)
        print("Saved PNG:", saved)

    if args.run_model:
        res = run_chartqa_inference(ex, provider=args.run_model)
        print("Inference:", {k: v for k, v in res.items() if k != "raw_response"})


if __name__ == "__main__":
    main()
