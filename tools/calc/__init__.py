"""
Financial Calculation Toolkit Module
Tested, deterministic financial calculation functions for institutional research agents.
"""

from tools.calc.metrics import (
    yoy_growth,
    cagr,
    margin,
    roic,
    roe,
    free_cash_flow,
    fcf_yield,
    net_debt_to_ebitda,
    interest_coverage,
    cash_conversion,
    enterprise_value,
    ev_multiples
)
from tools.calc.dcf import (
    dcf,
    reverse_dcf,
    dcf_sensitivity_matrix
)
from tools.calc.fx import (
    convert_currency
)
from tools.calc.portfolio_opt import (
    PortfolioQPOptimizer
)
from tools.calc.supply_chain_opt import (
    SupplyChainLogisticsOptimizer
)
from tools.calc.derivatives_math import (
    BlackScholesEngine,
    FuturesCommodityEngine,
    FixedIncomeMacroEngine,
    CryptoDerivativesEngine,
    CrossAssetRiskEngine,
)
from tools.calc.volatility_surface import (
    SABRModel,
    SVIModel,
    VolatilitySurfaceEngine,
)
from tools.calc.walk_forward_backtest import (
    WalkForwardBacktester,
    WalkForwardSplitter,
    AlgoOpportunityScanner,
    calculate_institutional_metrics
)
from tools.calc.cpcv import (
    generate_cpcv_splits,
    compute_deflated_sharpe_ratio,
    compute_pbo,
    compute_factor_alpha,
    stationary_block_bootstrap,
)

__all__ = [
    "yoy_growth",
    "cagr",
    "margin",
    "roic",
    "roe",
    "free_cash_flow",
    "fcf_yield",
    "net_debt_to_ebitda",
    "interest_coverage",
    "cash_conversion",
    "enterprise_value",
    "ev_multiples",
    "dcf",
    "reverse_dcf",
    "dcf_sensitivity_matrix",
    "convert_currency",
    "PortfolioQPOptimizer",
    "SupplyChainLogisticsOptimizer",
    "BlackScholesEngine",
    "FuturesCommodityEngine",
    "FixedIncomeMacroEngine",
    "CryptoDerivativesEngine",
    "CrossAssetRiskEngine",
    "SABRModel",
    "SVIModel",
    "VolatilitySurfaceEngine",
    "WalkForwardBacktester",
    "WalkForwardSplitter",
    "AlgoOpportunityScanner",
    "calculate_institutional_metrics",
    "generate_cpcv_splits",
    "compute_deflated_sharpe_ratio",
    "compute_pbo",
    "compute_factor_alpha",
    "stationary_block_bootstrap",
]

