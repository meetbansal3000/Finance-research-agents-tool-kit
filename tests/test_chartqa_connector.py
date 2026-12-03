"""
tests/test_chartqa_connector.py - Unit & integration tests for ChartQA connector
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tools.chartqa_connector import (
    get_chartqa_status,
    load_chartqa_example,
    resolve_chartqa_dir,
    score_chartqa_answer,
    search_chartqa_queries,
)


def test_score_chartqa_answer_exact_and_relaxed_tolerance():
    assert score_chartqa_answer("Blue", ["Blue"])["passed"] is True
    assert score_chartqa_answer("blue.", ["Blue"])["passed"] is True
    assert score_chartqa_answer("57.5%", ["56"])["passed"] is True  # ~2.68% off <= 5%
    assert score_chartqa_answer("70", ["56"])["passed"] is False
    assert score_chartqa_answer("Red", ["Blue"])["passed"] is False


def test_local_chartqa_parquet_lazy_load_and_search():
    if resolve_chartqa_dir() is None:
        return
    status = get_chartqa_status()
    assert status["available"] is True
    assert status["splits"]["val"] == 1920
    assert status["splits"]["test"] == 2500
    assert status["splits"]["train"] == 28299

    ex = load_chartqa_example(split="val", index=0)
    assert ex["query"]
    assert len(ex["labels"]) >= 1
    assert len(ex["image_bytes"]) > 1000

    hits = search_chartqa_queries(split="val", query_filter="highest", limit=5)
    assert len(hits) >= 1
    assert all("highest" in h["query"].lower() for h in hits)
