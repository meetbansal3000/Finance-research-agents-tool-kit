"""
agents/options_greek_agent.py
Options Greek Strategist Agent
Specialized quantitative agent for equity and index derivatives:
- Volatility surface & smile/skew analysis
- First-order & second-order Black-Scholes Greeks (Delta, Gamma, Vega, Theta, Rho, Vanna, Volga, Charm)
- Multi-leg strategy modeling (Straddles, Spreads, Iron Condors, Collars)
- Hedging advice & options risk flags (pin risk, gamma squeeze, tail hedging)
"""

import datetime
from typing import Dict, Any, List, Optional
from tools.ledger import ProvenanceLedger
from tools.calc.derivatives_math import BlackScholesEngine
from tools.calc.probability_simulator import EconometricProbabilitySimulator


class OptionsGreekStrategist:
    """
    Options Greek Strategist: Evaluates derivative contracts, models volatility skew,
    computes exact mathematical Greeks, runs econometric probability simulations,
    and identifies options vulnerabilities.
    """

    def __init__(self, ledger: Optional[ProvenanceLedger] = None):
        self.ledger = ledger or ProvenanceLedger(run_id=f"options_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}")
        self.agent_role = "Options Greek Strategist"
        self.sim_engine = EconometricProbabilitySimulator()

    def analyze_contract(
        self,
        underlying_ticker: str,
        spot_price: float,
        strike_price: float,
        time_to_expiry_years: float,
        volatility: float,
        risk_free_rate: float = 0.045,
        dividend_yield: float = 0.0,
        option_type: str = "call",
        market_premium: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Analyze a single option contract with full Greek sensitivities and ledger provenance.
        """
        greeks = BlackScholesEngine.price_and_greeks(
            spot=spot_price,
            strike=strike_price,
            time_to_expiry=time_to_expiry_years,
            risk_free_rate=risk_free_rate,
            volatility=volatility,
            dividend_yield=dividend_yield,
            option_type=option_type
        )

        implied_vol = volatility
        if market_premium is not None and market_premium > 0:
            implied_vol = BlackScholesEngine.implied_volatility(
                market_price=market_premium,
                spot=spot_price,
                strike=strike_price,
                time_to_expiry=time_to_expiry_years,
                risk_free_rate=risk_free_rate,
                dividend_yield=dividend_yield,
                option_type=option_type
            )

        # Provenance ledger registration
        ledger_id = self.ledger.record(
            tool="BlackScholesEngine.price_and_greeks",
            inputs={
                "ticker": underlying_ticker,
                "spot": spot_price,
                "strike": strike_price,
                "expiry_years": time_to_expiry_years,
                "volatility": volatility,
                "type": option_type
            },
            output=greeks,
            source="Black-Scholes-Merton Analytical Model",
            ticker=underlying_ticker,
            notes=f"Fair value ${greeks['price']}, Delta {greeks['delta']}, Gamma {greeks['gamma']}"
        )

        # Red flags detection
        red_flags = []
        moneyness = spot_price / strike_price
        if (abs(greeks["gamma"]) > 0.02 or (spot_price * abs(greeks["gamma"])) > 1.0) and time_to_expiry_years < (7.0 / 365.0):
            red_flags.append({
                "severity": "HIGH",
                "category": "Gamma Cliff Risk",
                "message": f"Contract is within 7 days of expiry with elevated Gamma ({greeks['gamma']}). High acceleration hazard."
            })
        if option_type.lower() == "call" and moneyness > 1.25 and greeks["delta"] > 0.90:
            red_flags.append({
                "severity": "MEDIUM",
                "category": "Deep ITM Capital Inefficiency",
                "message": f"Call is deep ITM (Delta {greeks['delta']}). Acts almost identically to underlying stock without leverage advantage."
            })
        if time_to_expiry_years < (14.0 / 365.0) and abs(greeks["theta_daily"]) > 0.02 * greeks["price"]:
            red_flags.append({
                "severity": "HIGH",
                "category": "Theta Burn Acceleration",
                "message": f"Severe time decay: daily theta burn (${abs(greeks['theta_daily']):.2f}) is exceeding 2% of option value per day."
            })

        return {
            "agent": self.agent_role,
            "ticker": underlying_ticker,
            "contract": f"{underlying_ticker} ${strike_price} {option_type.upper()} ({time_to_expiry_years*365:.0f} DTE)",
            "greeks": greeks,
            "implied_volatility": round(float(implied_vol), 4),
            "moneyness": round(float(moneyness), 4),
            "provenance_ledger_id": ledger_id,
            "red_flags": red_flags,
            "hedging_delta_shares_per_contract": round(float(greeks["delta"] * 100.0), 1)
        }

    def evaluate_strategy(
        self,
        strategy_name: str,
        underlying_ticker: str,
        spot_price: float,
        legs: List[Dict[str, Any]],
        risk_free_rate: float = 0.045,
        target_days: int = 0,
        iv_shift_pct: float = 0.0,
        custom_skewness: Optional[float] = None,
        custom_kurtosis: Optional[float] = None,
        custom_drift: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Evaluate a complete multi-leg option strategy (e.g. Iron Condor, Straddle, Collar)
        with Black-Scholes Greeks, full econometric probability simulation,
        Cornish-Fisher fat-tail adjustments, Kelly sizing, and red-flag gatekeeping.
        """
        result = BlackScholesEngine.analyze_strategy_legs(
            spot=spot_price,
            legs=legs,
            risk_free_rate=risk_free_rate
        )

        # 1. Empirical moments & econometric probability simulation
        moments = self.sim_engine.calculate_empirical_moments(underlying_ticker)
        skew = custom_skewness if custom_skewness is not None else float(moments["sample_skewness"])
        kurt = custom_kurtosis if custom_kurtosis is not None else float(moments["sample_excess_kurtosis"])
        drift = custom_drift if custom_drift is not None else float(moments["annualized_drift"])

        prob_sim = self.sim_engine.simulate_options_strategy_probability(
            spot=spot_price,
            legs=legs,
            risk_free_rate=risk_free_rate,
            custom_drift=drift,
            skewness=skew,
            kurtosis=kurt,
            target_days=target_days,
            iv_shift_pct=iv_shift_pct
        )

        pm = prob_sim["probability_metrics"]
        econo = prob_sim["econometric_metrics"]

        ledger_id = self.ledger.record(
            tool="EconometricProbabilitySimulator.simulate_options_strategy_probability",
            inputs={"ticker": underlying_ticker, "strategy": strategy_name, "spot": spot_price, "legs": len(legs), "skew": skew, "kurt": kurt},
            output={
                "net_delta": result["net_delta"],
                "pop_pct": pm["probability_of_profit_pct"],
                "pop_adj_pct": pm["econometric_adjusted_pop_pct"],
                "expected_value_usd": pm["expected_value_usd"],
                "kelly_half_pct": pm["kelly_fraction_half_pct"]
            },
            source="Options Strategy & Econometric Probability Engine",
            ticker=underlying_ticker,
            notes=f"Strategy: {strategy_name}, POP {pm['probability_of_profit_pct']}%, EV ${pm['expected_value_usd']}, Kelly {pm['kelly_fraction_half_pct']}%"
        )

        red_flags = []
        if result["max_loss"] == "Unlimited" or (isinstance(result["max_loss"], (int, float)) and result["max_loss"] < -5 * 1000):
            red_flags.append({
                "severity": "CRITICAL",
                "category": "Uncapped Tail Risk",
                "message": f"Strategy carries catastrophic undefined tail risk ({result['max_loss']}). Mandatory stop-loss or wing hedge required."
            })
        if abs(result["net_delta"]) > 0.50 and "neutral" in strategy_name.lower():
            red_flags.append({
                "severity": "HIGH",
                "category": "Delta Drift Imbalance",
                "message": f"Supposedly market-neutral strategy exhibits directional Delta bias ({result['net_delta']}). Rebalancing needed."
            })
        if result["net_gamma"] < -0.01:
            red_flags.append({
                "severity": "HIGH",
                "category": "Short Gamma Vulnerability",
                "message": "Negative net Gamma. Vulnerable to sudden volatility spikes or gap openings."
            })

        # Econometric Probability & Tail-Risk Red Flags
        if pm["expected_value_usd"] < 0:
            red_flags.append({
                "severity": "HIGH",
                "category": "Negative Statistical Expectancy",
                "message": f"Statistical expected value is negative (${pm['expected_value_usd']:+,.2f} USD). Expected return does not justify risk."
            })
        if (pm["probability_of_profit_pct"] - pm["econometric_adjusted_pop_pct"]) > 4.0:
            red_flags.append({
                "severity": "HIGH",
                "category": "Fat-Tail POP Decay",
                "message": f"Gaussian POP ({pm['probability_of_profit_pct']:.1f}%) significantly overstates profit probability by {pm['probability_of_profit_pct'] - pm['econometric_adjusted_pop_pct']:.1f}% under empirical fat-tail leptokurtosis."
            })
        if econo["var_metrics"]["fat_tail_surcharge_95_pct"] > 3.0:
            red_flags.append({
                "severity": "MEDIUM",
                "category": "Fat-Tail VaR Surcharge",
                "message": f"95% Downside VaR incurs a +{econo['var_metrics']['fat_tail_surcharge_95_pct']:.2f}% (+${econo['var_metrics']['fat_tail_surcharge_95_dollars']:,.2f} USD) surcharge due to empirical negative skewness and leptokurtosis."
            })

        return {
            "agent": self.agent_role,
            "strategy_name": strategy_name,
            "ticker": underlying_ticker,
            "strategy_analysis": result,
            "probability_simulation": prob_sim,
            "empirical_moments": moments,
            "econometric_metrics": econo,
            "provenance_ledger_id": ledger_id,
            "red_flags": red_flags,
            "verdict": "APPROVED" if not any(rf["severity"] == "CRITICAL" for rf in red_flags) else "REJECTED"
        }

    def analyze_nse_option_chain(
        self,
        underlying: str = "NIFTY",
        *,
        expiry: Optional[str] = None,
        strikes: int = 5,
        strategy_type: str = "iron_condor",
        risk_free_rate: float = 0.068,
        kite_client: Optional[Any] = None,
        chain_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Wire Zerodha Kite option chain snapshots (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, etc.)
        directly into `OptionsGreekStrategist` for weekly NSE Greeks, IV extraction, and strategy scoring.
        Falls back cleanly to synthetic live spot + India VIX ladders when Kite CLI is not signed in.
        """
        clean_u = str(underlying or "NIFTY").strip().upper()
        lot_map = {
            "NIFTY": 75,
            "NIFTY 50": 75,
            "BANKNIFTY": 30,
            "NIFTY BANK": 30,
            "FINNIFTY": 65,
            "MIDCPNIFTY": 120,
            "SENSEX": 20,
        }
        lot_size = int(lot_map.get(clean_u, 1))
        yf_proxy_map = {
            "NIFTY": "^NSEI",
            "NIFTY 50": "^NSEI",
            "BANKNIFTY": "^NSEBANK",
            "NIFTY BANK": "^NSEBANK",
            "FINNIFTY": "NIFTY_FIN_SERVICE.NS",
            "MIDCPNIFTY": "^NSEI",
            "SENSEX": "^BSESN",
        }
        yf_sym = yf_proxy_map.get(clean_u, f"{clean_u}.NS" if not clean_u.endswith((".NS", ".BO")) else clean_u)
        strike_step = 100.0 if clean_u in ("BANKNIFTY", "NIFTY BANK", "SENSEX") else 50.0

        source_mode = "kite_live"
        raw_chain: Dict[str, Any] = {}
        if isinstance(chain_data, dict):
            raw_chain = dict(chain_data)
            source_mode = str(raw_chain.get("source") or "provided_chain")
        else:
            kc = kite_client
            if kc is None:
                from tools.kite_client import KiteClient
                kc = KiteClient()
            kc_res = kc.get_option_chain(underlying=clean_u, expiry=expiry, strikes=strikes)
            if kc_res.get("ok") and isinstance(kc_res.get("data"), dict):
                raw_chain = dict(kc_res["data"])
            else:
                source_mode = "synthetic_fallback"

        spot_price = float(raw_chain.get("spot") or raw_chain.get("underlying_spot") or raw_chain.get("last_price") or 0.0)
        vix_vol = float(raw_chain.get("iv") or 0.0)
        if spot_price <= 0.0:
            try:
                import yfinance as yf
                hist = yf.Ticker(yf_sym).history(period="5d", auto_adjust=True)
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    spot_price = float(hist["Close"].dropna().iloc[-1])
            except Exception:
                pass
        if vix_vol <= 0.0:
            try:
                import yfinance as yf
                vh = yf.Ticker("^INDIAVIX").history(period="5d", auto_adjust=True)
                if vh is not None and not vh.empty and "Close" in vh.columns:
                    vix_vol = max(0.08, min(0.80, float(vh["Close"].dropna().iloc[-1]) / 100.0))
            except Exception:
                vix_vol = 0.145
        if vix_vol <= 0.0:
            vix_vol = 0.145
        if spot_price <= 0.0:
            spot_price = 25000.0 if "NIFTY" in clean_u else 52000.0

        expiry_str = str(raw_chain.get("expiry") or expiry or "").strip()
        dte_days = float(raw_chain.get("dte_days") or 7.0)
        if expiry_str:
            try:
                exp_d = datetime.date.fromisoformat(expiry_str[:10])
                dte_days = max(1.0, float((exp_d - datetime.date.today()).days))
            except Exception:
                dte_days = max(1.0, dte_days)
        else:
            today_d = datetime.date.today()
            days_ahead = (3 - today_d.weekday()) % 7  # Next NSE Thursday expiry
            if days_ahead == 0:
                days_ahead = 7
            expiry_str = (today_d + datetime.timedelta(days=days_ahead)).isoformat()
            dte_days = float(days_ahead)
        t_years = max(1.0 / 365.0, dte_days / 365.0)

        # Normalize raw chain strikes (`strikes`, `rows`, or `chain`) into a canonical table
        raw_rows = raw_chain.get("strikes") or raw_chain.get("rows") or raw_chain.get("chain") or []
        chain_rows: List[Dict[str, Any]] = []
        if isinstance(raw_rows, list) and raw_rows:
            for item in raw_rows:
                if not isinstance(item, dict):
                    continue
                k_val = float(item.get("strike") or item.get("strike_price") or 0.0)
                if k_val <= 0.0:
                    continue
                ce = item.get("CE") or item.get("ce") or item.get("call") or {}
                pe = item.get("PE") or item.get("pe") or item.get("put") or {}
                ce_ltp = float(ce.get("last_price") or ce.get("ltp") or item.get("ce_ltp") or 0.0)
                pe_ltp = float(pe.get("last_price") or pe.get("ltp") or item.get("pe_ltp") or 0.0)
                ce_oi = int(float(ce.get("oi") or item.get("ce_oi") or 0))
                pe_oi = int(float(pe.get("oi") or item.get("pe_oi") or 0))
                ce_iv = float(ce.get("iv") or item.get("ce_iv") or 0.0)
                pe_iv = float(pe.get("iv") or item.get("pe_iv") or 0.0)
                if ce_iv <= 0.0:
                    ce_iv = (
                        BlackScholesEngine.implied_volatility(ce_ltp, spot_price, k_val, t_years, risk_free_rate, 0.0, "call")
                        if ce_ltp > max(0.0, spot_price - k_val)
                        else vix_vol
                    )
                if pe_iv <= 0.0:
                    pe_iv = (
                        BlackScholesEngine.implied_volatility(pe_ltp, spot_price, k_val, t_years, risk_free_rate, 0.0, "put")
                        if pe_ltp > max(0.0, k_val - spot_price)
                        else vix_vol
                    )
                ce_g = BlackScholesEngine.price_and_greeks(spot_price, k_val, t_years, risk_free_rate, max(0.05, ce_iv), 0.0, "call")
                pe_g = BlackScholesEngine.price_and_greeks(spot_price, k_val, t_years, risk_free_rate, max(0.05, pe_iv), 0.0, "put")
                chain_rows.append({
                    "strike": round(k_val, 2),
                    "ce_ltp": round(ce_ltp if ce_ltp > 0 else float(ce_g["price"]), 2),
                    "ce_iv_pct": round(float(ce_iv) * 100.0, 2),
                    "ce_delta": round(float(ce_g["delta"]), 3),
                    "ce_oi": ce_oi,
                    "pe_ltp": round(pe_ltp if pe_ltp > 0 else float(pe_g["price"]), 2),
                    "pe_iv_pct": round(float(pe_iv) * 100.0, 2),
                    "pe_delta": round(float(pe_g["delta"]), 3),
                    "pe_oi": pe_oi,
                    "_ce_vol": max(0.05, float(ce_iv)),
                    "_pe_vol": max(0.05, float(pe_iv)),
                })

        if not chain_rows:
            atm_k = round(spot_price / strike_step) * strike_step
            half_n = max(2, min(10, int(strikes or 5)))
            for idx in range(-half_n, half_n + 1):
                k_val = float(atm_k + idx * strike_step)
                if k_val <= 0:
                    continue
                # Model mild Indian put skew for realism when using VIX fallback
                skew_adj = max(0.0, (spot_price - k_val) / spot_price) * 0.35
                ce_v = max(0.06, vix_vol)
                pe_v = max(0.06, vix_vol + skew_adj)
                ce_g = BlackScholesEngine.price_and_greeks(spot_price, k_val, t_years, risk_free_rate, ce_v, 0.0, "call")
                pe_g = BlackScholesEngine.price_and_greeks(spot_price, k_val, t_years, risk_free_rate, pe_v, 0.0, "put")
                chain_rows.append({
                    "strike": round(k_val, 2),
                    "ce_ltp": round(float(ce_g["price"]), 2),
                    "ce_iv_pct": round(ce_v * 100.0, 2),
                    "ce_delta": round(float(ce_g["delta"]), 3),
                    "ce_oi": 0,
                    "pe_ltp": round(float(pe_g["price"]), 2),
                    "pe_iv_pct": round(pe_v * 100.0, 2),
                    "pe_delta": round(float(pe_g["delta"]), 3),
                    "pe_oi": 0,
                    "_ce_vol": ce_v,
                    "_pe_vol": pe_v,
                })

        chain_rows.sort(key=lambda r: float(r["strike"]))
        atm_row = min(chain_rows, key=lambda r: abs(float(r["strike"]) - spot_price))
        atm_idx = chain_rows.index(atm_row)

        def _pick_row(offset: int) -> Dict[str, Any]:
            target_i = max(0, min(len(chain_rows) - 1, atm_idx + offset))
            return chain_rows[target_i]

        strat_key = str(strategy_type or "iron_condor").strip().lower()
        legs: List[Dict[str, Any]] = []
        strat_label = "NSE Iron Condor (Neutral)"
        if strat_key == "short_straddle":
            strat_label = "NSE Short Straddle"
            legs = [
                {"type": "call", "strike": atm_row["strike"], "expiry_years": t_years, "volatility": atm_row["_ce_vol"], "quantity": -1, "custom_premium": atm_row["ce_ltp"]},
                {"type": "put", "strike": atm_row["strike"], "expiry_years": t_years, "volatility": atm_row["_pe_vol"], "quantity": -1, "custom_premium": atm_row["pe_ltp"]},
            ]
        elif strat_key == "long_straddle":
            strat_label = "NSE Long Straddle"
            legs = [
                {"type": "call", "strike": atm_row["strike"], "expiry_years": t_years, "volatility": atm_row["_ce_vol"], "quantity": 1, "custom_premium": atm_row["ce_ltp"]},
                {"type": "put", "strike": atm_row["strike"], "expiry_years": t_years, "volatility": atm_row["_pe_vol"], "quantity": 1, "custom_premium": atm_row["pe_ltp"]},
            ]
        elif strat_key == "bull_call_spread":
            strat_label = "NSE Bull Call Spread"
            otm_c = _pick_row(2 if len(chain_rows) >= 5 else 1)
            legs = [
                {"type": "call", "strike": atm_row["strike"], "expiry_years": t_years, "volatility": atm_row["_ce_vol"], "quantity": 1, "custom_premium": atm_row["ce_ltp"]},
                {"type": "call", "strike": otm_c["strike"], "expiry_years": t_years, "volatility": otm_c["_ce_vol"], "quantity": -1, "custom_premium": otm_c["ce_ltp"]},
            ]
        else:
            strat_label = "NSE Iron Condor (Neutral)"
            sh_c = _pick_row(1 if len(chain_rows) < 7 else 2)
            lg_c = _pick_row(2 if len(chain_rows) < 7 else 4)
            sh_p = _pick_row(-1 if len(chain_rows) < 7 else -2)
            lg_p = _pick_row(-2 if len(chain_rows) < 7 else -4)
            legs = [
                {"type": "call", "strike": sh_c["strike"], "expiry_years": t_years, "volatility": sh_c["_ce_vol"], "quantity": -1, "custom_premium": sh_c["ce_ltp"]},
                {"type": "call", "strike": lg_c["strike"], "expiry_years": t_years, "volatility": lg_c["_ce_vol"], "quantity": 1, "custom_premium": lg_c["ce_ltp"]},
                {"type": "put", "strike": sh_p["strike"], "expiry_years": t_years, "volatility": sh_p["_pe_vol"], "quantity": -1, "custom_premium": sh_p["pe_ltp"]},
                {"type": "put", "strike": lg_p["strike"], "expiry_years": t_years, "volatility": lg_p["_pe_vol"], "quantity": 1, "custom_premium": lg_p["pe_ltp"]},
            ]

        strategy_res = self.evaluate_strategy(
            strategy_name=strat_label,
            underlying_ticker=yf_sym,
            spot_price=spot_price,
            legs=legs,
            risk_free_rate=risk_free_rate,
            target_days=int(round(dte_days)),
        )
        public_rows = [
            {k: v for k, v in r.items() if not k.startswith("_")}
            for r in chain_rows
        ]
        net_prem_unit = float((strategy_res.get("strategy_analysis") or {}).get("net_debit_credit") or 0.0)
        return {
            "ok": True,
            "underlying": clean_u,
            "yf_symbol": yf_sym,
            "source": source_mode,
            "expiry": expiry_str,
            "dte_days": int(round(dte_days)),
            "spot_price": round(spot_price, 2),
            "india_vix_pct": round(vix_vol * 100.0, 2),
            "atm_strike": atm_row["strike"],
            "lot_size": lot_size,
            "net_premium_per_lot_inr": round(abs(net_prem_unit) * lot_size, 2),
            "chain_rows": public_rows,
            "strategy_evaluation": strategy_res,
        }
