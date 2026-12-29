"""SEC EDGAR fundamentals & filings provider powered by edgartools + SQLiteTTLCache."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any, Dict, List, Optional

import pandas as pd
from edgar import Company, set_identity

from terminal.cache import AsyncTokenBucket, SQLiteTTLCache
from terminal.config import TerminalConfig, get_config
from terminal.providers.base import (
    FilingSummary,
    FinancialStatement,
    FundamentalsProvider,
)

logger = logging.getLogger(__name__)

DEFAULT_FILING_FORMS = ["10-K", "10-Q", "8-K", "DEF 14A"]
MAX_ITEM_CHARS = 12000


def _sanitize_scalar(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (int,)):
        return int(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return float(val)
    try:
        if pd.isna(val):
            return None
    except Exception:
        pass
    if hasattr(val, "item"):
        try:
            return _sanitize_scalar(val.item())
        except Exception:
            pass
    return str(val)


def _truncate_text(text: Optional[str], max_chars: int = MAX_ITEM_CHARS) -> Optional[str]:
    if not text:
        return None
    cleaned = re.sub(r"\n{3,}", "\n\n", str(text)).strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + "\n... [truncated]"


def _to_dataframe(stmt_obj: Any) -> Optional[pd.DataFrame]:
    if stmt_obj is None:
        return None
    if isinstance(stmt_obj, pd.DataFrame):
        return stmt_obj
    if hasattr(stmt_obj, "to_dataframe"):
        return stmt_obj.to_dataframe()
    return None


def _extract_statement_table(
    symbol: str,
    statement_type: str,
    stmt_obj: Any,
) -> FinancialStatement:
    df = _to_dataframe(stmt_obj)
    if df is None or df.empty:
        return FinancialStatement(
            symbol=symbol,
            statement_type=statement_type,
            columns=[],
            rows=[],
            source="edgartools",
            warnings=[f"No {statement_type} data available for {symbol}"],
        )

    # Identify period columns (skip metadata/label columns)
    meta_cols = {
        "concept",
        "label",
        "standard_concept",
        "level",
        "depth",
        "abstract",
        "is_abstract",
        "is_total",
        "section",
        "confidence",
        "dimension",
        "dimension_metadata",
        "unit",
        "point_in_time",
        "balance",
        "weight",
        "preferred_sign",
        "parent_concept",
        "parent_abstract_concept",
    }
    raw_cols = [str(c) for c in df.columns]
    period_cols = [c for c in raw_cols if c.lower() not in meta_cols]

    # Sort period columns chronologically descending or preserve as reported
    rows: List[Dict[str, Any]] = []
    for idx, series in df.iterrows():
        label = ""
        if "label" in df.columns and pd.notna(series.get("label")):
            label = str(series.get("label"))
        elif "concept" in df.columns and pd.notna(series.get("concept")):
            label = str(series.get("concept"))
        else:
            label = str(idx)

        # Skip pure abstract section headers with all-null values
        values: Dict[str, Any] = {}
        has_numeric = False
        for col in period_cols:
            val = _sanitize_scalar(series.get(col))
            if isinstance(val, (int, float)):
                has_numeric = True
            values[col] = val

        if not has_numeric and bool(series.get("abstract", False) or series.get("is_abstract", False)):
            continue

        row_dict: Dict[str, Any] = {"label": label}
        if "concept" in df.columns and pd.notna(series.get("concept")):
            row_dict["concept"] = str(series.get("concept"))
        row_dict.update(values)
        rows.append(row_dict)

    return FinancialStatement(
        symbol=symbol,
        statement_type=statement_type,
        columns=period_cols,
        rows=rows,
        source="edgartools",
        warnings=[],
    )


def _find_metric_row(
    rows: List[Dict[str, Any]],
    patterns: List[str],
) -> Optional[Dict[str, Any]]:
    for pat in patterns:
        regex = re.compile(pat, re.IGNORECASE)
        for row in rows:
            label = str(row.get("label", ""))
            concept = str(row.get("concept", ""))
            if regex.search(label) or (concept and regex.search(concept)):
                return row
    return None


def _compute_margins_and_growth(income: FinancialStatement) -> Dict[str, Any]:
    cols = income.columns
    rows = income.rows
    if not cols or not rows:
        return {"margins": {}, "yoy_growth": {}}

    rev_row = _find_metric_row(rows, [r"^(total\s+)?revenues?$", r"revenue", r"net\s+sales", r"salesrevenue"])
    gp_row = _find_metric_row(rows, [r"^gross\s+profit$", r"grossprofit"])
    op_row = _find_metric_row(rows, [r"^operating\s+income", r"income\s+from\s+operations", r"operatingincomeloss"])
    ni_row = _find_metric_row(rows, [r"^net\s+income", r"netincomeloss"])

    margins: Dict[str, Dict[str, Optional[float]]] = {}
    for col in cols:
        rev = rev_row.get(col) if rev_row else None
        gp = gp_row.get(col) if gp_row else None
        op = op_row.get(col) if op_row else None
        ni = ni_row.get(col) if ni_row else None

        def _pct(num: Any, den: Any) -> Optional[float]:
            if isinstance(num, (int, float)) and isinstance(den, (int, float)) and den != 0:
                return round((float(num) / float(den)) * 100.0, 2)
            return None

        margins[col] = {
            "gross_margin_pct": _pct(gp, rev),
            "operating_margin_pct": _pct(op, rev),
            "net_margin_pct": _pct(ni, rev),
        }

    # Compute YoY growth comparing chronologically ordered period columns
    ordered_cols = sorted(cols)
    yoy_growth: Dict[str, Dict[str, Optional[float]]] = {}
    metric_map = {
        "revenue_yoy_pct": rev_row,
        "operating_income_yoy_pct": op_row,
        "net_income_yoy_pct": ni_row,
    }
    for i in range(1, len(ordered_cols)):
        curr_col = ordered_cols[i]
        prev_col = ordered_cols[i - 1]
        period_growth: Dict[str, Optional[float]] = {}
        for metric_name, m_row in metric_map.items():
            curr_val = m_row.get(curr_col) if m_row else None
            prev_val = m_row.get(prev_col) if m_row else None
            if (
                isinstance(curr_val, (int, float))
                and isinstance(prev_val, (int, float))
                and prev_val != 0
            ):
                period_growth[metric_name] = round(
                    ((float(curr_val) - float(prev_val)) / abs(float(prev_val))) * 100.0,
                    2,
                )
            else:
                period_growth[metric_name] = None
        yoy_growth[curr_col] = period_growth

    return {"margins": margins, "yoy_growth": yoy_growth}


def _build_filing_url(filing: Any) -> str:
    """Build direct SEC EDGAR URL from metadata without triggering SGML downloads."""
    primary_doc = getattr(filing, "primary_document", None)
    base_dir = getattr(filing, "base_dir", None)
    if primary_doc and base_dir:
        return f"{str(base_dir).rstrip('/')}/{str(primary_doc).lstrip('/')}"
    for attr in ("homepage_url", "url", "filing_url"):
        val = getattr(filing, attr, None)
        if val:
            return str(val)
    return ""


def _slice_filings(entity_filings: Any, limit: int) -> List[Any]:
    """Slice an edgartools EntityFilings or sequence without materializing all history."""
    if entity_filings is None:
        return []
    if hasattr(entity_filings, "head"):
        try:
            return list(entity_filings.head(limit))
        except Exception:
            pass
    return list(entity_filings)[:limit]


def _extract_filing_items(filing: Any) -> Dict[str, Optional[str]]:
    item_1a: Optional[str] = None
    item_7: Optional[str] = None
    try:
        obj = filing.obj()
    except Exception:
        obj = None

    if obj is not None:
        # 10-K exposes .risk_factors and .management_discussion
        for attr in ("risk_factors",):
            try:
                val = getattr(obj, attr, None)
                if val:
                    item_1a = _truncate_text(str(val))
                    break
            except Exception:
                pass
        for attr in ("management_discussion",):
            try:
                val = getattr(obj, attr, None)
                if val:
                    item_7 = _truncate_text(str(val))
                    break
            except Exception:
                pass

        # Fallback via get_item_with_part / section / __getitem__ (covers 10-Q & custom layouts)
        if item_1a is None and hasattr(obj, "get_item_with_part"):
            for part, item in (("Part I", "Item 1A"), ("Part II", "Item 1A")):
                try:
                    val = obj.get_item_with_part(part, item)
                    if val:
                        item_1a = _truncate_text(str(val))
                        break
                except Exception:
                    pass
        if item_7 is None and hasattr(obj, "get_item_with_part"):
            for part, item in (("Part II", "Item 7"), ("Part I", "Item 2")):
                try:
                    val = obj.get_item_with_part(part, item)
                    if val:
                        item_7 = _truncate_text(str(val))
                        break
                except Exception:
                    pass

        if item_1a is None and hasattr(obj, "section"):
            for name in ("Item 1A", "Risk Factors"):
                try:
                    val = obj.section(name)
                    if val:
                        item_1a = _truncate_text(str(val))
                        break
                except Exception:
                    pass
        if item_7 is None and hasattr(obj, "section"):
            for name in ("Item 7", "Item 2", "Management's Discussion and Analysis"):
                try:
                    val = obj.section(name)
                    if val:
                        item_7 = _truncate_text(str(val))
                        break
                except Exception:
                    pass

    return {"item_1a": item_1a, "item_7": item_7}


class EdgarProvider(FundamentalsProvider):
    """SEC EDGAR fundamentals and filings provider backed by edgartools & SQLiteTTLCache."""

    def __init__(
        self,
        config: Optional[TerminalConfig] = None,
        cache: Optional[SQLiteTTLCache] = None,
        rate_limiter: Optional[AsyncTokenBucket] = None,
    ) -> None:
        self.config = config or get_config()
        self.cache = cache or SQLiteTTLCache(self.config.cache_db)
        self.rate_limiter = rate_limiter or AsyncTokenBucket(
            self.config.edgar_rpm,
            self.config.edgar_burst,
        )
        set_identity(self.config.sec_edgar_identity)

    def _fetch_financials_sync(
        self,
        symbol: str,
        period: str,
        periods: int,
    ) -> Dict[str, Any]:
        set_identity(self.config.sec_edgar_identity)
        warnings: List[str] = []
        company = Company(symbol)
        if getattr(company, "not_found", False):
            return {
                "symbol": symbol,
                "cik": None,
                "company_name": None,
                "period": period,
                "statements": {
                    "income": FinancialStatement(symbol=symbol, statement_type="income", columns=[], rows=[]).model_dump(),
                    "balance_sheet": FinancialStatement(symbol=symbol, statement_type="balance_sheet", columns=[], rows=[]).model_dump(),
                    "cash_flow": FinancialStatement(symbol=symbol, statement_type="cash_flow", columns=[], rows=[]).model_dump(),
                },
                "margins": {},
                "yoy_growth": {},
                "warnings": [f"Ticker '{symbol}' not found on SEC EDGAR"],
                "source": "edgartools",
            }

        inc_raw = None
        bs_raw = None
        cf_raw = None
        try:
            inc_raw = company.income_statement(periods=periods, period=period, as_dataframe=True)
        except Exception as exc:
            warnings.append(f"Income statement unavailable for {symbol}: {exc}")

        try:
            bs_raw = company.balance_sheet(periods=periods, period=period, as_dataframe=True)
        except Exception as exc:
            warnings.append(f"Balance sheet unavailable for {symbol}: {exc}")

        try:
            cf_raw = company.cash_flow_statement(periods=periods, period=period, as_dataframe=True)
        except Exception as exc:
            warnings.append(f"Cash flow statement unavailable for {symbol}: {exc}")

        income_stmt = _extract_statement_table(symbol, "income", inc_raw)
        balance_stmt = _extract_statement_table(symbol, "balance_sheet", bs_raw)
        cash_flow_stmt = _extract_statement_table(symbol, "cash_flow", cf_raw)
        derived = _compute_margins_and_growth(income_stmt)

        return {
            "symbol": symbol,
            "cik": str(getattr(company, "cik", "") or ""),
            "company_name": str(getattr(company, "name", "") or symbol),
            "period": period,
            "statements": {
                "income": income_stmt.model_dump(),
                "balance_sheet": balance_stmt.model_dump(),
                "cash_flow": cash_flow_stmt.model_dump(),
            },
            "margins": derived["margins"],
            "yoy_growth": derived["yoy_growth"],
            "warnings": warnings,
            "source": "edgartools",
        }

    async def get_financials(
        self,
        symbol: str,
        period: str = "annual",
        periods: int = 4,
    ) -> Dict[str, Any]:
        sym = (symbol or "").strip().upper()
        if "/" in sym or sym.endswith("-USD"):
            return {
                "symbol": sym,
                "cik": None,
                "company_name": None,
                "period": period,
                "statements": {
                    "income": FinancialStatement(symbol=sym, statement_type="income", columns=[], rows=[]).model_dump(),
                    "balance_sheet": FinancialStatement(symbol=sym, statement_type="balance_sheet", columns=[], rows=[]).model_dump(),
                    "cash_flow": FinancialStatement(symbol=sym, statement_type="cash_flow", columns=[], rows=[]).model_dump(),
                },
                "margins": {},
                "yoy_growth": {},
                "warnings": [f"SEC EDGAR statements are not applicable to crypto/FX symbol {sym}"],
                "source": "edgartools",
            }

        cache_key = f"edgar:financials:{sym}:{period}:{periods}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        await self.rate_limiter.acquire()
        try:
            result = await asyncio.to_thread(self._fetch_financials_sync, sym, period, periods)
            self.cache.set(cache_key, result, ttl_seconds=self.config.edgar_statements_ttl)
            return result
        except Exception as exc:
            logger.warning("EdgarProvider get_financials failed for %s: %s", sym, exc)
            return {
                "symbol": sym,
                "cik": None,
                "company_name": None,
                "period": period,
                "statements": {
                    "income": FinancialStatement(symbol=sym, statement_type="income", columns=[], rows=[]).model_dump(),
                    "balance_sheet": FinancialStatement(symbol=sym, statement_type="balance_sheet", columns=[], rows=[]).model_dump(),
                    "cash_flow": FinancialStatement(symbol=sym, statement_type="cash_flow", columns=[], rows=[]).model_dump(),
                },
                "margins": {},
                "yoy_growth": {},
                "warnings": [f"SEC EDGAR fetch failed for {sym}: {exc}"],
                "source": "edgartools",
            }

    def _fetch_filings_sync(
        self,
        symbol: str,
        forms: List[str],
        limit: int,
        extract_items: bool,
    ) -> Dict[str, Any]:
        set_identity(self.config.sec_edgar_identity)
        warnings: List[str] = []
        company = Company(symbol)
        if getattr(company, "not_found", False):
            return {
                "symbol": symbol,
                "cik": None,
                "company_name": None,
                "filings": [],
                "warnings": [f"Ticker '{symbol}' not found on SEC EDGAR"],
                "source": "edgartools",
            }

        try:
            entity_filings = company.get_filings(form=forms, trigger_full_load=False)
        except TypeError:
            entity_filings = company.get_filings(form=forms)
        filings_out: List[Dict[str, Any]] = []
        extracted_forms: set[str] = set()

        for filing in _slice_filings(entity_filings, limit):
            form = str(getattr(filing, "form", "") or "")
            acc = str(getattr(filing, "accession_number", "") or getattr(filing, "accession_no", "") or "")
            fdate = str(getattr(filing, "filing_date", "") or "")
            desc = str(
                getattr(filing, "primary_doc_description", "")
                or getattr(filing, "description", "")
                or form
            )
            url = _build_filing_url(filing)

            item_1a: Optional[str] = None
            item_7: Optional[str] = None
            base_form = form.replace("/A", "").strip().upper()
            if extract_items and base_form in {"10-K", "10-Q"} and base_form not in extracted_forms:
                items = _extract_filing_items(filing)
                item_1a = items["item_1a"]
                item_7 = items["item_7"]
                extracted_forms.add(base_form)

            summary = FilingSummary(
                accession_no=acc,
                form=form,
                filing_date=fdate,
                description=desc,
                url=url,
                item_1a=item_1a,
                item_7=item_7,
            )
            filings_out.append(summary.model_dump())

        return {
            "symbol": symbol,
            "cik": str(getattr(company, "cik", "") or ""),
            "company_name": str(getattr(company, "name", "") or symbol),
            "filings": filings_out,
            "warnings": warnings,
            "source": "edgartools",
        }

    def _fetch_filing_items_sync(self, symbol: str, accession_no: str) -> Dict[str, Any]:
        set_identity(self.config.sec_edgar_identity)
        warnings: List[str] = []
        company = Company(symbol)
        if getattr(company, "not_found", False):
            return {
                "symbol": symbol,
                "accession_no": accession_no,
                "form": "",
                "filing_date": "",
                "url": "",
                "item_1a": None,
                "item_7": None,
                "warnings": [f"Ticker '{symbol}' not found on SEC EDGAR"],
                "source": "edgartools",
            }

        target = None
        try:
            matches = company.get_filings(accession_number=accession_no, trigger_full_load=False)
            sliced = _slice_filings(matches, 5)
            if sliced:
                target = sliced[0]
        except TypeError:
            pass

        if target is None:
            try:
                all_recent = company.get_filings(form=DEFAULT_FILING_FORMS, trigger_full_load=False)
            except TypeError:
                all_recent = company.get_filings(form=DEFAULT_FILING_FORMS)
            for candidate in _slice_filings(all_recent, 40):
                acc = str(
                    getattr(candidate, "accession_number", "")
                    or getattr(candidate, "accession_no", "")
                    or ""
                )
                if acc == accession_no:
                    target = candidate
                    break

        if target is None:
            return {
                "symbol": symbol,
                "accession_no": accession_no,
                "form": "",
                "filing_date": "",
                "url": "",
                "item_1a": None,
                "item_7": None,
                "warnings": [f"Filing '{accession_no}' not found for {symbol}"],
                "source": "edgartools",
            }

        items = _extract_filing_items(target)
        return {
            "symbol": symbol,
            "accession_no": accession_no,
            "form": str(getattr(target, "form", "") or ""),
            "filing_date": str(getattr(target, "filing_date", "") or ""),
            "url": _build_filing_url(target),
            "item_1a": items["item_1a"],
            "item_7": items["item_7"],
            "warnings": warnings,
            "source": "edgartools",
        }

    async def get_filing_items(self, symbol: str, accession_no: str) -> Dict[str, Any]:
        """Extract Item 1A and Item 7 excerpts on demand for a single SEC filing."""
        sym = (symbol or "").strip().upper()
        acc = (accession_no or "").strip()
        if not acc:
            return {
                "symbol": sym,
                "accession_no": "",
                "form": "",
                "filing_date": "",
                "url": "",
                "item_1a": None,
                "item_7": None,
                "warnings": ["Accession number is required"],
                "source": "edgartools",
            }
        if "/" in sym or sym.endswith("-USD"):
            return {
                "symbol": sym,
                "accession_no": acc,
                "form": "",
                "filing_date": "",
                "url": "",
                "item_1a": None,
                "item_7": None,
                "warnings": [f"SEC EDGAR filings are not applicable to crypto/FX symbol {sym}"],
                "source": "edgartools",
            }

        cache_key = f"edgar:filing_items:{sym}:{acc}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        await self.rate_limiter.acquire()
        try:
            result = await asyncio.to_thread(self._fetch_filing_items_sync, sym, acc)
            self.cache.set(cache_key, result, ttl_seconds=self.config.edgar_filings_ttl)
            return result
        except Exception as exc:
            logger.warning("EdgarProvider get_filing_items failed for %s (%s): %s", sym, acc, exc)
            return {
                "symbol": sym,
                "accession_no": acc,
                "form": "",
                "filing_date": "",
                "url": "",
                "item_1a": None,
                "item_7": None,
                "warnings": [f"SEC EDGAR item extraction failed for {sym} {acc}: {exc}"],
                "source": "edgartools",
            }

    async def get_filings(
        self,
        symbol: str,
        forms: Optional[List[str]] = None,
        limit: int = 12,
        extract_items: bool = True,
        include_items: Optional[bool] = None,
    ) -> Dict[str, Any]:
        sym = (symbol or "").strip().upper()
        target_forms = list(forms or DEFAULT_FILING_FORMS)
        limit = max(1, min(int(limit), 40))
        if include_items is not None:
            extract_items = bool(include_items)

        if "/" in sym or sym.endswith("-USD"):
            return {
                "symbol": sym,
                "cik": None,
                "company_name": None,
                "filings": [],
                "warnings": [f"SEC EDGAR filings are not applicable to crypto/FX symbol {sym}"],
                "source": "edgartools",
            }

        forms_key = ",".join(target_forms)
        cache_key = f"edgar:filings:{sym}:{forms_key}:{limit}:{int(extract_items)}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached

        await self.rate_limiter.acquire()
        try:
            result = await asyncio.to_thread(
                self._fetch_filings_sync,
                sym,
                target_forms,
                limit,
                extract_items,
            )
            self.cache.set(cache_key, result, ttl_seconds=self.config.edgar_filings_ttl)
            return result
        except Exception as exc:
            logger.warning("EdgarProvider get_filings failed for %s: %s", sym, exc)
            return {
                "symbol": sym,
                "cik": None,
                "company_name": None,
                "filings": [],
                "warnings": [f"SEC EDGAR filings fetch failed for {sym}: {exc}"],
                "source": "edgartools",
            }
