"""
tests/test_awesome_quant_catalog.py - Unit tests for Awesome Quant catalog connector
"""

from __future__ import annotations

import os
import pathlib
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tools.awesome_quant_catalog import (
    DEFAULT_LOCAL_AWESOME_QUANT_README,
    get_awesome_quant_summary,
    parse_awesome_quant_markdown,
    search_awesome_quant,
)

SAMPLE_MD = """# Awesome Quant

## Contents
- [Financial Instruments & Pricing](#financial-instruments--pricing)
- [Portfolio Optimization & Risk Analysis](#portfolio-optimization--risk-analysis)

## Financial Instruments & Pricing

- [QuantLib](https://www.quantlib.org/) - `C++` `Python` - Open-source quantitative finance library. [GitHub](https://github.com/lballabio/QuantLib)
- [pysabr](https://github.com/ynouri/pysabr) - `Python` - SABR model Python implementation.

## Portfolio Optimization & Risk Analysis

- [PyPortfolioOpt](https://github.com/robertmartin8/PyPortfolioOpt) - `Python` - Financial portfolio optimization in Python.
- [PortfolioAnalytics](https://cran.r-project.org/package=PortfolioAnalytics) - `R` - Portfolio analysis and optimization.
"""


def test_parse_awesome_quant_markdown_extracts_fields():
    entries = parse_awesome_quant_markdown(SAMPLE_MD)
    assert len(entries) == 4
    assert entries[0]["name"] == "QuantLib"
    assert entries[0]["category"] == "Financial Instruments & Pricing"
    assert entries[0]["languages"] == ["C++", "Python"]
    assert entries[0]["github_url"] == "https://github.com/lballabio/QuantLib"
    assert entries[1]["github_url"] == "https://github.com/ynouri/pysabr"
    assert entries[3]["languages"] == ["R"]


def test_local_awesome_quant_clone_parses_and_searches():
    if not pathlib.Path(DEFAULT_LOCAL_AWESOME_QUANT_README).is_file():
        return
    summary = get_awesome_quant_summary(allow_remote=False)
    assert summary["total_entries"] >= 250
    assert "Financial Instruments & Pricing" in summary["categories"]
    assert "Python" in summary["languages"]

    py_sabr = search_awesome_quant(query="sabr", language="Python", limit=10, allow_remote=False)
    assert py_sabr["returned"] >= 1
    assert any("sabr" in r["name"].lower() for r in py_sabr["results"])
