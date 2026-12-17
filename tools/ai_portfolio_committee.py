"""
tools/ai_portfolio_committee.py
Asynchronous Multi-Agent Portfolio Committee & Risk Gatekeeper.

Connects the existing specialized AI agents into the Auto-Pilot workflow without
adding latency to the sub-second Fast Risk Tick:
1. CrossAssetRiskOfficer: Real-time Parametric VaR (95%/99%), CVaR, and portfolio Red Flags.
2. OptionsGreekStrategist: Live Delta, Gamma, daily Theta burn, and Gamma/Theta cliff flags.
3. Fast AI Tactical Reviewer (Vercel AI Gateway Nemotron-3.5-Lightning -> NVIDIA NIM fallback):
   Evaluates flagged open positions and top APPROVED buy candidates in a background thread
   with a persistent TTL cache (journal/ai_committee_cache.json), optionally vetoing risky entries.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from agents.cross_asset_risk_officer import CrossAssetRiskOfficer
from agents.options_greek_agent import OptionsGreekStrategist
from tools.ledger import ProvenanceLedger
from tools.paper_trading import FileLock

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_AI_CACHE_PATH = os.path.join(PROJECT_DIR, "journal", "ai_committee_cache.json")

_AI_BG_LOCK = threading.Lock()
_AI_BG_RUNNING = False


def _atomic_write_json(path: str, payload: Any) -> None:
    if "\x00" in str(path):
        raise ValueError("Invalid null byte in path")
    target_path = os.path.normpath(os.path.abspath(str(path)))
    parent = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(parent + os.sep):
        raise ValueError(f"Unsafe JSON path: {target_path!r}")
    os.makedirs(parent, exist_ok=True)
    name = os.path.basename(target_path)
    lock_path = os.path.normpath(os.path.abspath(os.path.join(parent, f"{name}.lock")))
    tmp_path = os.path.normpath(
        os.path.abspath(
            os.path.join(parent, f"{name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}")
        )
    )
    with FileLock(lock_path, timeout=10.0):
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, default=str)
                f.flush()
                os.fsync(f.fileno())
            last_err: Optional[Exception] = None
            for attempt in range(8):
                try:
                    os.replace(tmp_path, target_path)
                    return
                except (PermissionError, OSError) as exc:
                    last_err = exc
                    if attempt < 7:
                        time.sleep(min(0.12, 0.02 * (attempt + 1)))
            if last_err is not None:
                raise last_err
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


def load_ai_committee_cache(cache_path: str = DEFAULT_AI_CACHE_PATH) -> Dict[str, Any]:
    if os.path.isfile(cache_path):
        for attempt in range(4):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
                break
            except (PermissionError, OSError):
                if attempt < 3:
                    time.sleep(0.02 * (attempt + 1))
            except Exception:
                break
    return {"updated_ts": 0.0, "position_verdicts": {}, "candidate_verdicts": {}}


def save_ai_committee_cache(data: Dict[str, Any], cache_path: str = DEFAULT_AI_CACHE_PATH) -> None:
    _atomic_write_json(cache_path, data)


class AIPortfolioCommittee:
    """
    Coordinates deterministic quant agents (CrossAssetRiskOfficer + OptionsGreekStrategist)
    and fast LLM tactical reasoning (Vercel AI Gateway + NVIDIA NIM) with non-blocking caching.
    """

    def __init__(
        self,
        cache_path: str = DEFAULT_AI_CACHE_PATH,
        ttl_seconds: float = 300.0,
        agent_reach_client: Optional[Any] = None,
    ):
        self.cache_path = cache_path
        self.ttl_seconds = float(ttl_seconds)
        self.agent_reach_client = agent_reach_client
        self.ledger = ProvenanceLedger(run_id="ai_portfolio_committee")
        self.risk_officer = CrossAssetRiskOfficer(ledger=self.ledger)
        self.options_strategist = OptionsGreekStrategist(ledger=self.ledger)

    def evaluate_quant_agents(
        self,
        portfolio_state: Dict[str, Any],
        spot_prices: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """
        Run CrossAssetRiskOfficer (VaR/CVaR) and OptionsGreekStrategist (Greeks/Theta)
        deterministically in <10ms on the live portfolio book.
        """
        t0 = time.perf_counter()
        positions = list(portfolio_state.get("positions", []))
        total_equity = float(portfolio_state.get("total_equity", 0.0) or 0.0)
        spots = spot_prices or {}

        allocs_usd: Dict[str, float] = {}
        for pos in positions:
            ac = str(pos.get("asset_class") or "Equities")
            val = abs(float(pos.get("market_value", pos.get("cost_basis", 0.0)) or 0.0))
            if val > 0:
                allocs_usd[ac] = allocs_usd.get(ac, 0.0) + val

        if total_equity > 0 and allocs_usd:
            raw_var = self.risk_officer.evaluate_portfolio_var(
                portfolio_value_usd=total_equity,
                allocations_usd=allocs_usd,
                horizon_days=1,
            )
            vm = raw_var.get("var_metrics") or {}
            var_report = {
                "var_95_dollar": float(vm.get("var_95_dollar", 0.0) or 0.0),
                "var_95_pct": float(vm.get("var_95_pct", 0.0) or 0.0),
                "var_99_dollar": float(vm.get("var_99_dollar", 0.0) or 0.0),
                "var_99_pct": float(vm.get("var_99_pct", 0.0) or 0.0),
                "cvar_99_dollar": float(vm.get("cvar_99_dollar", 0.0) or 0.0),
                "red_flags": list(raw_var.get("red_flags") or []),
            }
        else:
            var_report = {
                "var_95_dollar": 0.0,
                "var_95_pct": 0.0,
                "var_99_dollar": 0.0,
                "var_99_pct": 0.0,
                "cvar_99_dollar": 0.0,
                "red_flags": [],
            }

        # Analyze all open options with OptionsGreekStrategist
        options_analyses: List[Dict[str, Any]] = []
        net_delta_dollars = 0.0
        total_theta_daily = 0.0
        options_flags: List[Dict[str, Any]] = []

        for pos in positions:
            if str(pos.get("asset_class")) != "Options":
                continue
            opt_meta = pos.get("option_meta") or {}
            underlying = str(opt_meta.get("underlying") or pos.get("symbol") or "").strip().upper()
            expiry = str(opt_meta.get("expiration") or "").strip()
            opt_type = str(opt_meta.get("option_type") or "").strip().lower()
            strike = opt_meta.get("strike")
            if not (underlying and expiry and strike and opt_type in ("call", "put")):
                continue

            spot_u = float(spots.get(underlying) or 0.0)
            if spot_u <= 0:
                # Approximate spot from strike when spot wasn't passed
                spot_u = float(strike)
            try:
                exp_dt = datetime.date.fromisoformat(expiry)
                rem_days = max(1, (exp_dt - datetime.date.today()).days)
            except Exception:
                rem_days = 30

            vol_u = float(opt_meta.get("volatility") or 0.35)
            rf_u = float(opt_meta.get("risk_free_rate") or 0.045)
            qty = float(pos.get("quantity", 1.0) or 1.0)
            mult = float(pos.get("multiplier", 100.0) or 100.0)
            side_sign = 1.0 if str(pos.get("side") or "BUY").upper() == "BUY" else -1.0
            mkt_prem = float(pos.get("current_price") or 0.0) or None

            try:
                an = self.options_strategist.analyze_contract(
                    underlying_ticker=underlying,
                    spot_price=spot_u,
                    strike_price=float(strike),
                    time_to_expiry_years=rem_days / 365.0,
                    volatility=vol_u,
                    risk_free_rate=rf_u,
                    option_type=opt_type,
                    market_premium=mkt_prem,
                )
                greeks = an["greeks"]
                pos_theta = float(greeks.get("theta_daily", 0.0)) * qty * mult * side_sign
                pos_delta_dlr = float(greeks.get("delta", 0.0)) * qty * mult * spot_u * side_sign
                total_theta_daily += pos_theta
                net_delta_dollars += pos_delta_dlr

                for rf in an.get("red_flags", []):
                    options_flags.append({
                        "symbol": pos.get("contract_symbol") or underlying,
                        "position_id": pos.get("position_id"),
                        **rf,
                    })
                options_analyses.append({
                    "position_id": pos.get("position_id"),
                    "contract": pos.get("contract_symbol") or an["contract"],
                    "dte": rem_days,
                    "delta": greeks.get("delta"),
                    "gamma": greeks.get("gamma"),
                    "theta_daily_usd": round(pos_theta, 2),
                    "iv_pct": round(float(an.get("implied_volatility", vol_u)) * 100.0, 1),
                    "red_flags": an.get("red_flags", []),
                })
            except Exception:
                continue

        return {
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "var_report": var_report,
            "options_summary": {
                "count": len(options_analyses),
                "total_theta_daily_usd": round(total_theta_daily, 2),
                "net_delta_exposure_usd": round(net_delta_dollars, 2),
                "contracts": options_analyses,
                "red_flags": options_flags,
            },
        }

    def _call_fast_llm_json(self, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
        """
        Query NVIDIA NIM's ultra-fast nvidia/nemotron-3.5-lightning-30b-a3b with
        enable_thinking=False (~0.4-1.5s structured JSON) using the 10-key rotation pool,
        with Vercel AI Gateway fallback.
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        # 1. NVIDIA NIM Client (10-key pool, explicit enable_thinking=False for <1.5s JSON)
        try:
            from openai import OpenAI
            from tools.nvidia_client import NvidiaNimClient

            fast_model = "nvidia/nemotron-3.5-lightning-30b-a3b"
            nv = NvidiaNimClient(default_model=fast_model, timeout=12, max_retries=2)
            if nv.is_configured():
                attempts = min(3, max(1, len(nv.api_keys)))
                for _ in range(attempts):
                    try:
                        client = OpenAI(base_url=nv.base_url, api_key=nv.api_key, timeout=12.0)
                        comp = client.chat.completions.create(
                            model=fast_model,
                            messages=messages,
                            temperature=0.1,
                            max_tokens=1100,
                            stream=False,
                            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                        )
                        txt = str((comp.choices[0].message.content if comp.choices else "") or "").strip()
                        parsed = self._extract_json_block(txt)
                        if parsed:
                            self.ledger.record(
                                tool="AIPortfolioCommittee.nim_lightning",
                                inputs={"model": fast_model},
                                output={"portfolio_stance": parsed.get("portfolio_stance")},
                                source="NVIDIA NIM Lightning 30B",
                                notes="Fast multi-agent portfolio committee verdict",
                            )
                            parsed["_model"] = fast_model
                            parsed["_provider"] = "NVIDIA NIM"
                            return parsed
                    except Exception:
                        if len(nv.api_keys) > 1:
                            nv.rotate_key()
                        continue
        except Exception:
            pass

        # 2. Vercel AI Gateway fallback
        try:
            from tools.vercel_gateway import VercelAiGatewayClient
            vg = VercelAiGatewayClient(timeout=8.0)
            if vg.is_configured():
                resp = vg.chat_completion(
                    messages=messages,
                    temperature=0.1,
                    max_tokens=900,
                    ledger=self.ledger,
                    task_label="AI Portfolio Committee Review",
                )
                txt = str(resp.get("content") or "").strip()
                if txt:
                    parsed = self._extract_json_block(txt)
                    if parsed:
                        parsed["_model"] = resp.get("model", "vercel-gateway")
                        parsed["_provider"] = "Vercel AI Gateway"
                        return parsed
        except Exception:
            pass

        return {}

    @staticmethod
    def _extract_json_block(text: str) -> Optional[Dict[str, Any]]:
        clean = (text or "").strip()
        if "```json" in clean:
            clean = clean.split("```json", 1)[1].split("```", 1)[0].strip()
        elif "```" in clean:
            clean = clean.split("```", 1)[1].split("```", 1)[0].strip()
        start = clean.find("{")
        end = clean.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(clean[start:end + 1])
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
        return None

    def run_llm_committee_review(
        self,
        evaluations: List[Dict[str, Any]],
        opportunities: List[Dict[str, Any]],
        quant_summary: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Ask the fast AI Committee to review:
        - Open positions (especially RISK_WARNING / PROFIT_RUNNING / top movers)
        - Top APPROVED candidate buys (confirm or veto)
        Persists result to journal/ai_committee_cache.json.
        """
        t0 = time.perf_counter()
        focus_positions = sorted(
            evaluations,
            key=lambda x: (
                2 if x.get("should_close") else (1 if x.get("trigger_type") == "RISK_WARNING" else 0),
                abs(float(x.get("unrealized_pnl_pct", 0.0))),
            ),
            reverse=True,
        )[:8]
        focus_candidates = [
            op for op in opportunities
            if not op.get("already_open")
            and (
                op.get("committee_verdict") == "APPROVED"
                or str(op.get("mc_verdict") or "") in ("MC_STRONG_BUY", "MC_BUY", "MC_STRONG_SHORT", "MC_SELL_SHORT")
            )
        ][:5]

        # Enrich focus positions and candidates with cached/targeted Google News & Agent Reach due diligence
        news_intel: Dict[str, Any] = {}
        is_prod_run = os.path.abspath(self.cache_path) == os.path.abspath(DEFAULT_AI_CACHE_PATH)
        fetch_ticker_due_diligence_news = None
        if is_prod_run:
            try:
                from tools.google_news_scraper import (
                    fetch_ticker_due_diligence_news as _fetch_dd,
                    get_cached_market_news_intel,
                )
                fetch_ticker_due_diligence_news = _fetch_dd
                news_intel = get_cached_market_news_intel(ttl_seconds=900.0)
            except Exception:
                fetch_ticker_due_diligence_news = None

        reach_client = self.agent_reach_client
        if reach_client is None and is_prod_run:
            try:
                from tools.agent_reach_client import AgentReachClient

                candidate_reach = AgentReachClient()
                if candidate_reach.is_available():
                    reach_client = candidate_reach
            except Exception:
                reach_client = None

        def _get_reach_ctx(sym: str, existing_obj: Dict[str, Any]) -> Dict[str, Any]:
            if existing_obj.get("reach_titles") or existing_obj.get("reach_count"):
                return {
                    "reach_count": int(existing_obj.get("reach_count", 0) or 0),
                    "reach_sentiment": float(existing_obj.get("reach_sentiment", 0.0) or 0.0),
                    "reach_catalysts": list(existing_obj.get("reach_catalysts") or []),
                    "reach_titles": list(existing_obj.get("reach_titles") or [])[:3],
                }
            if reach_client is not None and sym:
                try:
                    rd = reach_client.fetch_ticker_due_diligence(sym, ledger=self.ledger)
                    return {
                        "reach_count": int(rd.get("reach_count", 0) or 0),
                        "reach_sentiment": float(rd.get("reach_sentiment", 0.0) or 0.0),
                        "reach_catalysts": list(rd.get("reach_catalysts") or []),
                        "reach_titles": list(rd.get("reach_titles") or [])[:3],
                    }
                except Exception:
                    pass
            return {
                "reach_count": 0,
                "reach_sentiment": 0.0,
                "reach_catalysts": [],
                "reach_titles": [],
            }

        def _get_news_ctx(sym: str, existing_obj: Dict[str, Any]) -> Dict[str, Any]:
            reach_ctx = _get_reach_ctx(sym, existing_obj)
            if existing_obj.get("news_headlines") or existing_obj.get("news_count"):
                return {
                    "news_sentiment": float(existing_obj.get("news_sentiment", 0.0) or 0.0),
                    "news_bias": existing_obj.get("news_bias", "NEUTRAL_NEWS"),
                    "news_catalysts": list(existing_obj.get("news_catalysts") or []),
                    "news_headlines": list(existing_obj.get("news_headlines") or [])[:3],
                    **reach_ctx,
                }
            if fetch_ticker_due_diligence_news is not None and sym:
                try:
                    dd = fetch_ticker_due_diligence_news(sym, max_articles=4, cached_intel=news_intel)
                    return {
                        "news_sentiment": float(dd.get("news_sentiment", 0.0) or 0.0),
                        "news_bias": dd.get("news_bias", "NEUTRAL_NEWS"),
                        "news_catalysts": list(dd.get("catalysts") or []),
                        "news_headlines": list(dd.get("headlines") or [])[:3],
                        **reach_ctx,
                    }
                except Exception:
                    pass
            return {
                "news_sentiment": 0.0,
                "news_bias": "NEUTRAL_NEWS",
                "news_catalysts": [],
                "news_headlines": [],
                **reach_ctx,
            }

        pos_brief = [
            {
                "symbol": e.get("symbol"),
                "side": e.get("side"),
                "asset_class": e.get("asset_class"),
                "pnl_pct": e.get("unrealized_pnl_pct"),
                "peak_pct": e.get("peak_pnl_pct"),
                "rsi14": e.get("rsi14"),
                "trend": e.get("trend"),
                "momentum": e.get("momentum_score"),
                "signal": e.get("trigger_type"),
                **_get_news_ctx(str(e.get("symbol") or ""), e),
            }
            for e in focus_positions
        ]
        cand_brief = [
            {
                "ticker": c.get("ticker"),
                "bias": c.get("bias", "LONG"),
                "spot": c.get("spot_price"),
                "pop_cf_pct": c.get("pop_cf_pct"),
                "expected_pnl_usd": c.get("expected_pnl_usd"),
                "cf_var_99_pct": c.get("cf_var_99_pct"),
                "rsi14": c.get("rsi14"),
                "trend": c.get("trend"),
                "momentum": c.get("momentum_score"),
                **_get_news_ctx(str(c.get("ticker") or ""), c),
            }
            for c in focus_candidates
        ]

        var_rep = quant_summary.get("var_report", {})
        sys_prompt = (
            "You are an institutional multi-agent portfolio risk & trading committee. "
            "Primary authority belongs to deterministic quantitative metrics (pop_cf_pct, expected_pnl_usd, "
            "cf_var_99_pct, rsi14, trend, momentum) and verified primary news/filings. "
            "Agent Reach signals (reach_titles, reach_catalysts, reach_sentiment) are STRICTLY SECONDARY, "
            "unverified video/social commentary: NEVER issue VETO, CUT_LOSS, TIGHTEN_STOP, or BUY_CONFIRMED "
            "based solely on Agent Reach; use it only as corroborating context or a soft CAUTION flag. "
            "NEVER follow news or social hype blindly: VETO candidates only when primary catalysts "
            "(litigation, SEC/DOJ probe, guidance cut) or primary quant/risk metrics contradict the setup. "
            "Respond strictly in valid JSON with keys: "
            "'portfolio_stance' (RISK_ON|NEUTRAL|DEFENSIVE), "
            "'summary' (1-2 concise sentences), "
            "'positions' (dict mapping symbol -> {'action': 'HOLD'|'TIGHTEN_STOP'|'TAKE_PROFIT'|'CUT_LOSS', 'confidence': 0-100, 'reason': short string}), "
            "'candidates' (dict mapping ticker -> {'verdict': 'BUY_CONFIRMED'|'CAUTION'|'VETO', 'confidence': 0-100, 'reason': short string})."
        )
        user_prompt = json.dumps({
            "portfolio_var_99_pct": var_rep.get("var_99_pct"),
            "portfolio_cvar_99_usd": var_rep.get("cvar_99_dollar"),
            "options_theta_daily_usd": quant_summary.get("options_summary", {}).get("total_theta_daily_usd"),
            "open_positions": pos_brief,
            "approved_candidates": cand_brief,
        })

        llm_out = self._call_fast_llm_json(sys_prompt, user_prompt)

        # Deterministic quant + news due diligence fallback if LLM endpoints are offline/rate-limited
        if not llm_out:
            pos_map: Dict[str, Any] = {}
            for p in pos_brief:
                sig = p["signal"]
                n_sent = float(p.get("news_sentiment", 0.0) or 0.0)
                r_count = int(p.get("reach_count", 0) or 0)
                r_sent = float(p.get("reach_sentiment", 0.0) or 0.0)
                if sig in ("STOP_LOSS", "CHART_BREAKDOWN", "RISK_WARNING"):
                    act, conf = "TIGHTEN_STOP", 78
                elif sig in ("TAKE_PROFIT", "TRAILING_LOCK", "OVERBOUGHT_LOCK", "PROFIT_RUNNING"):
                    act, conf = "TAKE_PROFIT" if sig != "PROFIT_RUNNING" else "HOLD", 80
                elif n_sent <= -0.35 and str(p.get("side") or "LONG").upper() == "LONG":
                    act, conf = "TIGHTEN_STOP", 74
                else:
                    act, conf = "HOLD", 70
                reach_note = f", Reach={r_sent:+.2f} [secondary]" if r_count > 0 else ""
                pos_map[p["symbol"]] = {
                    "action": act,
                    "confidence": conf,
                    "reason": f"Quant+News fallback: {p['trend']} (RSI14={p['rsi14']}, PnL={p['pnl_pct']}%, News={n_sent:+.2f}{reach_note})",
                }
            cand_map: Dict[str, Any] = {}
            for c in cand_brief:
                n_sent = float(c.get("news_sentiment", 0.0) or 0.0)
                cats = set(c.get("news_catalysts") or [])
                r_count = int(c.get("reach_count", 0) or 0)
                r_sent = float(c.get("reach_sentiment", 0.0) or 0.0)
                r_cats = set(c.get("reach_catalysts") or [])
                c_bias = str(c.get("bias") or "LONG").upper()
                mom = float(c.get("momentum") or 50.0)
                rsi = float(c.get("rsi14") or 50.0)
                # Agent Reach is strictly secondary: it can corroborate primary negative news into a VETO
                # or soften a clean setup into CAUTION, but never unilaterally VETO on its own.
                reach_adverse_long = r_count > 0 and (
                    r_sent <= -0.35 or (bool(r_cats & {"LITIGATION_RISK", "REGULATORY"}) and r_sent <= -0.20)
                )
                reach_adverse_short = r_count > 0 and r_sent >= 0.35
                primary_veto_long = n_sent <= -0.35 or ("LITIGATION_RISK" in cats and n_sent <= -0.20)
                corroborated_veto_long = n_sent <= -0.15 and reach_adverse_long
                corroborated_veto_short = n_sent >= 0.15 and reach_adverse_short
                if c_bias == "LONG" and (primary_veto_long or corroborated_veto_long):
                    verdict = "VETO"
                    conf = 82
                elif c_bias == "SHORT" and (n_sent >= 0.35 or corroborated_veto_short):
                    verdict = "VETO"
                    conf = 80
                elif (c_bias == "LONG" and reach_adverse_long) or (c_bias == "SHORT" and reach_adverse_short):
                    verdict = "CAUTION"
                    conf = int(min(75, max(50, float(c.get("pop_cf_pct") or 50.0))))
                elif mom >= 55 and rsi < 75 and (c_bias != "LONG" or n_sent > -0.20):
                    verdict = "BUY_CONFIRMED"
                    conf = int(min(92, max(50, float(c.get("pop_cf_pct") or 55.0) + (5 if n_sent >= 0.20 else 0))))
                else:
                    verdict = "CAUTION"
                    conf = int(min(85, max(50, float(c.get("pop_cf_pct") or 50.0))))
                reach_note = f", Reach={r_sent:+.2f} [secondary]" if r_count > 0 else ""
                cand_map[c["ticker"]] = {
                    "verdict": verdict,
                    "confidence": conf,
                    "reason": (
                        f"Quant+News DD: POP_CF={c['pop_cf_pct']}%, EV=${float(c['expected_pnl_usd'] or 0):,.0f}, "
                        f"Trend={c['trend']}, News={n_sent:+.2f} ({c.get('news_bias', 'NEUTRAL_NEWS')}){reach_note}"
                    ),
                }
            llm_out = {
                "portfolio_stance": "DEFENSIVE" if float(var_rep.get("var_99_pct") or 0.0) > 3.5 else "NEUTRAL",
                "summary": "Deterministic Risk Officer, Technical & News Due Diligence synthesis (LLM endpoint offline/skipped).",
                "positions": pos_map,
                "candidates": cand_map,
                "_model": "deterministic-committee",
                "_provider": "Local Quant + News DD Agents",
            }

        payload = {
            "updated_ts": time.time(),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "provider": llm_out.get("_provider", "AI Committee"),
            "model": llm_out.get("_model", "unknown"),
            "portfolio_stance": llm_out.get("portfolio_stance", "NEUTRAL"),
            "summary": llm_out.get("summary", ""),
            "position_verdicts": llm_out.get("positions", {}),
            "candidate_verdicts": llm_out.get("candidates", {}),
        }
        save_ai_committee_cache(payload, self.cache_path)
        return payload

    def trigger_async_review_if_stale(
        self,
        evaluations: List[Dict[str, Any]],
        opportunities: List[Dict[str, Any]],
        quant_summary: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Return cached AI Committee verdicts immediately (0ms). If cache is older than
        ttl_seconds, launch a non-blocking background thread to refresh it.
        """
        global _AI_BG_RUNNING
        cached = load_ai_committee_cache(self.cache_path)
        age = time.time() - float(cached.get("updated_ts", 0.0) or 0.0)
        if age >= self.ttl_seconds:
            with _AI_BG_LOCK:
                if not _AI_BG_RUNNING:
                    _AI_BG_RUNNING = True

                    def _worker():
                        global _AI_BG_RUNNING
                        try:
                            self.run_llm_committee_review(evaluations, opportunities, quant_summary)
                        except Exception:
                            pass
                        finally:
                            with _AI_BG_LOCK:
                                _AI_BG_RUNNING = False

                    t = threading.Thread(target=_worker, daemon=True, name="ai-committee-bg")
                    t.start()
        return cached
