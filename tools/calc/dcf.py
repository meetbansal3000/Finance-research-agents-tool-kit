"""
Calculation Toolkit: DCF & Reverse DCF Modeling
"""

from typing import Dict, Any, List, Optional
import math

CURRENCY_SYMBOLS: Dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "CAD": "CA$",
    "AUD": "A$",
    "CHF": "CHF ",
    "INR": "₹",
    "CNY": "¥",
    "HKD": "HK$",
    "TWD": "NT$",
}


def resolve_currency_symbol(currency: str = "USD", currency_symbol: Optional[str] = None) -> str:
    """Resolve display symbol from ISO-4217 currency code unless an explicit symbol is supplied."""
    if currency_symbol is not None:
        return currency_symbol
    code = (currency or "USD").strip().upper()
    return CURRENCY_SYMBOLS.get(code, f"{code} ")


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def dcf(
    base_fcf: float,
    growth_rates: List[float],
    discount_rate: float,
    terminal_growth_rate: float,
    shares_outstanding: float,
    net_debt: float = 0.0,
    cash_flow_type: str = "FCFF",
    mid_year: bool = False,
    currency: str = "USD",
    currency_symbol: Optional[str] = None,
    ticker: Optional[str] = None,
    period: Optional[str] = None,
    period_end: Optional[str] = None,
    source_filing: Optional[str] = None,
    ledger: Optional[Any] = None
) -> Dict[str, Any]:
    """Calculate Discounted Cash Flow (DCF) Enterprise & Equity Value per share.

    Args:
        base_fcf: Most recent fiscal year Free Cash Flow (FCFF or FCFE).
        growth_rates: List of expected annual FCF growth rates.
        discount_rate: WACC (for FCFF) or Cost of Equity (for FCFE).
        terminal_growth_rate: Perpetual terminal growth rate (< discount_rate).
        shares_outstanding: Diluted share count (> 0).
        net_debt: Total Debt - Liquid Cash & Equivalents.
        cash_flow_type: 'FCFF' (Unlevered Enterprise) or 'FCFE' (Levered Equity). Default: 'FCFF'.
        mid_year: Whether to apply mid-year discounting convention (t - 0.5). Default: False.
        currency: ISO-4217 Currency Code (default: 'USD').
        currency_symbol: Optional currency symbol override for formatting (resolved from `currency` when None).
        ticker: Optional company ticker for provenance tracking.
        period: Optional fiscal period (e.g. 'FY2025') for provenance tracking.
        period_end: Optional period end date (e.g. '2025-09-27').
        source_filing: Optional accession or primary filing URL.
        ledger: Optional ProvenanceLedger instance to record calculation.
    """
    if not isinstance(cash_flow_type, str) or cash_flow_type not in ("FCFF", "FCFE"):
        raise ValueError(f"cash_flow_type must be either 'FCFF' or 'FCFE', got '{cash_flow_type}'.")

    if not isinstance(growth_rates, (list, tuple)) or len(growth_rates) == 0:
        raise ValueError("Growth rates projection list cannot be empty.")
    if len(growth_rates) > 30:
        raise ValueError("Projection horizon exceeds practical modeling limits (max 30 years).")

    # Strict numerical finiteness validation
    for val_name, val in [
        ("base_fcf", base_fcf),
        ("discount_rate", discount_rate),
        ("terminal_growth_rate", terminal_growth_rate),
        ("shares_outstanding", shares_outstanding),
        ("net_debt", net_debt),
    ]:
        if not _is_finite_number(val):
            raise ValueError(f"Input '{val_name}' must be a finite numerical value, got {val}.")

    if not isinstance(mid_year, bool):
        raise ValueError(f"mid_year must be a boolean, got {type(mid_year).__name__}.")

    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("currency must be a non-empty string.")
    currency_code = currency.strip().upper()
    resolved_symbol = resolve_currency_symbol(currency_code, currency_symbol)

    for idx, g in enumerate(growth_rates):
        if not _is_finite_number(g):
            raise ValueError(f"Growth rate at period {idx + 1} must be finite, got {g}.")
        if g <= -1.0:
            raise ValueError(f"Growth rate at period {idx + 1} must be strictly greater than -100% (-1.0), got {g}.")
        if g < -0.90 or g > 5.0:
            raise ValueError(f"Growth rate at period {idx + 1} ({g}) must be within realistic modeling bounds (-90% to +500%).")

    if discount_rate <= 0.0 or discount_rate > 0.50:
        raise ValueError(f"Discount rate {discount_rate} must be strictly positive and <= 50% (0.50).")
    if terminal_growth_rate < -0.10 or terminal_growth_rate > 0.10:
        raise ValueError(f"Terminal growth rate {terminal_growth_rate} must be between -10% (-0.10) and 10% (0.10).")
    if discount_rate <= terminal_growth_rate:
        raise ValueError("Discount rate must be strictly greater than terminal growth rate.")
    if shares_outstanding <= 0:
        raise ValueError("Shares outstanding must be positive.")

    warnings = []
    negative_fcf_risk = False
    if base_fcf <= 0:
        negative_fcf_risk = True
        warnings.append("NEGATIVE_BASE_FCF_ALERT: Base FCF is <= 0; terminal value relies critically on turnaround cash flows.")

    projected_fcf = []
    pv_fcf = []
    current_fcf = base_fcf

    try:
        for i, g in enumerate(growth_rates, start=1):
            current_fcf = current_fcf * (1.0 + g)
            period_t = (i - 0.5) if mid_year else float(i)
            discount_factor = (1.0 + discount_rate) ** period_t
            pv = current_fcf / discount_factor
            projected_fcf.append(current_fcf)
            pv_fcf.append(pv)

        n_years = len(growth_rates)
        terminal_fcf = projected_fcf[-1] * (1.0 + terminal_growth_rate)
        terminal_value = terminal_fcf / (discount_rate - terminal_growth_rate)
        tv_period = (n_years - 0.5) if mid_year else float(n_years)
        pv_terminal_value = terminal_value / ((1.0 + discount_rate) ** tv_period)

        pv_explicit_cf = sum(pv_fcf)

        if cash_flow_type == "FCFF":
            enterprise_value = pv_explicit_cf + pv_terminal_value
            equity_value = enterprise_value - net_debt
        else:  # FCFE
            equity_value = pv_explicit_cf + pv_terminal_value
            enterprise_value = equity_value + net_debt

        fair_value_per_share = equity_value / shares_outstanding
    except (OverflowError, FloatingPointError):
        raise ValueError("DCF projection resulted in arithmetic overflow.")

    if not math.isfinite(fair_value_per_share) or not math.isfinite(equity_value) or not math.isfinite(enterprise_value):
        raise ValueError("DCF projection resulted in arithmetic overflow or non-finite valuation values.")

    formula_desc = (
        "FCFF Model: EV = PV(FCFF) + PV(TV); Equity Value = EV - Net Debt; Fair Value = Equity Value / Shares"
        if cash_flow_type == "FCFF" else
        "FCFE Model: Equity Value = PV(FCFE) + PV(TV); EV = Equity Value + Net Debt; Fair Value = Equity Value / Shares"
    )

    res = {
        "result": {
            "fair_value_per_share": fair_value_per_share,
            "equity_value": equity_value,
            "enterprise_value": enterprise_value,
            "pv_explicit_fcf": pv_explicit_cf,
            "pv_terminal_value": pv_terminal_value,
            "terminal_value": terminal_value,
            "projected_fcf": projected_fcf,
            "cash_flow_type": cash_flow_type,
            "mid_year": mid_year,
            "currency": currency_code,
            "currency_symbol": resolved_symbol,
            "warnings": warnings,
            "negative_fcf_risk": negative_fcf_risk,
            "model_scope": "Constant terminal-growth DCF with fixed share count (excludes dilution and non-controlling interests)."
        },
        "formula": formula_desc,
        "inputs": {
            "base_fcf": base_fcf,
            "growth_rates": list(growth_rates),
            "discount_rate": discount_rate,
            "terminal_growth_rate": terminal_growth_rate,
            "shares_outstanding": shares_outstanding,
            "net_debt": net_debt,
            "cash_flow_type": cash_flow_type,
            "mid_year": mid_year,
            "currency": currency_code,
            "currency_symbol": resolved_symbol,
            "ticker": ticker,
            "period": period,
            "period_end": period_end,
            "source_filing": source_filing
        },
        "formatted": f"Fair Value: {resolved_symbol}{fair_value_per_share:.2f}/share ({currency_code}) [{cash_flow_type}{', Mid-Year' if mid_year else ''}] (Equity Val: {resolved_symbol}{equity_value:,.2f}, EV: {resolved_symbol}{enterprise_value:,.2f})"
    }
    if ledger:
        inputs_dict = {
            "base_fcf": base_fcf,
            "growth_rates": list(growth_rates),
            "discount_rate": discount_rate,
            "terminal_growth_rate": terminal_growth_rate,
            "shares_outstanding": shares_outstanding,
            "net_debt": net_debt,
            "cash_flow_type": cash_flow_type,
            "mid_year": mid_year
        }
        if ticker:
            inputs_dict["ticker"] = ticker
        if period:
            inputs_dict["period"] = period
        if period_end:
            inputs_dict["period_end"] = period_end
        if source_filing:
            inputs_dict["source_filing"] = source_filing

        res["ledger_id"] = ledger.record(
            tool="tools.calc.dcf",
            ticker=ticker,
            period=period,
            period_end=period_end,
            inputs=inputs_dict,
            output=fair_value_per_share,
            raw_value=fair_value_per_share,
            source=source_filing or f"DCF Valuation Model ({cash_flow_type}{', Mid-Year' if mid_year else ''})",
            currency=currency_code,
            notes=f"DCF Fair Value: {resolved_symbol}{fair_value_per_share:.2f} per share" + (" [NEGATIVE_FCF_ALERT]" if negative_fcf_risk else ""),
            source_tag="DCF_CALC"
        )
    return res

