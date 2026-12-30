"""
agents/meridian_orchestrator.py
Meridian Multi-Asset Master Orchestrator
Central command and multi-agent coordination engine for:
1. Options Greek Strategist
2. Futures & Commodity Desk Agent
3. Fixed Income Macro Agent
4. Crypto & 24/7 Derivatives Agent
5. Cross-Asset Risk Officer

Synthesizes cross-asset research dossiers, enforces risk gatekeeping,
records all analytical facts in the cryptographic provenance ledger,
and compiles institutional investment committee memorandums with full red flags.
"""

import datetime
import os
import tempfile
from dataclasses import asdict
from typing import Dict, Any, List, Optional
import numpy as np
import pandas as pd
import yfinance as yf
from tools.ledger import ProvenanceLedger
from tools.data_layer import DataLayer
from tools.turn_scope import TurnScope
from tools.calc.markowitz_opt import run_markowitz_optimization as _calc_markowitz_optimization
from tools.calc.ma_crossover import run_ma_crossover_backtest as _calc_ma_crossover_backtest
from agents.options_greek_agent import OptionsGreekStrategist
from agents.futures_commodity_agent import FuturesCommodityAgent
from agents.fixed_income_macro_agent import FixedIncomeMacroAgent
from agents.crypto_derivatives_agent import CryptoDerivativesAgent
from agents.cross_asset_risk_officer import CrossAssetRiskOfficer
from agents.skeptic import SkepticAgent
from tools.calc.probability_simulator import EconometricProbabilitySimulator

try:
    from tools.risk_sentry import PortfolioRiskSentry
    from tools.paper_trading import PaperTradingEngine
except ImportError:
    PortfolioRiskSentry = None  # type: ignore[assignment]
    PaperTradingEngine = None  # type: ignore[assignment]


