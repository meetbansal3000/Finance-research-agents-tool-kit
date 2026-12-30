"""
agents/market_intelligence/market_activity_division.py - Division 4:
Market Activity & Ownership Research (1 Lead + 4 Disjoint Specialists).

Specialists:
- MarketVolumeIntelligenceAnalyst (`volume_liquidity_flow`):
  Strictly OHLCV volume/liquidity microstructure (RVOL, VWAP proximity, volume
  z-score, dollar-volume liquidity tier, OBV accumulation/distribution). Never
  computes price-return benchmarking vs. SPY.
- InsiderActivityAnalyst (`insider_form4_trades`):
  Strictly `insider_transactions` slice of ownership data + SEC CIK linkage
  (buy vs. sell counts, net insider shares/value, cluster buy/sell flags).
- FundHoldingsResearchAnalyst (`institutional_fund_holdings`):
  Strictly `institutional_holders`, `mutualfund_holders`, and `major_holders`
  slices (institutional ownership %, top-10 concentration, sponsorship breadth).
- ShortSellerResearchAnalyst (`short_interest_activist_reports`):
  Strictly `short_interest` slice + keyword screening of Agent Reach/news for
  activist short-report and short-squeeze narratives.

Lead:
- HeadOfMarketActivityOwnershipResearch (`market_activity_ownership_lead`,
  `division_id="market_activity_ownership"`): Synthesizes all 4 specialists into
  a typed `DivisionDossier`.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agents.market_intelligence.schemas import (
    DivisionDossier,
    FindingStatus,
    SignalDirection,
    SpecialistFinding,
    signal_to_score,
)
from agents.market_intelligence.sources import MarketIntelligenceSourceHub
from tools.ledger import ProvenanceLedger


_SHORT_REPORT_KEYWORDS: Tuple[str, ...] = (
    "short seller",
    "short-seller",
    "short report",
    "short squeeze",
    "gamma squeeze",
    "hindenburg",
    "muddy waters",
    "citron",
    "spruce point",
    "culper",
    "fuzzy panda",
    "grizzly research",
    "scorpion capital",
    "wolfpack",
    "bear raid",
    "short interest",
    "days to cover",
    "activist short",
)

_HIGH_ADV_THRESHOLD = 200_000_000.0
_MID_ADV_THRESHOLD = 50_000_000.0
_MIN_ADV_FLOOR = 25_000_000.0


def _clean_ticker(ticker: str) -> str:
    return str(ticker or "").strip().upper()


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("$", "").replace("%", "").strip()
        if not cleaned or cleaned.lower() in ("nan", "none", "n/a", "-", "--"):
            return None
        value = cleaned
    try:
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _record_derived(
    ledger: Optional[ProvenanceLedger],
    *,
    tool: str,
    inputs: Dict[str, Any],
    output: Any,
    source: str,
    ticker: str,
    source_tag: str,
    notes: str,
    payload: Optional[Any] = None,
    input_refs: Optional[List[str]] = None,
) -> Optional[str]:
    if ledger is None:
        return None
    try:
        return ledger.record(
            tool=tool,
            inputs=inputs,
            output=output,
            raw_value=output,
            source=source,
            ticker=ticker,
            source_tag=source_tag,
            notes=notes,
            payload=payload if payload is not None else output,
            input_refs=input_refs,
        )
    except Exception:
        return None


def _dedupe_strings(items: Sequence[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _lookup_field(row: Dict[str, Any], candidates: Sequence[str]) -> Any:
    lower_map = {str(k).strip().lower(): v for k, v in row.items()}
    for cand in candidates:
        c = cand.lower()
        if c in lower_map and lower_map[c] is not None:
            return lower_map[c]
    for cand in candidates:
        c = cand.lower()
        for k, v in lower_map.items():
            if c in k and v is not None:
                return v
    return None


def _normalize_pct(raw: Any) -> Optional[float]:
    val = _safe_float(raw)
    if val is None:
        return None
    if isinstance(raw, str) and "%" in raw:
        return round(val, 2)
    if 0.0 <= abs(val) <= 1.0:
        return round(val * 100.0, 2)
    return round(val, 2)


def _extract_ohlcv_series(bars: Any) -> Tuple[List[float], List[float], List[float], List[float]]:
    """Return aligned (highs, lows, closes, volumes) lists from a DataFrame or list of dicts."""
    highs: List[float] = []
    lows: List[float] = []
    closes: List[float] = []
    volumes: List[float] = []

    if bars is None:
        return highs, lows, closes, volumes

    if isinstance(bars, list):
        for row in bars:
            if not isinstance(row, dict):
                continue
            c = _safe_float(_lookup_field(row, ("close", "adj close")))
            v = _safe_float(_lookup_field(row, ("volume",)))
            if c is None or v is None:
                continue
            h = _safe_float(_lookup_field(row, ("high",)))
            lo = _safe_float(_lookup_field(row, ("low",)))
            closes.append(c)
            volumes.append(max(0.0, v))
            highs.append(h if h is not None else c)
            lows.append(lo if lo is not None else c)
        return highs, lows, closes, volumes

    # Assume pandas DataFrame-like object
    try:
        if getattr(bars, "empty", True):
            return highs, lows, closes, volumes
        col_map = {str(c).strip().lower(): c for c in bars.columns}
        c_col = col_map.get("close") or col_map.get("adj close")
        v_col = col_map.get("volume")
        h_col = col_map.get("high")
        l_col = col_map.get("low")
        if c_col is None or v_col is None:
            return highs, lows, closes, volumes
        for i in range(len(bars)):
            c = _safe_float(bars[c_col].iloc[i])
            v = _safe_float(bars[v_col].iloc[i])
            if c is None or v is None:
                continue
            h = _safe_float(bars[h_col].iloc[i]) if h_col is not None else c
            lo = _safe_float(bars[l_col].iloc[i]) if l_col is not None else c
            closes.append(c)
            volumes.append(max(0.0, v))
            highs.append(h if h is not None else c)
            lows.append(lo if lo is not None else c)
    except Exception:
        return [], [], [], []
    return highs, lows, closes, volumes


def _aggregate_signal(score: float, all_unavailable: bool, has_red_flags: bool) -> SignalDirection:
    if all_unavailable:
        return "unknown"
    if score >= 60.0:
        return "bullish"
    if score <= 35.0:
        return "bearish"
    if score < 48.0 or (has_red_flags and score < 55.0):
        return "caution"
    return "neutral"


class MarketVolumeIntelligenceAnalyst:
    """
    Specialist 4A: Owns `volume_liquidity_flow`.
    Analyzes institutional volume footprint (RVOL, VWAP proximity, volume spike
    z-score, dollar-volume liquidity tier, OBV accumulation/distribution).
    NEVER computes price returns or SPY benchmarking.
    """

    agent_id = "market_volume_intelligence_analyst"
    agent_name = "Market Volume Intelligence Analyst"
    division = "market_activity"
    reused_modules = [
        "tools.market_data_feed",
        "tools.trading_analytics",
        "tools.tca_model",
    ]
    owned_inputs = ["volume_liquidity_flow"]
    excluded_scope = [
        "price_return_benchmarking",
        "insider_form4_trades",
        "institutional_fund_holdings",
    ]

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger

    def analyze(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        warnings: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        ohlcv = self.source_hub.get_ohlcv_history(sym) or {}
        if ohlcv.get("ledger_id"):
            ledger_ids.append(str(ohlcv["ledger_id"]))

        if not ohlcv.get("available"):
            warnings.append(f"OHLCV history unavailable for {sym} ({ohlcv.get('reason') or 'missing'}).")
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Volume and liquidity flow data unavailable for {sym}.",
                metrics={"bar_count": 0, "rvol": None, "vwap_20d": None, "obv_trend": "unknown"},
                reused_modules=list(self.reused_modules),
                warnings=warnings,
                ledger_ids=ledger_ids,
            )

        highs, lows, closes, volumes = _extract_ohlcv_series(ohlcv.get("bars"))
        if len(closes) < 2 or sum(volumes) <= 0:
            warnings.append(f"OHLCV volume series insufficient for {sym} ({len(closes)} valid bar(s)).")
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"Insufficient volume bars to compute liquidity footprint for {sym}.",
                metrics={"bar_count": len(closes), "rvol": None, "vwap_20d": None, "obv_trend": "unknown"},
                reused_modules=list(self.reused_modules),
                warnings=warnings,
                ledger_ids=ledger_ids,
            )

        sources.append(str(ohlcv.get("source") or "tools.market_data_feed"))

        window = min(20, len(volumes))
        recent_vol = volumes[-window:]
        recent_close = closes[-window:]
        recent_high = highs[-window:]
        recent_low = lows[-window:]

        latest_volume = volumes[-1]
        latest_close = closes[-1]
        avg_vol_20d = sum(recent_vol) / window
        rvol = (latest_volume / avg_vol_20d) if avg_vol_20d > 0 else None

        vol_variance = sum((v - avg_vol_20d) ** 2 for v in recent_vol) / window
        vol_std = math.sqrt(vol_variance)
        volume_zscore = ((latest_volume - avg_vol_20d) / vol_std) if vol_std > 0 else 0.0
        volume_spike_count_20d = sum(
            1 for v in recent_vol if vol_std > 0 and ((v - avg_vol_20d) / vol_std) >= 2.0
        )

        # Typical-price VWAP over trailing window
        vol_sum = sum(recent_vol)
        vwap_20d = (
            sum(((hi + lo + cl) / 3.0) * vol for hi, lo, cl, vol in zip(recent_high, recent_low, recent_close, recent_vol))
            / vol_sum
            if vol_sum > 0
            else None
        )
        price_vs_vwap_pct = (
            ((latest_close - vwap_20d) / vwap_20d) * 100.0
            if (vwap_20d is not None and vwap_20d > 0)
            else None
        )

        # Dollar-volume liquidity regime
        dollar_vols = [c * v for c, v in zip(recent_close, recent_vol)]
        avg_dollar_volume_20d = sum(dollar_vols) / window
        if avg_dollar_volume_20d >= _HIGH_ADV_THRESHOLD:
            liquidity_tier = "HIGH_INSTITUTIONAL"
        elif avg_dollar_volume_20d >= _MID_ADV_THRESHOLD:
            liquidity_tier = "INSTITUTIONAL"
        elif avg_dollar_volume_20d >= _MIN_ADV_FLOOR:
            liquidity_tier = "MODERATE"
        else:
            liquidity_tier = "THIN"

        # OBV accumulation / distribution strictly over volume flow
        obv_series: List[float] = [0.0]
        for idx in range(1, len(closes)):
            if closes[idx] > closes[idx - 1]:
                obv_series.append(obv_series[-1] + volumes[idx])
            elif closes[idx] < closes[idx - 1]:
                obv_series.append(obv_series[-1] - volumes[idx])
            else:
                obv_series.append(obv_series[-1])
        obv_window = obv_series[-window:]
        obv_delta = obv_window[-1] - obv_window[0]
        obv_norm = (obv_delta / vol_sum) if vol_sum > 0 else 0.0
        if obv_norm > 0.15:
            obv_trend = "accumulation"
        elif obv_norm < -0.15:
            obv_trend = "distribution"
        else:
            obv_trend = "neutral"

        # Signal strictly from volume/VWAP/OBV flow
        signal: SignalDirection = "neutral"
        if liquidity_tier == "THIN":
            red_flags.append(
                f"Thin liquidity regime: 20d avg dollar volume (${avg_dollar_volume_20d:,.0f}) is below ${_MIN_ADV_FLOOR:,.0f}."
            )
            signal = "caution"
        if abs(volume_zscore) >= 2.5:
            red_flags.append(
                f"Abnormal volume spike detected (z-score={volume_zscore:+.2f}, RVOL={rvol:.2f}x)."
            )
        if obv_trend == "accumulation" and (price_vs_vwap_pct is None or price_vs_vwap_pct >= 0.0):
            signal = "bullish" if liquidity_tier != "THIN" else "caution"
        elif obv_trend == "distribution" and (price_vs_vwap_pct is not None and price_vs_vwap_pct < 0.0):
            signal = "bearish" if volume_zscore >= 1.5 else "caution"

        key_points.append(
            f"RVOL={rvol:.2f}x (latest vol={latest_volume:,.0f} vs. {window}d avg={avg_vol_20d:,.0f}, z={volume_zscore:+.2f})."
        )
        if vwap_20d is not None and price_vs_vwap_pct is not None:
            key_points.append(
                f"20d VWAP proximity: {price_vs_vwap_pct:+.2f}% (VWAP=${vwap_20d:.2f})."
            )
        key_points.append(
            f"Liquidity tier={liquidity_tier} (20d avg dollar volume=${avg_dollar_volume_20d:,.0f}); OBV flow={obv_trend} (norm={obv_norm:+.2f})."
        )

        confidence = round(min(0.9, 0.45 + (0.35 if window >= 15 else 0.15) + (0.1 if abs(obv_norm) > 0.2 else 0.0)), 2)
        status: FindingStatus = "ok" if window >= 15 else "partial"
        if window < 15:
            warnings.append(f"Volume analysis computed over short window ({window} bar(s)); 20 bars preferred.")

        metrics: Dict[str, Any] = {
            "bar_count": len(closes),
            "window_days": window,
            "latest_volume": round(latest_volume, 0),
            "avg_volume_20d": round(avg_vol_20d, 0),
            "rvol": round(rvol, 3) if rvol is not None else None,
            "volume_zscore": round(volume_zscore, 3),
            "volume_spike_count_20d": volume_spike_count_20d,
            "vwap_20d": round(vwap_20d, 4) if vwap_20d is not None else None,
            "price_vs_vwap_pct": round(price_vs_vwap_pct, 2) if price_vs_vwap_pct is not None else None,
            "avg_dollar_volume_20d": round(avg_dollar_volume_20d, 2),
            "liquidity_tier": liquidity_tier,
            "obv_delta_20d": round(obv_delta, 0),
            "obv_norm_20d": round(obv_norm, 3),
            "obv_trend": obv_trend,
        }

        l_id = _record_derived(
            self.ledger,
            tool="market_intelligence.market_volume_intelligence_analyst",
            inputs={"ticker": sym, "window_days": window},
            output={
                "rvol": metrics["rvol"],
                "volume_zscore": metrics["volume_zscore"],
                "vwap_20d": metrics["vwap_20d"],
                "obv_trend": obv_trend,
                "liquidity_tier": liquidity_tier,
            },
            source=str(ohlcv.get("source") or "tools.market_data_feed"),
            ticker=sym,
            source_tag="VOLUME_LIQUIDITY",
            notes=f"Volume/liquidity flow for {sym}: RVOL={metrics['rvol']}x, OBV={obv_trend}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        last_bar = str(ohlcv.get("last_bar") or "")
        period_end = last_bar[:10] if len(last_bar) >= 10 else None
        summary = (
            f"{sym} liquidity tier is {liquidity_tier} with RVOL={rvol:.2f}x (z={volume_zscore:+.2f}), "
            f"OBV flow={obv_trend}"
            + (f", VWAP delta={price_vs_vwap_pct:+.2f}%." if price_vs_vwap_pct is not None else ".")
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=confidence,
            period_end=period_end,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=_dedupe_strings(red_flags),
            sources=_dedupe_strings(sources),
            ledger_ids=_dedupe_strings(ledger_ids),
            reused_modules=list(self.reused_modules),
            warnings=_dedupe_strings(warnings),
        )


class InsiderActivityAnalyst:
    """
    Specialist 4B: Owns `insider_form4_trades`.
    Uses ONLY `insider_transactions` slice + SEC CIK linkage.
    """

    agent_id = "insider_activity_analyst"
    agent_name = "Insider Activity Analyst"
    division = "market_activity"
    reused_modules = [
        "tools.sec_cik.resolve_cik",
        "tools.deep_researcher_client.DeepResearcherClient",
        "yfinance",
    ]
    owned_inputs = ["insider_form4_trades"]
    excluded_scope = [
        "institutional_fund_holdings",
        "short_interest_activist_reports",
        "volume_liquidity_flow",
    ]

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger

    def analyze(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        warnings: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        cik = self.source_hub.get_sec_cik(sym)
        if cik:
            sources.append("tools.sec_cik.resolve_cik")
        filing_links = self.source_hub.get_sec_filing_links(sym)
        if filing_links:
            sources.extend(
                [
                    filing_links["edgar_browse_form4"],
                    filing_links["submissions"],
                ]
            )

        data = self.source_hub.get_ownership_and_short_data(sym) or {}
        if data.get("ledger_id"):
            ledger_ids.append(str(data["ledger_id"]))
        insider_tx = data.get("insider_transactions")

        if not isinstance(insider_tx, list) or len(insider_tx) == 0:
            reason = data.get("reason") or "no_insider_transactions"
            warnings.append(f"Insider Form 4 transactions unavailable for {sym} ({reason}).")
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No insider transaction records available for {sym}" + (f" (CIK {cik})." if cik else "."),
                metrics={"cik": cik, "total_transactions": 0, "buy_count": 0, "sell_count": 0},
                sources=_dedupe_strings(sources),
                ledger_ids=_dedupe_strings(ledger_ids),
                reused_modules=list(self.reused_modules),
                warnings=warnings,
            )

        sources.append("yfinance.Ticker.insider_transactions")

        buy_count = 0
        sell_count = 0
        other_count = 0
        buy_shares = 0.0
        sell_shares = 0.0
        buy_value = 0.0
        sell_value = 0.0
        buyers: set[str] = set()
        sellers: set[str] = set()

        for row in insider_tx:
            if not isinstance(row, dict):
                continue
            tx_text = str(
                _lookup_field(row, ("transaction", "text", "type", "description")) or ""
            ).lower()
            insider_name = str(
                _lookup_field(row, ("insider", "name", "owner", "reporting owner")) or "unknown"
            ).strip()
            shares = abs(_safe_float(_lookup_field(row, ("shares", "qty", "quantity"))) or 0.0)
            value = abs(_safe_float(_lookup_field(row, ("value", "amount", "usd"))) or 0.0)

            is_non_open = any(tok in tx_text for tok in ("award", "grant", "gift", "option exercise", "conversion", "tax"))
            is_buy = (not is_non_open) and any(tok in tx_text for tok in ("purchase", "buy", "p -", "acquisition"))
            is_sell = (not is_non_open) and any(tok in tx_text for tok in ("sale", "sell", "s -", "disposition"))

            if is_buy:
                buy_count += 1
                buy_shares += shares
                buy_value += value
                buyers.add(insider_name)
            elif is_sell:
                sell_count += 1
                sell_shares += shares
                sell_value += value
                sellers.add(insider_name)
            else:
                other_count += 1

        net_shares = round(buy_shares - sell_shares, 2)
        net_value = round(buy_value - sell_value, 2)
        cluster_buy = len(buyers) >= 2 or buy_count >= 3
        cluster_sell = len(sellers) >= 3 or sell_count >= 4

        directional_total = buy_count + sell_count
        if directional_total == 0:
            signal: SignalDirection = "neutral"
            confidence = 0.35
            warnings.append("All recorded insider transactions were awards/gifts/exercises rather than open-market trades.")
        elif cluster_buy and net_value >= 0:
            signal = "bullish"
            confidence = 0.78
        elif buy_count > sell_count and net_shares >= 0:
            signal = "bullish"
            confidence = 0.62
        elif cluster_sell and buy_count == 0:
            signal = "caution"
            confidence = 0.68
            red_flags.append(
                f"Insider cluster selling: {len(sellers)} insider(s) executed {sell_count} sale(s) with 0 open-market purchases."
            )
        elif sell_count > buy_count * 2 and net_shares < 0:
            signal = "caution"
            confidence = 0.55
        else:
            signal = "neutral"
            confidence = 0.5

        key_points.append(
            f"SEC CIK: {cik or 'unresolved'}; scanned {len(insider_tx)} insider filing row(s) "
            f"(buys={buy_count}, sells={sell_count}, other={other_count})."
        )
        key_points.append(
            f"Net insider shares={net_shares:,.0f}; net insider value=${net_value:,.0f}."
        )
        if cluster_buy:
            key_points.append(f"Cluster buy detected across {len(buyers)} unique insider(s).")
        if cluster_sell:
            key_points.append(f"Cluster sell detected across {len(sellers)} unique insider(s).")

        metrics: Dict[str, Any] = {
            "cik": cik,
            "total_transactions": len(insider_tx),
            "buy_count": buy_count,
            "sell_count": sell_count,
            "other_transaction_count": other_count,
            "unique_buyers": len(buyers),
            "unique_sellers": len(sellers),
            "buy_shares": round(buy_shares, 2),
            "sell_shares": round(sell_shares, 2),
            "net_insider_shares": net_shares,
            "buy_value": round(buy_value, 2),
            "sell_value": round(sell_value, 2),
            "net_insider_value": net_value,
            "cluster_buy_flag": cluster_buy,
            "cluster_sell_flag": cluster_sell,
        }

        l_id = _record_derived(
            self.ledger,
            tool="market_intelligence.insider_activity_analyst",
            inputs={"ticker": sym, "cik": cik, "row_count": len(insider_tx)},
            output={
                "buy_count": buy_count,
                "sell_count": sell_count,
                "net_insider_shares": net_shares,
                "net_insider_value": net_value,
                "cluster_buy_flag": cluster_buy,
                "cluster_sell_flag": cluster_sell,
            },
            source="yfinance insider_transactions + SEC CIK",
            ticker=sym,
            source_tag="INSIDER_FORM4",
            notes=f"Insider trades for {sym}: {buy_count} buys / {sell_count} sells",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"{sym} insider filings ({len(insider_tx)} rows, CIK {cik or 'n/a'}): "
            f"{buy_count} buy(s) vs. {sell_count} sell(s), net shares={net_shares:,.0f}, net value=${net_value:,.0f}."
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status="ok" if directional_total > 0 else "partial",
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=_dedupe_strings(red_flags),
            sources=_dedupe_strings(sources),
            ledger_ids=_dedupe_strings(ledger_ids),
            reused_modules=list(self.reused_modules),
            warnings=_dedupe_strings(warnings),
        )


class FundHoldingsResearchAnalyst:
    """
    Specialist 4C: Owns `institutional_fund_holdings`.
    Uses ONLY `institutional_holders`, `mutualfund_holders`, and `major_holders`.
    """

    agent_id = "fund_holdings_research_analyst"
    agent_name = "Fund Holdings Research Analyst"
    division = "market_activity"
    reused_modules = [
        "tools.sec_cik.resolve_cik",
        "data.sentiment_ingest",
        "yfinance",
    ]
    owned_inputs = ["institutional_fund_holdings"]
    excluded_scope = [
        "insider_form4_trades",
        "short_interest_activist_reports",
        "financial_statements_valuation",
    ]

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger

    def analyze(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        warnings: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        cik = self.source_hub.get_sec_cik(sym)
        if cik:
            sources.append("tools.sec_cik.resolve_cik")
        filing_links = self.source_hub.get_sec_filing_links(sym)
        if filing_links:
            sources.extend(
                [
                    filing_links["edgar_browse_13f"],
                    filing_links["submissions"],
                ]
            )

        data = self.source_hub.get_ownership_and_short_data(sym) or {}
        if data.get("ledger_id"):
            ledger_ids.append(str(data["ledger_id"]))

        inst_holders = data.get("institutional_holders") if isinstance(data.get("institutional_holders"), list) else []
        mf_holders = data.get("mutualfund_holders") if isinstance(data.get("mutualfund_holders"), list) else []
        major_holders = data.get("major_holders") if isinstance(data.get("major_holders"), list) else []

        if not (inst_holders or mf_holders or major_holders):
            warnings.append(
                f"Institutional/fund holdings data unavailable for {sym} ({data.get('reason') or 'empty_holders'})."
            )
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No institutional or mutual-fund holdings records available for {sym}.",
                metrics={
                    "cik": cik,
                    "institutional_ownership_pct": None,
                    "top_10_institutional_pct": None,
                    "sponsorship_breadth": "UNKNOWN",
                },
                sources=_dedupe_strings(sources),
                ledger_ids=ledger_ids,
                reused_modules=list(self.reused_modules),
                warnings=warnings,
            )

        sources.append("yfinance.Ticker.institutional_holders+major_holders")

        # Parse institutional ownership % and count from major_holders ONLY
        inst_pct_held: Optional[float] = None
        inst_float_pct_held: Optional[float] = None
        inst_count_reported: Optional[int] = None

        for row in major_holders:
            if not isinstance(row, dict):
                continue
            label = str(
                _lookup_field(row, ("breakdown", "index", "1", "metric", "name")) or ""
            ).lower()
            val = _lookup_field(row, ("value", "0", "pct"))
            if "institutionscount" in label or "number of institutions" in label:
                fv = _safe_float(val)
                if fv is not None:
                    inst_count_reported = int(round(fv))
            elif "institutionsfloatpercentheld" in label or "float held by institutions" in label:
                inst_float_pct_held = _normalize_pct(val)
            elif "institutionspercentheld" in label or "shares held by all institution" in label or "institution" in label:
                if inst_pct_held is None:
                    inst_pct_held = _normalize_pct(val)

        # Compute top-10 concentration from institutional_holders / mutualfund_holders
        def _extract_holder_pcts(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[float]]:
            parsed: List[Dict[str, Any]] = []
            for row in rows[:10]:
                if not isinstance(row, dict):
                    continue
                holder_name = str(_lookup_field(row, ("holder", "name", "institution")) or "Unknown")
                pct = _normalize_pct(_lookup_field(row, ("pctheld", "% out", "pct held", "percent")))
                shares = _safe_float(_lookup_field(row, ("shares",)))
                parsed.append({"holder": holder_name, "pct_held": pct, "shares": shares})
            pct_vals = [p["pct_held"] for p in parsed if p["pct_held"] is not None]
            total_top10 = round(sum(pct_vals), 2) if pct_vals else None
            return parsed, total_top10

        top_inst_list, top_10_inst_pct = _extract_holder_pcts(inst_holders)
        _, top_10_mf_pct = _extract_holder_pcts(mf_holders)

        # Sponsorship breadth classification
        if (inst_count_reported is not None and inst_count_reported >= 500) or (inst_pct_held is not None and inst_pct_held >= 60.0):
            breadth = "HIGH"
        elif (inst_count_reported is not None and inst_count_reported >= 100) or (inst_pct_held is not None and inst_pct_held >= 30.0) or len(inst_holders) >= 10:
            breadth = "MODERATE"
        elif inst_pct_held is not None or len(inst_holders) > 0:
            breadth = "LOW"
        else:
            breadth = "UNKNOWN"

        signal: SignalDirection = "neutral"
        if breadth == "HIGH":
            signal = "bullish"
        elif inst_pct_held is not None and inst_pct_held < 15.0:
            signal = "caution"
            red_flags.append(f"Low institutional sponsorship: only {inst_pct_held:.1f}% held by institutions.")

        if top_10_inst_pct is not None and top_10_inst_pct >= 65.0:
            red_flags.append(
                f"Elevated top-10 institutional concentration ({top_10_inst_pct:.1f}% of shares); heightened crowding/redemption risk."
            )
            if signal == "bullish":
                signal = "neutral"

        if inst_pct_held is not None:
            key_points.append(f"Institutional ownership: {inst_pct_held:.2f}% of shares.")
        if inst_count_reported is not None:
            key_points.append(f"Reported institutional holder count: {inst_count_reported}.")
        if top_10_inst_pct is not None:
            key_points.append(f"Top-10 institutional holder concentration: {top_10_inst_pct:.2f}%.")
        if top_10_mf_pct is not None:
            key_points.append(f"Top-10 mutual-fund holder concentration: {top_10_mf_pct:.2f}%.")
        key_points.append(f"Sponsorship breadth: {breadth} (inst rows={len(inst_holders)}, MF rows={len(mf_holders)}).")

        has_core = inst_pct_held is not None or top_10_inst_pct is not None
        status: FindingStatus = "ok" if has_core and bool(inst_holders) else "partial"
        confidence = round(0.75 if status == "ok" else 0.45, 2)

        metrics: Dict[str, Any] = {
            "cik": cik,
            "institutional_ownership_pct": inst_pct_held,
            "institutional_float_ownership_pct": inst_float_pct_held,
            "institutional_count_reported": inst_count_reported,
            "institutional_holder_rows": len(inst_holders),
            "mutual_fund_holder_rows": len(mf_holders),
            "top_10_institutional_pct": top_10_inst_pct,
            "top_10_mutual_fund_pct": top_10_mf_pct,
            "top_institutional_holders": top_inst_list[:5],
            "sponsorship_breadth": breadth,
        }

        l_id = _record_derived(
            self.ledger,
            tool="market_intelligence.fund_holdings_research_analyst",
            inputs={"ticker": sym, "inst_rows": len(inst_holders), "mf_rows": len(mf_holders)},
            output={
                "institutional_ownership_pct": inst_pct_held,
                "top_10_institutional_pct": top_10_inst_pct,
                "sponsorship_breadth": breadth,
            },
            source="yfinance institutional/mutualfund/major holders",
            ticker=sym,
            source_tag="FUND_HOLDINGS",
            notes=f"Institutional sponsorship={breadth}, top-10={top_10_inst_pct}% for {sym}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"{sym} sponsorship breadth is {breadth}"
            + (f" ({inst_pct_held:.1f}% institutional)" if inst_pct_held is not None else "")
            + (f"; top-10 institutional concentration={top_10_inst_pct:.1f}%." if top_10_inst_pct is not None else ".")
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=_dedupe_strings(red_flags),
            sources=_dedupe_strings(sources),
            ledger_ids=_dedupe_strings(ledger_ids),
            reused_modules=list(self.reused_modules),
            warnings=_dedupe_strings(warnings),
        )


class ShortSellerResearchAnalyst:
    """
    Specialist 4D: Owns `short_interest_activist_reports`.
    Uses ONLY the `short_interest` slice of ownership data + scans Agent Reach /
    news strictly for activist short-report and short-squeeze keywords.
    """

    agent_id = "short_seller_research_analyst"
    agent_name = "Short-Seller Research Analyst"
    division = "market_activity"
    reused_modules = [
        "agents.conviction_pipeline",
        "tools.agent_reach_client",
        "yfinance",
    ]
    owned_inputs = ["short_interest_activist_reports"]
    excluded_scope = [
        "insider_form4_trades",
        "institutional_fund_holdings",
        "dual_lens_sentiment_scoring",
    ]

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger

    def analyze(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> SpecialistFinding:
        sym = _clean_ticker(ticker)
        warnings: List[str] = []
        key_points: List[str] = []
        red_flags: List[str] = []
        sources: List[str] = []
        ledger_ids: List[str] = []

        # 1. Strictly short_interest slice ONLY
        data = self.source_hub.get_ownership_and_short_data(sym) or {}
        if data.get("ledger_id"):
            ledger_ids.append(str(data["ledger_id"]))
        si = data.get("short_interest") if isinstance(data.get("short_interest"), dict) else {}

        shares_short = _safe_float(si.get("shares_short"))
        shares_short_prior = _safe_float(si.get("shares_short_prior_month"))
        float_shares = _safe_float(si.get("float_shares"))
        short_ratio = _safe_float(si.get("short_ratio"))
        raw_short_pct = si.get("short_percent_of_float")
        short_pct_float: Optional[float] = None
        if raw_short_pct is not None:
            short_pct_float = _normalize_pct(raw_short_pct)
            # Disambiguate rare >100% fractional short interest using shares_short/float_shares if available
            if shares_short is not None and float_shares and float_shares > 0:
                computed = (shares_short / float_shares) * 100.0
                if abs(computed - (short_pct_float or 0.0)) > 25.0:
                    short_pct_float = round(computed, 2)
        elif shares_short is not None and float_shares and float_shares > 0:
            short_pct_float = round((shares_short / float_shares) * 100.0, 2)

        has_short_metrics = any(v is not None for v in (shares_short, short_pct_float, short_ratio))
        if has_short_metrics:
            sources.append("yfinance.Ticker.info(short_interest)")
        else:
            warnings.append(f"Short-interest metrics unavailable for {sym} ({data.get('reason') or 'missing'}).")

        short_mom_pct: Optional[float] = None
        if shares_short is not None and shares_short_prior is not None and shares_short_prior > 0:
            short_mom_pct = round(((shares_short - shares_short_prior) / shares_short_prior) * 100.0, 2)

        # 2. Scan Agent Reach & news strictly for activist short-report / squeeze keywords
        reach = self.source_hub.get_agent_reach_intel(sym) or {}
        news = self.source_hub.get_news_articles(sym) or {}
        if reach.get("ledger_id"):
            ledger_ids.append(str(reach["ledger_id"]))
        if news.get("ledger_id"):
            ledger_ids.append(str(news["ledger_id"]))

        candidate_texts: List[Tuple[str, str]] = []
        if reach.get("available"):
            sources.append("tools.agent_reach_client.AgentReachClient")
            for title in reach.get("reach_titles") or []:
                candidate_texts.append(("agent_reach", str(title)))
        else:
            warnings.append(f"Agent Reach intel unavailable for {sym} ({reach.get('reason') or 'missing'}).")

        if news.get("available"):
            sources.append("tools.google_news_scraper")
            for headline in news.get("headlines") or []:
                if isinstance(headline, dict):
                    candidate_texts.append(("news", str(headline.get("title") or headline.get("headline") or "")))
                else:
                    candidate_texts.append(("news", str(headline)))
        else:
            warnings.append(f"Ticker news unavailable for short-report scan on {sym} ({news.get('reason') or 'missing'}).")

        activist_hits: List[Dict[str, Any]] = []
        for origin, text in candidate_texts:
            low = text.lower()
            matched = [kw for kw in _SHORT_REPORT_KEYWORDS if kw in low]
            if matched:
                activist_hits.append({"source": origin, "text": text[:200], "keywords": matched[:6]})

        has_any_data = bool(has_short_metrics or reach.get("available") or news.get("available"))
        if not has_any_data:
            return SpecialistFinding(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                division=self.division,
                status="data_unavailable",
                signal="unknown",
                confidence=0.0,
                summary=f"No short-interest, Agent Reach, or news data available for short-seller review of {sym}.",
                metrics={
                    "short_percent_of_float": None,
                    "days_to_cover": None,
                    "shares_short": None,
                    "squeeze_risk": "UNKNOWN",
                    "activist_short_hits": 0,
                },
                ledger_ids=_dedupe_strings(ledger_ids),
                reused_modules=list(self.reused_modules),
                warnings=_dedupe_strings(warnings),
            )

        # Classify squeeze / activist risk
        squeeze_risk = "UNKNOWN"
        signal: SignalDirection = "neutral"
        if short_pct_float is not None or short_ratio is not None:
            si_val = short_pct_float or 0.0
            dtc_val = short_ratio or 0.0
            if si_val >= 20.0 or (si_val >= 12.0 and dtc_val >= 5.0):
                squeeze_risk = "HIGH"
                signal = "caution"
                red_flags.append(
                    f"High short-squeeze/crowding risk: short % of float={si_val:.2f}%, days-to-cover={dtc_val:.2f}."
                )
            elif si_val >= 10.0 or dtc_val >= 4.0:
                squeeze_risk = "ELEVATED"
                signal = "caution"
            elif si_val >= 5.0:
                squeeze_risk = "MODERATE"
            else:
                squeeze_risk = "LOW"

        if activist_hits:
            red_flags.append(
                f"Detected {len(activist_hits)} short-report / short-squeeze mention(s) across Agent Reach and news feeds."
            )
            signal = "bearish" if any("short report" in h["keywords"] or "activist short" in h["keywords"] for h in activist_hits) else "caution"

        if short_pct_float is not None:
            key_points.append(f"Short interest % of float: {short_pct_float:.2f}%.")
        if short_ratio is not None:
            key_points.append(f"Days-to-cover (short ratio): {short_ratio:.2f}.")
        if short_mom_pct is not None:
            key_points.append(f"Shares short MoM change: {short_mom_pct:+.2f}%.")
        key_points.append(f"Squeeze risk={squeeze_risk}; activist/short-report hits={len(activist_hits)}.")

        status: FindingStatus = "ok" if (has_short_metrics and (reach.get("available") or news.get("available"))) else "partial"
        confidence = round(0.8 if status == "ok" else (0.55 if has_short_metrics else 0.35), 2)

        metrics: Dict[str, Any] = {
            "short_percent_of_float": short_pct_float,
            "days_to_cover": round(short_ratio, 2) if short_ratio is not None else None,
            "shares_short": shares_short,
            "shares_short_prior_month": shares_short_prior,
            "shares_short_mom_change_pct": short_mom_pct,
            "squeeze_risk": squeeze_risk,
            "activist_short_hits": len(activist_hits),
            "activist_short_mentions": activist_hits[:8],
        }

        l_id = _record_derived(
            self.ledger,
            tool="market_intelligence.short_seller_research_analyst",
            inputs={"ticker": sym, "texts_scanned": len(candidate_texts)},
            output={
                "short_percent_of_float": short_pct_float,
                "days_to_cover": metrics["days_to_cover"],
                "squeeze_risk": squeeze_risk,
                "activist_short_hits": len(activist_hits),
            },
            source="yfinance short_interest + Agent Reach/News keyword scan",
            ticker=sym,
            source_tag="SHORT_INTEREST",
            notes=f"Short interest {short_pct_float}% float, DTC={metrics['days_to_cover']}, hits={len(activist_hits)}",
            payload=metrics,
            input_refs=list(ledger_ids) or None,
        )
        if l_id:
            ledger_ids.append(l_id)

        summary = (
            f"{sym} squeeze risk is {squeeze_risk}"
            + (f" ({short_pct_float:.2f}% of float shorted" if short_pct_float is not None else " (short % unavailable")
            + (f", DTC={short_ratio:.2f})" if short_ratio is not None else ")")
            + f"; {len(activist_hits)} short-report/squeeze mention(s)."
        )

        return SpecialistFinding(
            agent_id=self.agent_id,
            agent_name=self.agent_name,
            division=self.division,
            status=status,
            signal=signal,
            confidence=confidence,
            summary=summary,
            metrics=metrics,
            key_points=key_points,
            red_flags=_dedupe_strings(red_flags),
            sources=_dedupe_strings(sources),
            ledger_ids=_dedupe_strings(ledger_ids),
            reused_modules=list(self.reused_modules),
            warnings=_dedupe_strings(warnings),
        )


class HeadOfMarketActivityOwnershipResearch:
    """
    Division 4 Lead: Synthesizes all 4 market-activity & ownership specialists.
    """

    agent_id = "market_activity_ownership_lead"
    lead_id = "market_activity_ownership_lead"
    lead_name = "Head of Market Activity & Ownership Research"
    division_id = "market_activity_ownership"

    def __init__(
        self,
        source_hub: MarketIntelligenceSourceHub,
        ledger: Optional[ProvenanceLedger] = None,
    ) -> None:
        self.source_hub = source_hub
        self.ledger = ledger
        self.specialists = [
            MarketVolumeIntelligenceAnalyst(source_hub, ledger=ledger),
            InsiderActivityAnalyst(source_hub, ledger=ledger),
            FundHoldingsResearchAnalyst(source_hub, ledger=ledger),
            ShortSellerResearchAnalyst(source_hub, ledger=ledger),
        ]

    def run(self, ticker: str, context: Optional[Dict[str, Any]] = None) -> DivisionDossier:
        sym = _clean_ticker(ticker)
        findings: List[SpecialistFinding] = [sp.analyze(sym, context=context) for sp in self.specialists]

        statuses = [f.status for f in findings]
        available_findings = [f for f in findings if f.status != "data_unavailable"]

        if not available_findings:
            status: FindingStatus = "data_unavailable"
            score = 50.0
            confidence = 0.0
        else:
            status = "ok" if all(s == "ok" for s in statuses) else "partial"
            weighted_sum = 0.0
            weight_total = 0.0
            for f in available_findings:
                w = max(0.1, float(f.confidence))
                weighted_sum += signal_to_score(f.signal, f.confidence) * w
                weight_total += w
            score = round(weighted_sum / weight_total, 2) if weight_total > 0 else 50.0
            confidence = round(sum(f.confidence for f in available_findings) / len(findings), 2)

        red_flags = _dedupe_strings([rf for f in findings for rf in f.red_flags])
        key_points = _dedupe_strings([kp for f in findings for kp in f.key_points])
        ledger_ids = _dedupe_strings([lid for f in findings for lid in f.ledger_ids])
        warnings = _dedupe_strings([w for f in findings for w in f.warnings])
        signal = _aggregate_signal(score, len(available_findings) == 0, bool(red_flags))

        synth_id = _record_derived(
            self.ledger,
            tool="market_intelligence.market_activity_ownership_lead",
            inputs={"ticker": sym},
            output={
                "status": status,
                "signal": signal,
                "score": score,
                "confidence": confidence,
                "available_specialists": len(available_findings),
            },
            source="Division 4 Market Activity & Ownership Synthesis",
            ticker=sym,
            source_tag="MARKET_ACTIVITY",
            notes=f"Market Activity & Ownership division synthesis for {sym}",
            payload={
                "division_id": self.division_id,
                "ticker": sym,
                "status": status,
                "signal": signal,
                "score": score,
                "confidence": confidence,
                "specialists": {
                    f.agent_id: {"status": f.status, "signal": f.signal, "metrics": f.metrics}
                    for f in findings
                },
            },
            input_refs=list(ledger_ids) or None,
        )
        if synth_id:
            ledger_ids.append(synth_id)

        summary = (
            f"Division 4 ({self.lead_name}) for {sym}: status={status}, signal={signal}, "
            f"score={score:.1f}/100 across {len(available_findings)}/{len(findings)} active specialist(s)."
        )

        return DivisionDossier(
            division_id=self.division_id,
            lead_id=self.lead_id,
            lead_name=self.lead_name,
            ticker=sym,
            status=status,
            signal=signal,
            score=score,
            confidence=confidence,
            summary=summary,
            specialist_findings=findings,
            key_points=key_points,
            red_flags=red_flags,
            ledger_ids=ledger_ids,
            warnings=warnings,
        )