def reverse_dcf(
    current_price: float,
    base_fcf: float,
    shares_outstanding: float,
    discount_rate: float,
    terminal_growth_rate: float,
    projection_years: int = 5,
    net_debt: float = 0.0,
    currency: str = "USD",
    currency_symbol: Optional[str] = None,
    ticker: Optional[str] = None,
    period: Optional[str] = None,
    period_end: Optional[str] = None,
    source_filing: Optional[str] = None,
    ledger: Optional[Any] = None
) -> Dict[str, Any]:
    """Calculate the constant annual FCF growth rate implied by the current market price.
    Uses bisection method to solve for implied CAGR and returns explicit solver convergence status.
    """
    for val_name, val in [
        ("current_price", current_price),
        ("base_fcf", base_fcf),
        ("shares_outstanding", shares_outstanding),
        ("discount_rate", discount_rate),
        ("terminal_growth_rate", terminal_growth_rate),
        ("net_debt", net_debt),
    ]:
        if not _is_finite_number(val):
            raise ValueError(f"Input '{val_name}' must be a finite numerical value, got {val}.")

    if discount_rate <= 0.0 or discount_rate > 0.50:
        raise ValueError(f"Discount rate {discount_rate} must be strictly positive and <= 50% (0.50).")
    if terminal_growth_rate < -0.10 or terminal_growth_rate > 0.10:
        raise ValueError(f"Terminal growth rate {terminal_growth_rate} must be between -10% (-0.10) and 10% (0.10).")
    if discount_rate <= terminal_growth_rate:
        raise ValueError("Discount rate must be strictly greater than terminal growth rate.")
    if current_price <= 0 or shares_outstanding <= 0:
        raise ValueError("Current price and shares outstanding must be positive.")
    if not isinstance(projection_years, int) or isinstance(projection_years, bool) or projection_years < 1 or projection_years > 30:
        raise ValueError("Projection horizon must be an integer between 1 and 30 years.")
    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("currency must be a non-empty string.")
    currency_code = currency.strip().upper()
    resolved_symbol = resolve_currency_symbol(currency_code, currency_symbol)

    target_equity_value = current_price * shares_outstanding

    def price_diff(g: float) -> float:
        # DCF valuation with constant growth rate g for projection_years
        growth_rates = [g] * projection_years
        res = dcf(
            base_fcf=base_fcf,
            growth_rates=growth_rates,
            discount_rate=discount_rate,
            terminal_growth_rate=terminal_growth_rate,
            shares_outstanding=shares_outstanding,
            net_debt=net_debt,
            currency=currency_code,
            currency_symbol=resolved_symbol
        )
        return res["result"]["equity_value"] - target_equity_value

    # Initial search range for growth rate
    low = -0.50
    high = 2.00
    warnings: List[str] = []
    iterations_performed = 0

    if base_fcf <= 0:
        implied_g = 0.0
        solver_status = "NON_POSITIVE_BASE_FCF"
        residual = price_diff(0.0)
        warnings.append("NON_POSITIVE_BASE_FCF: Constant-growth reverse DCF cannot uniquely solve implied growth when base_fcf <= 0.")
    else:
        diff_low = price_diff(low)
        diff_high = price_diff(high)

        # Adaptive dynamic bound expansion (elasticity) while keeping dcf() growth_rate bounds valid (<= 5.0)
        expand_iter = 0
        while diff_high < 0 and high < 5.0 and expand_iter < 10:
            high = min(5.0, high * 2.0)
            diff_high = price_diff(high)
            expand_iter += 1

        expand_iter = 0
        while diff_low > 0 and low > -0.90 and expand_iter < 10:
            low = max(-0.90, low - 0.20)
            diff_low = price_diff(low)
            expand_iter += 1

        if diff_low > 0 and diff_high > 0:
            implied_g = low
            solver_status = "BOUND_SATURATED_MIN"
            residual = diff_low
            warnings.append(
                f"BOUND_SATURATED_MIN: Target price {resolved_symbol}{current_price:.2f} implies growth below {low * 100:.1f}%."
            )
        elif diff_low < 0 and diff_high < 0:
            implied_g = high
            solver_status = "BOUND_SATURATED_MAX"
            residual = diff_high
            warnings.append(
                f"BOUND_SATURATED_MAX: Target price {resolved_symbol}{current_price:.2f} implies growth above {high * 100:.1f}%."
            )
        else:
            # Bisection root finding
            solver_status = "UNCONVERGED"
            mid = (low + high) / 2.0
            diff_mid = price_diff(mid)
            for i in range(120):
                iterations_performed = i + 1
                mid = (low + high) / 2.0
                diff_mid = price_diff(mid)
                if abs(diff_mid) < 1e-4 or (high - low) < 1e-6:
                    solver_status = "CONVERGED"
                    break
                if (diff_low * diff_mid) <= 0:
                    high = mid
                    diff_high = diff_mid
                else:
                    low = mid
                    diff_low = diff_mid
            implied_g = mid
            residual = diff_mid
            if solver_status == "UNCONVERGED":
                solver_status = "MAX_ITERATIONS_REACHED"
                warnings.append("MAX_ITERATIONS_REACHED: Bisection solver hit iteration cap before meeting tolerance.")

    converged = solver_status == "CONVERGED"
    saturated = solver_status in ("BOUND_SATURATED_MIN", "BOUND_SATURATED_MAX")
    implied_g_pct = implied_g * 100.0
    res = {
        "result": {
            "implied_growth_rate_pct": implied_g_pct,
            "solver_status": solver_status,
            "converged": converged,
            "saturated": saturated,
            "warnings": warnings,
            "residual": residual,
            "iterations": iterations_performed,
            "search_bounds": [low, high],
            "current_price": current_price,
            "target_equity_value": target_equity_value,
            "projection_years": projection_years,
            "discount_rate": discount_rate,
            "terminal_growth_rate": terminal_growth_rate,
            "currency": currency_code,
            "currency_symbol": resolved_symbol,
            "model_scope": "Constant-CAGR reverse DCF over explicit projection horizon with fixed share count."
        },
        "formula": "Solves for constant CAGR g such that DCF(g, base_fcf, WACC, g_term) == Market Cap + Net Debt",
        "inputs": {
            "current_price": current_price,
            "base_fcf": base_fcf,
            "shares_outstanding": shares_outstanding,
            "discount_rate": discount_rate,
            "terminal_growth_rate": terminal_growth_rate,
            "projection_years": projection_years,
            "net_debt": net_debt,
            "currency": currency_code,
            "currency_symbol": resolved_symbol,
            "ticker": ticker,
            "period": period,
            "period_end": period_end,
            "source_filing": source_filing
        },
        "formatted": f"Implied {projection_years}-Year FCF CAGR: {implied_g_pct:.2f}% [{solver_status}] (at {resolved_symbol}{current_price:.2f}/share {currency_code}, WACC {discount_rate*100:.1f}%, Terminal g {terminal_growth_rate*100:.1f}%)"
    }
    if ledger:
        inputs_dict = {
            "current_price": current_price,
            "base_fcf": base_fcf,
            "shares_outstanding": shares_outstanding,
            "discount_rate": discount_rate,
            "terminal_growth_rate": terminal_growth_rate,
            "projection_years": projection_years,
            "net_debt": net_debt
        }
        if ticker:
            inputs_dict["ticker"] = ticker
        if period:
            inputs_dict["period"] = period
        if period_end:
            inputs_dict["period_end"] = period_end
        if source_filing:
            inputs_dict["source_filing"] = source_filing

        res["ledger_id"] = ledger.record(
            tool="tools.calc.reverse_dcf",
            ticker=ticker,
            period=period,
            period_end=period_end,
            inputs=inputs_dict,
            output=implied_g_pct,
            raw_value=implied_g_pct,
            source=source_filing or f"Reverse DCF Solver ({solver_status})",
            currency=currency_code,
            notes=f"Implied FCF CAGR: {implied_g_pct:.2f}% ({solver_status})",
            source_tag="DCF_CALC"
        )
    return res