class MeridianMultiAssetOrchestrator:
    """
    Meridian Multi-Asset Master Orchestrator:
    Coordinates specialized desks, the Cross-Asset Risk Officer, and the Skeptic Agent
    to provide institutional multi-asset research, mathematical risk modeling,
    strategy deal committee reviews, and capital allocation dossiers.
    """

    def __init__(self, ledger: Optional[ProvenanceLedger] = None, run_id: Optional[str] = None):
        rid = run_id or f"meridian_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}"
        self.ledger = ledger or ProvenanceLedger(run_id=rid)

        # Instantiate desks and committee agents
        self.options_desk = OptionsGreekStrategist(ledger=self.ledger)
        self.futures_desk = FuturesCommodityAgent(ledger=self.ledger)
        self.macro_desk = FixedIncomeMacroAgent(ledger=self.ledger)
        self.crypto_desk = CryptoDerivativesAgent(ledger=self.ledger)
        self.risk_officer = CrossAssetRiskOfficer(ledger=self.ledger)
        self.skeptic = SkepticAgent(ledger=self.ledger)
        self.sim_engine = EconometricProbabilitySimulator()
        self.data_layer = DataLayer()

    def run_multi_asset_committee(
        self,
        portfolio_name: str,
        total_capital_usd: float,
        allocations_usd: Dict[str, float],
        options_spec: Optional[Dict[str, Any]] = None,
        futures_spec: Optional[Dict[str, Any]] = None,
        macro_spec: Optional[Dict[str, Any]] = None,
        crypto_spec: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Execute full multi-asset committee review:
        1. Query Options Greek Strategist
        2. Query Futures & Commodity Desk Agent
        3. Query Fixed Income Macro Agent
        4. Query Crypto & 24/7 Derivatives Agent
        5. Submit aggregated portfolio to Cross-Asset Risk Officer
        6. Compile audited memorandum with Red Flags and HMAC-SHA256 signatures
        """
        timestamp = datetime.datetime.now().isoformat()
        with TurnScope(turn_id=f"committee_{portfolio_name}_{self.ledger.run_id}"):
            return self._run_multi_asset_committee_impl(
                portfolio_name=portfolio_name,
                total_capital_usd=total_capital_usd,
                allocations_usd=allocations_usd,
                timestamp=timestamp,
                options_spec=options_spec,
                futures_spec=futures_spec,
                macro_spec=macro_spec,
                crypto_spec=crypto_spec,
            )

    def _run_multi_asset_committee_impl(
        self,
        portfolio_name: str,
        total_capital_usd: float,
        allocations_usd: Dict[str, float],
        timestamp: str,
        options_spec: Optional[Dict[str, Any]] = None,
        futures_spec: Optional[Dict[str, Any]] = None,
        macro_spec: Optional[Dict[str, Any]] = None,
        crypto_spec: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        desk_reports: Dict[str, Any] = {}

        # 1. Options Desk Analysis
        if options_spec:
            opt_mode = options_spec.get("mode", "contract")
            if opt_mode == "strategy":
                desk_reports["Options Greek Strategist"] = self.options_desk.evaluate_strategy(
                    strategy_name=options_spec.get("strategy_name", "Delta Hedge"),
                    underlying_ticker=options_spec.get("ticker", "SPY"),
                    spot_price=options_spec.get("spot", 500.0),
                    legs=options_spec.get("legs", []),
                    risk_free_rate=options_spec.get("risk_free_rate", 0.045)
                )
            else:
                desk_reports["Options Greek Strategist"] = self.options_desk.analyze_contract(
                    underlying_ticker=options_spec.get("ticker", "NVDA"),
                    spot_price=options_spec.get("spot", 125.0),
                    strike_price=options_spec.get("strike", 130.0),
                    time_to_expiry_years=options_spec.get("expiry_years", 45 / 365.0),
                    volatility=options_spec.get("volatility", 0.35),
                    option_type=options_spec.get("option_type", "call"),
                    market_premium=options_spec.get("premium", None)
                )
        else:
            # Default institutional options assessment
            desk_reports["Options Greek Strategist"] = self.options_desk.analyze_contract(
                underlying_ticker="SPY",
                spot_price=510.0,
                strike_price=515.0,
                time_to_expiry_years=30 / 365.0,
                volatility=0.16,
                option_type="put"
            )

        # 2. Futures Desk Analysis
        if futures_spec:
            f_mode = futures_spec.get("mode", "term_structure")
            if f_mode == "margin":
                desk_reports["Futures & Commodity Desk"] = self.futures_desk.assess_margin_and_leverage(
                    symbol=futures_spec.get("symbol", "CL"),
                    futures_price=futures_spec.get("price", 75.0),
                    contract_multiplier=futures_spec.get("multiplier", 1000.0),
                    num_contracts=futures_spec.get("contracts", 10),
                    initial_margin_per_contract=futures_spec.get("initial_margin", 6500.0),
                    maintenance_margin_per_contract=futures_spec.get("maintenance_margin", 5000.0),
                    account_equity=futures_spec.get("account_equity", 150000.0),
                    position_side=futures_spec.get("position_side", "long")
                )
            else:
                curve = futures_spec.get("curve", [
                    {"contract": "M1 (Prompt)", "days_to_expiry": 25, "price": 75.20},
                    {"contract": "M2 (+1 Mo)", "days_to_expiry": 55, "price": 76.10},
                    {"contract": "M3 (+2 Mo)", "days_to_expiry": 85, "price": 77.05},
                    {"contract": "M6 (+5 Mo)", "days_to_expiry": 175, "price": 79.40}
                ])
                desk_reports["Futures & Commodity Desk"] = self.futures_desk.evaluate_term_structure(
                    symbol=futures_spec.get("symbol", "CL"),
                    commodity_name=futures_spec.get("commodity", "WTI Crude Oil"),
                    curve=curve
                )
        else:
            # Default benchmark WTI term structure
            desk_reports["Futures & Commodity Desk"] = self.futures_desk.evaluate_term_structure(
                symbol="CL",
                commodity_name="WTI Crude Oil",
                curve=[
                    {"contract": "CL1", "days_to_expiry": 28, "price": 74.80},
                    {"contract": "CL2", "days_to_expiry": 58, "price": 75.60},
                    {"contract": "CL3", "days_to_expiry": 88, "price": 76.30}
                ]
            )

        # 3. Macro & Fixed Income Desk Analysis
        if macro_spec:
            rates = macro_spec.get("rates", {"3M": 4.80, "2Y": 3.95, "5Y": 3.85, "10Y": 4.15, "30Y": 4.45})
            desk_reports["Fixed Income Macro Agent"] = self.macro_desk.evaluate_yield_curve_macro(rates)
        else:
            desk_reports["Fixed Income Macro Agent"] = self.macro_desk.evaluate_yield_curve_macro({
                "3M": 4.90, "2Y": 4.10, "5Y": 3.90, "10Y": 4.20, "30Y": 4.50
            })

        # 4. Crypto & 24/7 Desk Analysis
        if crypto_spec:
            desk_reports["Crypto & 24/7 Derivatives Agent"] = self.crypto_desk.analyze_perpetual_funding(
                symbol=crypto_spec.get("symbol", "BTC-PERP"),
                spot_price=crypto_spec.get("spot", 64000.0),
                mark_price=crypto_spec.get("mark", 64080.0),
                funding_rate_8h_pct=crypto_spec.get("funding_8h", 0.015),
                open_interest_usd=crypto_spec.get("oi", 1_800_000_000.0),
                daily_volume_usd=crypto_spec.get("volume", 5_200_000_000.0)
            )
        else:
            desk_reports["Crypto & 24/7 Derivatives Agent"] = self.crypto_desk.analyze_perpetual_funding(
                symbol="BTC-PERP",
                spot_price=65000.0,
                mark_price=65050.0,
                funding_rate_8h_pct=0.012,
                open_interest_usd=1_500_000_000.0,
                daily_volume_usd=6_000_000_000.0
            )

        # 5. Cross-Asset Risk Officer Review
        var_analysis = self.risk_officer.evaluate_portfolio_var(
            portfolio_value_usd=total_capital_usd,
            allocations_usd=allocations_usd
        )
        stress_analysis = self.risk_officer.stress_test_portfolio(
            allocations_usd=allocations_usd
        )
        consolidated_risk = self.risk_officer.consolidate_risk_audit(
            portfolio_summary={"red_flags": var_analysis["red_flags"] + stress_analysis["red_flags"]},
            desk_reports=desk_reports
        )

        desk_reports["Cross-Asset Risk Officer"] = {
            "var_analysis": var_analysis,
            "stress_analysis": stress_analysis,
            "audit_summary": consolidated_risk,
            "red_flags": consolidated_risk["red_flags_register"],
            "provenance_ledger_id": var_analysis.get("provenance_ledger_id")
        }

        # Master Orchestrator Provenance Registration
        master_ledger_id = self.ledger.record(
            tool="MeridianMultiAssetOrchestrator.run_multi_asset_committee",
            inputs={"portfolio": portfolio_name, "capital": total_capital_usd, "allocations": allocations_usd},
            output={"verdict": consolidated_risk["verdict"], "red_flags": consolidated_risk["total_red_flags"]},
            source="Meridian Master Orchestration Engine",
            notes=f"Portfolio '{portfolio_name}', Verdict: {consolidated_risk['verdict']}. Total red flags: {consolidated_risk['total_red_flags']}"
        )

        return {
            "orchestrator": "MERIDIAN MULTI-ASSET MASTER ORCHESTRATOR",
            "portfolio_name": portfolio_name,
            "execution_timestamp": timestamp,
            "master_ledger_id": master_ledger_id,
            "total_capital_usd": total_capital_usd,
            "allocations_usd": allocations_usd,
            "risk_verdict": consolidated_risk["verdict"],
            "verdict_rationale": consolidated_risk["verdict_rationale"],
            "total_red_flags": consolidated_risk["total_red_flags"],
            "critical_flags_count": consolidated_risk["critical_flags_count"],
            "high_flags_count": consolidated_risk["high_flags_count"],
            "medium_flags_count": consolidated_risk["medium_flags_count"],
            "red_flags_register": consolidated_risk["red_flags_register"],
            "desk_reports": desk_reports,
            "var_metrics": var_metrics_extracted(var_analysis),
            "stress_matrix": stress_analysis["stress_results"]["scenarios"]
        }

    def evaluate_strategy_deal_committee(
        self,
        symbol: str,
        strategy_name: str,
        spot_price: float,
        legs: Optional[List[Dict[str, Any]]] = None,
        target_price: Optional[float] = None,
        stop_loss_price: Optional[float] = None,
        horizon_days: int = 30,
        risk_free_rate: float = 0.045,
        custom_volatility: Optional[float] = None,
        custom_drift: Optional[float] = None,
        custom_skewness: Optional[float] = None,
        custom_kurtosis: Optional[float] = None,
        target_days: int = 0,
        iv_shift_pct: float = 0.0
    ) -> Dict[str, Any]:
        """
        Executes an autonomous Investment Committee Review on a specific evaluated strategy or position.
        Convenes:
        1. Options Greek Strategist (payoff, Greeks, delta/gamma/theta risks)
        2. Cross-Asset Risk Officer (Cornish-Fisher fat tails, VaR, Jarque-Bera normality)
        3. Skeptic Adversarial Agent (vol crush, liquidity, negative expectancy challenge)
        Synthesizes a consensus verdict with cryptographic HMAC-SHA256 provenance.
        """
        timestamp = datetime.datetime.now().isoformat()
        is_options = bool(legs and len(legs) > 0)

        # 1. Options Strategist Review
        if is_options:
            opt_report = self.options_desk.evaluate_strategy(
                strategy_name=strategy_name,
                underlying_ticker=symbol,
                spot_price=spot_price,
                legs=legs,
                risk_free_rate=risk_free_rate,
                target_days=target_days,
                iv_shift_pct=iv_shift_pct,
                custom_skewness=custom_skewness,
                custom_kurtosis=custom_kurtosis,
                custom_drift=custom_drift
            )
            prob_metrics = opt_report.get("probability_simulation", {}).get("probability_metrics", {})
            econo_metrics = opt_report.get("econometric_metrics", {})
            greeks_summary = opt_report.get("strategy_analysis", {})
            strat_flags = opt_report.get("red_flags", [])
        else:
            tp = target_price if target_price is not None else round(spot_price * 1.15, 2)
            sl = stop_loss_price if stop_loss_price is not None else round(spot_price * 0.90, 2)
            vol = custom_volatility if custom_volatility is not None else 0.28
            drift = custom_drift if custom_drift is not None else 0.08
            skew = custom_skewness if custom_skewness is not None else -0.40
            kurt = custom_kurtosis if custom_kurtosis is not None else 1.80

            eq_sim = self.sim_engine.simulate_equity_probability(
                spot=spot_price,
                target_price=tp,
                stop_loss_price=sl,
                horizon_days=horizon_days,
                volatility=vol,
                drift=drift,
                skewness=skew,
                kurtosis=kurt
            )
            opt_report = {
                "agent": "Equities Single Stock Specialist",
                "strategy_name": strategy_name,
                "ticker": symbol,
                "equity_simulation": eq_sim
            }
            prob_metrics = {
                "probability_of_profit_pct": eq_sim["prob_close_above_target_pct"],
                "econometric_adjusted_pop_pct": eq_sim["econometric_prob_above_target_pct"],
                "expected_value_usd": round((tp - spot_price) * (eq_sim["prob_touch_target_pct"] / 100.0) - (spot_price - sl) * (eq_sim["prob_touch_stop_loss_pct"] / 100.0), 2),
                "win_loss_ratio": eq_sim["risk_reward_ratio"],
                "kelly_fraction_half_pct": 12.5
            }
            econo_metrics = eq_sim["econometric_metrics"]
            greeks_summary = {"net_delta": 1.0, "net_gamma": 0.0, "net_vega": 0.0, "net_theta_daily": 0.0}
            strat_flags = []

        # 2. Cross-Asset Risk Officer Review
        cro_report = self.risk_officer.evaluate_asset_tail_risk(
            ticker=symbol,
            spot_price=spot_price,
            horizon_days=horizon_days,
            custom_volatility=custom_volatility
        )
        cro_flags = cro_report.get("red_flags", [])

        # 3. Skeptic Adversarial Agent Review
        skeptic_report = self.skeptic.audit_derivatives_strategy_thesis(
            ticker=symbol,
            strategy_name=strategy_name,
            spot_price=spot_price,
            probability_metrics=prob_metrics,
            econometric_metrics=econo_metrics,
            greeks_summary=greeks_summary
        )

        # 4. Master Consensus Synthesis
        all_committee_flags = []
        for f in strat_flags:
            cf = dict(f)
            cf["source"] = "Options Greek Strategist"
            all_committee_flags.append(cf)

        for f in cro_flags:
            cf = dict(f)
            cf["source"] = "Cross-Asset Risk Officer"
            all_committee_flags.append(cf)

        for c in skeptic_report.get("adversarial_challenges", []):
            all_committee_flags.append({
                "severity": c.get("severity", "MEDIUM"),
                "category": f"Skeptic: {c.get('challenge')}",
                "message": c.get("argument"),
                "source": "Skeptic Agent"
            })

        crit_count = sum(1 for f in all_committee_flags if f.get("severity") == "CRITICAL")
        high_count = sum(1 for f in all_committee_flags if f.get("severity") == "HIGH")
        med_count = sum(1 for f in all_committee_flags if f.get("severity") == "MEDIUM")

        pop = prob_metrics.get("probability_of_profit_pct", 50.0)
        ev = prob_metrics.get("expected_value_usd", 0.0)
        skeptic_score = skeptic_report.get("skeptic_score", 70.0)

        # Quantitative Confidence Score (0 to 100)
        base_score = (pop * 0.4) + (skeptic_score * 0.3)
        if ev > 0:
            base_score += min(20.0, (ev / spot_price) * 100.0)
        else:
            base_score -= 25.0

        base_score -= (crit_count * 30.0) + (high_count * 10.0) + (med_count * 4.0)
        confidence_score = float(max(5.0, min(95.0, base_score)))

        if crit_count > 0 or ev < 0 or confidence_score < 45.0:
            verdict = "REJECTED"
            rationale = "Strategy carries unacceptable negative expected value, catastrophic uncapped tail risk, or severe adversarial objections."
        elif high_count > 0 or confidence_score < 68.0:
            verdict = "CONDITIONAL_APPROVAL"
            rationale = "Strategy is mathematically viable, but elevated tail risk surcharge or delta drift requires strict sizing caps and stop-loss enforcement."
        else:
            verdict = "APPROVED"
            rationale = "Strategy satisfies institutional quantitative hurdles: positive EV, robust fat-tail POP, and favorable Kelly capital sizing."

        # Actionable Mitigations
        mitigations = []
        if prob_metrics.get("kelly_fraction_half_pct", 0.0) > 0:
            mitigations.append(f"Cap allocation to Half-Kelly recommendation ({prob_metrics['kelly_fraction_half_pct']:.1f}% of capital).")
        if econo_metrics.get("var_metrics", {}).get("fat_tail_surcharge_95_pct", 0) > 2.0:
            cf_cone_low = econo_metrics.get("standard_deviation_cones", {}).get("econometric_adjusted", {}).get("minus_2_sigma_cf")
            if cf_cone_low:
                mitigations.append(f"Establish trailing protective stop at Cornish-Fisher -2σ level (${cf_cone_low:,.2f}).")
        if high_count > 0:
            mitigations.append("Avoid holding through major earnings or Fed rate decision dates without wing put hedges.")

        # Ledger Registration
        ledger_id = self.ledger.record(
            tool="MeridianMultiAssetOrchestrator.evaluate_strategy_deal_committee",
            inputs={"ticker": symbol, "strategy": strategy_name, "spot": spot_price, "pop": pop, "ev": ev},
            output={"verdict": verdict, "confidence_score": confidence_score, "flags": len(all_committee_flags)},
            source="Meridian Master Investment Committee",
            ticker=symbol,
            notes=f"Deal Committee for {symbol} {strategy_name}: Verdict {verdict} ({confidence_score:.0f}/100)"
        )

        return {
            "orchestrator": "MERIDIAN MULTI-ASSET MASTER ORCHESTRATOR",
            "symbol": symbol,
            "strategy_name": strategy_name,
            "timestamp": timestamp,
            "verdict": verdict,
            "confidence_score": round(confidence_score, 1),
            "verdict_rationale": rationale,
            "provenance_ledger_id": ledger_id,
            "desk_reports": {
                "Options Greek Strategist": opt_report,
                "Cross-Asset Risk Officer": cro_report,
                "Skeptic Agent": skeptic_report
            },
            "red_flags": all_committee_flags,
            "mitigations": mitigations,
            "probability_metrics": prob_metrics,
            "econometric_metrics": econo_metrics
        }

    def _load_historical_closes(
        self,
        tickers: List[str],
        period: str = "2y",
    ) -> pd.DataFrame:
        """
        Load aligned historical closing prices for one or more tickers using
        DataLayer disk caching (when available) and yfinance fallback, recording
        provenance in the orchestrator ledger.
        """
        clean_tickers = [str(t).strip().upper() for t in tickers if str(t).strip()]
        if not clean_tickers:
            raise ValueError("At least one valid ticker symbol is required.")

        cache_key = f"hist_closes:{','.join(sorted(clean_tickers))}:{period}"
        cache_obj = getattr(self.data_layer, "cache", None)
        if cache_obj is not None:
            cached = cache_obj.get(cache_key)
            if isinstance(cached, dict) and cached.get("data"):
                df_cached = pd.DataFrame(cached["data"])
                df_cached.index = pd.to_datetime(df_cached.index)
                return df_cached

        raw = yf.download(
            tickers=clean_tickers,
            period=period,
            progress=False,
            auto_adjust=True,
        )
        if raw is None or raw.empty:
            raise ValueError(f"No historical price data returned for {clean_tickers} (period={period}).")

        if isinstance(raw.columns, pd.MultiIndex):
            if "Close" in raw.columns.get_level_values(0):
                closes = raw["Close"].copy()
            else:
                closes = raw.xs(raw.columns.levels[0][0], axis=1, level=0).copy()
        else:
            col = "Close" if "Close" in raw.columns else raw.columns[0]
            closes = raw[[col]].copy()
            closes.columns = [clean_tickers[0]]

        if isinstance(closes, pd.Series):
            closes = closes.to_frame(name=clean_tickers[0])

        closes = closes.dropna(how="all").ffill().dropna()
        if closes.empty:
            raise ValueError(f"Historical close series is empty after alignment for {clean_tickers}.")

        if cache_obj is not None:
            try:
                serializable = {
                    col: {str(idx): float(val) for idx, val in closes[col].items()}
                    for col in closes.columns
                }
                cache_obj.set(
                    cache_key,
                    {"data": serializable},
                    ttl_seconds=getattr(self.data_layer, "cache_ttl_quotes", 1800),
                )
            except Exception:
                pass

        self.ledger.record(
            tool="DataLayer.load_historical_closes",
            inputs={"tickers": clean_tickers, "period": period},
            output={"rows": int(len(closes)), "columns": list(closes.columns)},
            source="DataLayer / yfinance",
            ticker=",".join(clean_tickers),
            notes=f"Loaded {len(closes)} aligned closes for {clean_tickers} ({period})",
        )
        return closes

    def _audit_weights_with_risk_sentry(
        self,
        weights: Dict[str, float],
        prices_df: pd.DataFrame,
        portfolio_vol: float,
    ) -> Dict[str, Any]:
        """
        Route final Markowitz weights through PortfolioRiskSentry in an isolated
        temporary paper book so RiskSentry concentration, VaR, and panic-regime
        checks are enforced without mutating the live portfolio state.
        """
        if PortfolioRiskSentry is None or PaperTradingEngine is None:
            return {"status": "SKIPPED", "reason": "PortfolioRiskSentry unavailable"}

        returns_df = prices_df.pct_change().dropna()
        w_vec = np.array([float(weights.get(col, 0.0)) for col in prices_df.columns], dtype=float)
        port_rets = returns_df.to_numpy(dtype=float) @ w_vec if len(returns_df) > 0 else np.array([])
        skew = float(pd.Series(port_rets).skew()) if len(port_rets) > 3 else -0.25
        kurt = float(pd.Series(port_rets).kurt()) if len(port_rets) > 3 else 1.0
        if not np.isfinite(skew):
            skew = -0.25
        if not np.isfinite(kurt):
            kurt = 1.0

        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_portfolio = os.path.join(tmp_dir, "sentry_markowitz_book.json")
            temp_engine = PaperTradingEngine(portfolio_file=temp_portfolio)
            notional_total = 1_000_000.0
            custom_quotes: Dict[str, float] = {}
            for ticker, w in weights.items():
                if w <= 1e-6:
                    continue
                px = float(prices_df[ticker].iloc[-1]) if ticker in prices_df.columns else 100.0
                if px <= 0:
                    px = 100.0
                custom_quotes[ticker] = px
                qty = (notional_total * float(w)) / px
                temp_engine.execute_trade(
                    symbol=ticker,
                    asset_class="Equities",
                    side="BUY",
                    quantity=qty,
                    price=px,
                    strategy_type="Markowitz Optimal",
                    notes="RiskSentry pre-trade allocation audit",
                    thesis=f"Markowitz optimal weight {w:.4f} for {ticker}",
                    invalidation_condition="RiskSentry breach or weight rebalance",
                    review_date=(datetime.date.today() + datetime.timedelta(days=30)).isoformat(),
                )

            sentry = PortfolioRiskSentry(
                paper_engine=temp_engine,
                ledger=self.ledger,
                alerts_dir=tmp_dir,
            )
            audit = sentry.audit_portfolio_risk(
                custom_quotes=custom_quotes,
                custom_econo_moments={
                    "annualized_volatility_pct": round(float(portfolio_vol) * 100.0, 4),
                    "sample_skewness": skew,
                    "sample_excess_kurtosis": kurt,
                    "normality_rejected": abs(skew) > 0.5 or kurt > 2.0,
                },
            )
            return {
                "overall_status": audit.get("overall_status"),
                "status_badge": audit.get("status_badge"),
                "total_breaches_count": audit.get("total_breaches_count", 0),
                "total_warnings_count": audit.get("total_warnings_count", 0),
                "breaches": audit.get("breaches", []),
                "warnings": audit.get("warnings", []),
                "econometric_risk_metrics": audit.get("econometric_risk_metrics", {}),
                "provenance_ledger_id": audit.get("provenance_ledger_id"),
            }

    def run_markowitz_optimization(
        self,
        tickers: Optional[List[str]] = None,
        period: str = "2y",
        prices: Optional[Any] = None,
        risk_free_rate: float = 0.04,
        n_simulations: int = 10_000,
        min_weight: float = 0.0,
        max_weight: float = 1.0,
        cov_method: str = "ledoit_wolf",
        agent_views: Optional[Dict[str, float]] = None,
        view_confidence: float = 0.30,
        frontier_points: int = 50,
        seed: int = 42,
        enforce_risk_sentry: bool = True,
    ) -> Dict[str, Any]:
        """
        Deterministic tool: run Markowitz mean-variance optimization (with optional
        Black-Litterman-style agent conviction views and Ledoit-Wolf shrinkage),
        route final weights through PortfolioRiskSentry, and log provenance.
        """
        if prices is not None:
            prices_df = prices.copy() if isinstance(prices, pd.DataFrame) else pd.DataFrame(prices)
        elif tickers:
            prices_df = self._load_historical_closes(tickers=tickers, period=period)
        else:
            raise ValueError("Either 'prices' or 'tickers' must be provided.")

        result = _calc_markowitz_optimization(
            prices=prices_df,
            risk_free_rate=risk_free_rate,
            n_simulations=n_simulations,
            min_weight=min_weight,
            max_weight=max_weight,
            cov_method=cov_method,
            agent_views=agent_views,
            view_confidence=view_confidence,
            frontier_points=frontier_points,
            seed=seed,
        )

        risk_sentry_audit = (
            self._audit_weights_with_risk_sentry(
                weights=result.max_sharpe_portfolio.weights,
                prices_df=prices_df,
                portfolio_vol=result.max_sharpe_portfolio.volatility,
            )
            if enforce_risk_sentry
            else {"status": "BYPASSED"}
        )

        ledger_id = self.ledger.record(
            tool="MeridianMultiAssetOrchestrator.run_markowitz_optimization",
            inputs={
                "tickers": result.tickers,
                "cov_method": result.cov_method,
                "n_simulations": n_simulations,
                "agent_views": agent_views or {},
            },
            output={
                "max_sharpe": result.max_sharpe_portfolio.sharpe_ratio,
                "max_sharpe_weights": result.max_sharpe_portfolio.weights,
                "risk_sentry_status": risk_sentry_audit.get("overall_status"),
            },
            source="Meridian Quant Lab / Markowitz Engine",
            ticker=",".join(result.tickers),
            notes=f"Markowitz ({result.cov_method}) Max Sharpe={result.max_sharpe_portfolio.sharpe_ratio:.3f}",
        )

        return {
            "tickers": result.tickers,
            "cov_method": result.cov_method,
            "shrinkage_intensity": (
                float(result.shrinkage_intensity)
                if result.shrinkage_intensity is not None
                else None
            ),
            "risk_free_rate": float(result.risk_free_rate),
            "n_simulations": int(len(result.simulations)),
            "agent_views_applied": agent_views or {},
            "expected_returns": {str(k): float(v) for k, v in result.expected_returns.items()},
            "correlation_matrix": {
                str(r): {str(c): float(val) for c, val in row.items()}
                for r, row in result.correlation_matrix.to_dict(orient="index").items()
            },
            "covariance_matrix": {
                str(r): {str(c): float(val) for c, val in row.items()}
                for r, row in result.covariance_matrix.to_dict(orient="index").items()
            },
            "min_vol_portfolio": asdict(result.min_vol_portfolio),
            "max_sharpe_portfolio": asdict(result.max_sharpe_portfolio),
            "efficient_frontier": [
                {str(k): float(v) for k, v in row.items()}
                for row in result.efficient_frontier.to_dict(orient="records")
            ],
            "risk_sentry_audit": risk_sentry_audit,
            "provenance_ledger_id": ledger_id,
        }

    def run_ma_crossover_backtest(
        self,
        ticker: str = "SPY",
        period: str = "3y",
        prices: Optional[Any] = None,
        fast_window: int = 50,
        slow_window: int = 200,
        initial_capital: float = 100_000.0,
        slippage_bps: float = 5.0,
        commission_bps: float = 1.0,
        risk_free_rate: float = 0.04,
        cash_earns_rf: bool = False,
    ) -> Dict[str, Any]:
        """
        Deterministic tool: run a strict no-lookahead Moving Average Crossover
        backtest using DataLayer/yfinance historical closes (or passed prices)
        and log provenance.
        """
        clean_ticker = (ticker or "ASSET").strip().upper()
        if prices is not None:
            if isinstance(prices, pd.Series):
                price_series = prices.copy()
            elif isinstance(prices, pd.DataFrame):
                col = clean_ticker if clean_ticker in prices.columns else prices.columns[0]
                price_series = prices[col].copy()
            elif isinstance(prices, dict):
                price_series = pd.Series(prices, dtype=float)
            else:
                price_series = pd.Series(list(prices), dtype=float)
        else:
            closes_df = self._load_historical_closes(tickers=[clean_ticker], period=period)
            price_series = closes_df[clean_ticker]

        result = _calc_ma_crossover_backtest(
            prices=price_series,
            ticker=clean_ticker,
            fast_window=fast_window,
            slow_window=slow_window,
            initial_capital=initial_capital,
            slippage_bps=slippage_bps,
            commission_bps=commission_bps,
            risk_free_rate=risk_free_rate,
            cash_earns_rf=cash_earns_rf,
        )

        trades_records: List[Dict[str, Any]] = []
        if not result.trades.empty:
            for rec in result.trades.to_dict(orient="records"):
                trades_records.append({
                    k: (str(v) if isinstance(v, (pd.Timestamp, datetime.date, datetime.datetime)) else v)
                    for k, v in rec.items()
                })

        ts = result.timeseries
        ts_summary = {
            "start_date": str(ts.index[0]) if len(ts) > 0 else None,
            "end_date": str(ts.index[-1]) if len(ts) > 0 else None,
            "observations": int(len(ts)),
            "final_strategy_equity": float(ts["strategy_equity"].iloc[-1]) if len(ts) > 0 else float(initial_capital),
            "final_benchmark_equity": float(ts["bh_equity"].iloc[-1]) if len(ts) > 0 else float(initial_capital),
            "latest_signal": int(ts["signal"].iloc[-1]) if len(ts) > 0 else 0,
            "latest_position": int(ts["position"].iloc[-1]) if len(ts) > 0 else 0,
        }

        ledger_id = self.ledger.record(
            tool="MeridianMultiAssetOrchestrator.run_ma_crossover_backtest",
            inputs={
                "ticker": clean_ticker,
                "fast_window": fast_window,
                "slow_window": slow_window,
                "cost_bps_per_side": result.cost_bps_per_side,
            },
            output={
                "strategy_total_return": result.strategy_metrics.total_return,
                "strategy_sharpe": result.strategy_metrics.sharpe_ratio,
                "total_trades": result.strategy_metrics.total_trades,
            },
            source="Meridian Quant Lab / MA Crossover Engine",
            ticker=clean_ticker,
            notes=f"MA({fast_window}/{slow_window}) on {clean_ticker}: Return={result.strategy_metrics.total_return:.2%}",
        )

        return {
            "ticker": result.ticker,
            "fast_window": int(result.fast_window),
            "slow_window": int(result.slow_window),
            "initial_capital": float(result.initial_capital),
            "cost_bps_per_side": float(result.cost_bps_per_side),
            "risk_free_rate": float(result.risk_free_rate),
            "strategy_metrics": asdict(result.strategy_metrics),
            "benchmark_metrics": asdict(result.benchmark_metrics),
            "trades_count": int(len(trades_records)),
            "trades": trades_records,
            "timeseries_summary": ts_summary,
            "provenance_ledger_id": ledger_id,
        }


def var_metrics_extracted(var_analysis: Dict[str, Any]) -> Dict[str, Any]:
    vm = var_analysis.get("var_metrics", {})
    return {
        "var_95_pct": vm.get("var_95_pct"),
        "var_95_dollar": vm.get("var_95_dollar"),
        "var_99_pct": vm.get("var_99_pct"),
        "var_99_dollar": vm.get("var_99_dollar"),
        "cvar_99_pct": vm.get("cvar_99_pct"),
        "cvar_99_dollar": vm.get("cvar_99_dollar"),
        "annualized_vol_pct": vm.get("annualized_portfolio_volatility_pct")
    }