def dcf_sensitivity_matrix(
    base_fcf: float,
    growth_rates: List[float],
    discount_rates: List[float],
    terminal_growth_rates: List[float],
    shares_outstanding: float,
    net_debt: float = 0.0,
    cash_flow_type: str = "FCFF",
    mid_year: bool = False,
    currency: str = "USD",
    currency_symbol: Optional[str] = None
) -> Dict[str, Any]:
    """Generates a 2D valuation sensitivity grid (WACC / Discount Rate vs Perpetual Terminal Growth).

    Returns a matrix where each row corresponds to a discount rate and each column
    corresponds to a terminal growth rate, reporting the calculated fair value per share.
    Cells where terminal_growth_rate >= discount_rate are marked as None.
    Strictly validates all financial inputs, prevents key collisions, and surfaces non-singularity errors.
    """
    for name, val in [("base_fcf", base_fcf), ("shares_outstanding", shares_outstanding), ("net_debt", net_debt)]:
        if not _is_finite_number(val):
            raise ValueError(f"Input '{name}' must be a finite numerical value, got {val}.")
    if shares_outstanding <= 0:
        raise ValueError("shares_outstanding must be a strictly positive finite number.")

    if not growth_rates or not isinstance(growth_rates, list):
        raise ValueError("growth_rates projection list cannot be empty and must be a list.")
    for idx, g in enumerate(growth_rates):
        if not _is_finite_number(g):
            raise ValueError(f"growth_rates[{idx}] must be a finite numerical value, got {g}.")

    if not discount_rates or not isinstance(discount_rates, list):
        raise ValueError("discount_rates cannot be empty and must be a list.")
    for idx, r in enumerate(discount_rates):
        if not _is_finite_number(r) or r <= -1.0:
            raise ValueError(f"discount_rates[{idx}] must be a finite number > -1.0, got {r}.")

    if not terminal_growth_rates or not isinstance(terminal_growth_rates, list):
        raise ValueError("terminal_growth_rates cannot be empty and must be a list.")
    for idx, g in enumerate(terminal_growth_rates):
        if not _is_finite_number(g) or g <= -1.0:
            raise ValueError(f"terminal_growth_rates[{idx}] must be a finite number > -1.0, got {g}.")

    if not isinstance(cash_flow_type, str) or cash_flow_type not in ("FCFF", "FCFE"):
        raise ValueError(f"cash_flow_type must be 'FCFF' or 'FCFE', got {cash_flow_type}.")

    if not isinstance(currency, str) or not currency.strip():
        raise ValueError("currency must be a non-empty string.")
    currency_code = currency.strip().upper()
    resolved_symbol = resolve_currency_symbol(currency_code, currency_symbol)

    if len(discount_rates) != len(set(discount_rates)):
        raise ValueError("discount_rates must not contain duplicate values.")
    if len(terminal_growth_rates) != len(set(terminal_growth_rates)):
        raise ValueError("terminal_growth_rates must not contain duplicate values.")

    # Upfront baseline validation of DCF model inputs
    valid_pairs = [(r, g) for r in discount_rates for g in terminal_growth_rates if r > g]
    if valid_pairs:
        test_r, test_g = valid_pairs[0]
        dcf(
            base_fcf=base_fcf,
            growth_rates=growth_rates,
            discount_rate=test_r,
            terminal_growth_rate=test_g,
            shares_outstanding=shares_outstanding,
            net_debt=net_debt,
            cash_flow_type=cash_flow_type,
            mid_year=mid_year,
            currency=currency_code,
            currency_symbol=resolved_symbol
        )

    # Format labels with full collision safety and exact single percent signs
    def make_rate_label(val: float, seen: set) -> str:
        for decimals in (1, 2, 3, 4, 6, 8, 10, 12):
            formatted_num = f"{val * 100:.{decimals}f}".rstrip("0").rstrip(".")
            lbl = f"{formatted_num}%"
            if lbl not in seen:
                seen.add(lbl)
                return lbl
        raise ValueError(f"Sensitivity grid rate {val} collides with another rate in the matrix.")

    seen_r: set = set()
    r_map = {r: make_rate_label(r, seen_r) for r in sorted(discount_rates)}

    seen_g: set = set()
    g_map = {g: make_rate_label(g, seen_g) for g in sorted(terminal_growth_rates)}

    matrix: Dict[str, Dict[str, Optional[float]]] = {}

    for r in sorted(discount_rates):
        r_label = r_map[r]
        matrix[r_label] = {}
        for g in sorted(terminal_growth_rates):
            g_label = g_map[g]
            if g >= r:
                matrix[r_label][g_label] = None
            else:
                res = dcf(
                    base_fcf=base_fcf,
                    growth_rates=growth_rates,
                    discount_rate=r,
                    terminal_growth_rate=g,
                    shares_outstanding=shares_outstanding,
                    net_debt=net_debt,
                    cash_flow_type=cash_flow_type,
                    mid_year=mid_year,
                    currency=currency_code,
                    currency_symbol=resolved_symbol
                )
                matrix[r_label][g_label] = round(res["result"]["fair_value_per_share"], 2)

    return {
        "matrix": matrix,
        "discount_rates": sorted(discount_rates),
        "terminal_growth_rates": sorted(terminal_growth_rates),
        "cash_flow_type": cash_flow_type,
        "mid_year": mid_year,
        "currency": currency_code,
        "currency_symbol": resolved_symbol
    }
