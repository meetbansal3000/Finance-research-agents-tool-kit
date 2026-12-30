"""
tools/tca_model.py - Institutional Transaction Cost Analysis v2 (TCA v2).

Provides realistic microstructure friction modeling gated by `enable_tca_v2`:
1. Tiered bid-ask half-spread crossing cost (uses live quote spread when available,
   otherwise price & ADV liquidity tier fallback with higher friction on sub-$10/illiquid shares).
2. 1-minute volume participation market impact slippage when order size exceeds
   `max_vol_participation_pct` of recent 1-minute volume.
3. Short-borrow fee accrual (general collateral vs HTB) and Short Sale Restriction (SSR / uptick)
   risk flagging on sharp down-movers.
4. Itemized trade P&L breakdown: `gross_pnl`, `spread_cost`, `slippage_cost`,
   `borrow_cost`, `entry_tca_friction_usd`, `exit_tca_friction_usd`, and `net_pnl`.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional

from tools.broker_client import ExecutionCostModel
from tools.desk_config import DeskV2Config, load_desk_v2_config


class TCAModelV2:
    """Institutional microstructure TCA v2 engine."""

    MINUTES_PER_EQUITY_SESSION = 390.0

    @classmethod
    def classify_liquidity_tier(
        cls,
        *,
        asset_class: str,
        price: float,
        average_daily_volume: float,
    ) -> Dict[str, Any]:
        """
        Determine liquidity tier and fallback full bid-ask spread (in bps)
        and impact multiplier.
        """
        ac = (asset_class or "Equities").strip().capitalize()
        px = max(0.01, float(price))
        adv = max(100.0, float(average_daily_volume))
        dollar_vol = px * adv

        if ac == "Options":
            return {"tier": "OPTIONS_STD", "full_spread_bps": 10.0, "impact_mult": 1.15}
        if ac == "Futures":
            return {"tier": "FUTURES_LIQUID", "full_spread_bps": 2.0, "impact_mult": 0.75}
        if ac == "Crypto":
            return {"tier": "CRYPTO_SPOT", "full_spread_bps": 10.0, "impact_mult": 1.10}

        if px < 10.0 or adv < 150_000.0 or dollar_vol < 1_000_000.0:
            return {"tier": "SUB10_ILLIQUID", "full_spread_bps": 45.0, "impact_mult": 1.85}
        if px >= 50.0 and adv >= 1_000_000.0 and dollar_vol >= 100_000_000.0:
            return {"tier": "LARGE_CAP_LIQUID", "full_spread_bps": 3.0, "impact_mult": 0.85}
        if px >= 20.0 and adv >= 500_000.0 and dollar_vol >= 50_000_000.0:
            return {"tier": "MID_CAP_LIQUID", "full_spread_bps": 6.0, "impact_mult": 1.00}
        return {"tier": "STANDARD_EQUITY", "full_spread_bps": 12.0, "impact_mult": 1.20}

    @classmethod
    def calculate_execution_costs(
        cls,
        *,
        asset_class: str,
        side: str,
        quantity: float,
        price: float,
        daily_volatility_pct: float = 1.80,
        average_daily_volume: float = 500_000.0,
        recent_1m_volume: Optional[float] = None,
        live_bid: Optional[float] = None,
        live_ask: Optional[float] = None,
        bid_ask_spread_pct: Optional[float] = None,
        intraday_change_pct: Optional[float] = None,
        is_htb: bool = False,
        is_maker: bool = False,
        config: Optional[DeskV2Config] = None,
        market_region: Optional[str] = None,
        symbol: Optional[str] = None,
        is_intraday: bool = False,
    ) -> Dict[str, Any]:
        """
        Compute TCA v2 spread, market-impact slippage, fees, and short/SSR diagnostics.
        Returns a superset of `ExecutionCostModel.calculate_execution_costs` keys for
        100% backward compatibility.
        """
        cfg = config or load_desk_v2_config()
        qty = abs(float(quantity))
        px = max(0.01, float(price))
        clean_side = (side or "BUY").strip().upper()
        clean_asset = (asset_class or "Equities").strip().capitalize()
        notional_value = qty * px
        adv = max(100.0, float(average_daily_volume or 500_000.0))

        # 1. Regulatory & Exchange Fees (reuse canonical schedules)
        commission_fees = 0.0
        if clean_asset == "Options":
            fcfg = ExecutionCostModel.FEE_SCHEDULES["Options"]
            commission_fees = qty * (
                fcfg["commission_per_contract"]
                + fcfg["occ_clearing_per_contract"]
                + fcfg["exchange_fee_per_contract"]
            )
        elif clean_asset == "Futures":
            fcfg = ExecutionCostModel.FEE_SCHEDULES["Futures"]
            commission_fees = qty * (
                fcfg["cme_exchange_fee_per_contract"]
                + fcfg["nfa_regulatory_per_contract"]
                + fcfg["broker_clearing_per_contract"]
            )
        elif clean_asset == "Crypto":
            fcfg = ExecutionCostModel.FEE_SCHEDULES["Crypto"]
            fee_pct = fcfg["maker_fee_pct"] if is_maker else fcfg["taker_fee_pct"]
            commission_fees = notional_value * (fee_pct / 100.0)
        else:
            from tools.market_calendar import is_indian_market_symbol
            eff_region = (market_region or "").strip().upper()
            if not eff_region and symbol and is_indian_market_symbol(symbol):
                eff_region = "IN"
            if eff_region == "IN":
                commission_fees = ExecutionCostModel.calculate_indian_equity_fees(
                    side=clean_side,
                    notional_inr=notional_value,
                    is_intraday=is_intraday,
                )
            else:
                fcfg = ExecutionCostModel.FEE_SCHEDULES["Equities"]
                if clean_side == "SELL":
                    commission_fees = (notional_value * fcfg["regulatory_sec_fee_pct"]) + (
                        qty * fcfg["finra_taf_per_share"]
                    )

        # 2. Tiered / Live Half-Spread Crossing Cost
        tier_info = cls.classify_liquidity_tier(
            asset_class=clean_asset,
            price=px,
            average_daily_volume=adv,
        )
        spread_source = "tiered_fallback"
        if live_bid is not None and live_ask is not None and live_bid > 0 and live_ask >= live_bid:
            mid = (float(live_bid) + float(live_ask)) / 2.0
            full_spread_bps = max(1.0, ((float(live_ask) - float(live_bid)) / max(0.01, mid)) * 10000.0)
            spread_source = "live_quote"
        elif bid_ask_spread_pct is not None and float(bid_ask_spread_pct) > 0:
            full_spread_bps = float(bid_ask_spread_pct) * 100.0
            spread_source = "explicit_spread"
        else:
            full_spread_bps = float(tier_info["full_spread_bps"])

        half_spread_dec = (full_spread_bps / 2.0) / 10000.0
        spread_cost = 0.0 if is_maker else (notional_value * half_spread_dec)

        # 3. Almgren-Chriss ADV Impact + 1-Minute Volume Participation Slippage
        sigma_dec = max(0.002, float(daily_volatility_pct) / 100.0)
        adv_participation = qty / adv
        base_impact_dec = 0.35 * sigma_dec * math.sqrt(min(0.25, adv_participation)) * float(tier_info["impact_mult"])

        est_1m_vol = (
            float(recent_1m_volume)
            if (recent_1m_volume is not None and float(recent_1m_volume) > 0)
            else max(100.0, adv / cls.MINUTES_PER_EQUITY_SESSION)
        )
        participation_1m = qty / max(1.0, est_1m_vol)
        max_part = float(cfg.max_vol_participation_pct)
        participation_breach = participation_1m > max_part
        excess_part_dec = 0.0
        if participation_breach:
            excess = min(2.0, participation_1m - max_part)
            excess_part_dec = 0.75 * sigma_dec * math.sqrt(excess) * float(tier_info["impact_mult"])

        # 4. Short Borrow Rate & SSR / Uptick Risk
        ssr_triggered = False
        ssr_warning = ""
        ssr_penalty_dec = 0.0
        borrow_rate_annual = 0.0
        est_daily_borrow_usd = 0.0
        if clean_side == "SELL" and clean_asset == "Equities":
            htb_flag = bool(is_htb or tier_info["tier"] == "SUB10_ILLIQUID")
            borrow_rate_annual = (
                float(cfg.short_borrow_annual_rate_htb)
                if htb_flag
                else float(cfg.short_borrow_annual_rate_general)
            )
            est_daily_borrow_usd = round(notional_value * (borrow_rate_annual / 360.0), 4)
            if intraday_change_pct is not None and float(intraday_change_pct) <= float(cfg.ssr_drop_threshold_pct):
                ssr_triggered = True
                ssr_warning = (
                    f"SSR_UPTICK_RULE_RISK: Intraday move {float(intraday_change_pct) * 100:.1f}% "
                    f"<= {float(cfg.ssr_drop_threshold_pct) * 100:.1f}% threshold."
                )
                ssr_penalty_dec = 0.0010  # 10 bps execution drag under uptick restriction

        total_impact_dec = base_impact_dec + excess_part_dec + ssr_penalty_dec
        slippage_per_share = px * total_impact_dec
        slippage_cost = qty * slippage_per_share

        total_friction_usd = commission_fees + spread_cost + slippage_cost
        friction_bps = (total_friction_usd / notional_value) * 10000.0 if notional_value > 0 else 0.0

        spread_per_share = (spread_cost / qty) if qty > 0 else 0.0
        if clean_side == "BUY":
            effective_price = px + spread_per_share + slippage_per_share
        else:
            effective_price = max(0.01, px - spread_per_share - slippage_per_share)

        return {
            "model_version": "tca_v2",
            "asset_class": clean_asset,
            "side": clean_side,
            "quantity": qty,
            "benchmark_price": round(px, 4),
            "effective_price": round(effective_price, 4),
            "notional_usd": round(notional_value, 2),
            "liquidity_tier": tier_info["tier"],
            "spread_source": spread_source,
            "full_spread_bps": round(full_spread_bps, 2),
            "participation_1m_pct": round(participation_1m * 100.0, 2),
            "participation_breach": participation_breach,
            "commission_and_clearing_fees_usd": round(commission_fees, 2),
            "half_spread_cost_usd": round(spread_cost, 2),
            "market_impact_slippage_usd": round(slippage_cost, 2),
            "total_friction_usd": round(total_friction_usd, 2),
            "friction_basis_points": round(friction_bps, 2),
            "effective_price_drift_pct": round(abs((effective_price - px) / px) * 100.0, 4),
            "short_borrow_annual_rate": round(borrow_rate_annual, 4),
            "estimated_daily_borrow_cost_usd": round(est_daily_borrow_usd, 4),
            "ssr_triggered": ssr_triggered,
            "ssr_warning": ssr_warning,
        }

    @staticmethod
    def accrue_short_borrow_cost(
        notional_usd: float,
        days: float = 1.0,
        annual_borrow_rate: float = 0.03,
    ) -> float:
        """Compute short borrow financing cost for `days` at `annual_borrow_rate` (360-day basis)."""
        if notional_usd <= 0 or days <= 0 or annual_borrow_rate <= 0:
            return 0.0
        return round(float(notional_usd) * (float(annual_borrow_rate) / 360.0) * float(days), 2)

    @staticmethod
    def compute_trade_pnl_breakdown(
        *,
        side: str,
        quantity: float,
        multiplier: float,
        benchmark_entry_price: float,
        benchmark_exit_price: float,
        entry_tca: Optional[Dict[str, Any]] = None,
        exit_tca: Optional[Dict[str, Any]] = None,
        borrow_cost: float = 0.0,
    ) -> Dict[str, float]:
        """
        Compute itemized gross-to-net P&L attribution across entry, exit, and carry:
          net_pnl = gross_pnl - entry_tca_friction_usd - exit_tca_friction_usd - borrow_cost
        """
        qty = abs(float(quantity))
        mult = float(multiplier or 1.0)
        b_in = float(benchmark_entry_price)
        b_out = float(benchmark_exit_price)
        clean_side = (side or "BUY").strip().upper()

        if clean_side == "BUY":
            gross_pnl = (b_out - b_in) * qty * mult
        else:
            gross_pnl = (b_in - b_out) * qty * mult

        e_in = entry_tca or {}
        e_out = exit_tca or {}

        spread_cost = float(e_in.get("half_spread_cost_usd", 0.0) or 0.0) + float(
            e_out.get("half_spread_cost_usd", 0.0) or 0.0
        )
        slippage_cost = float(e_in.get("market_impact_slippage_usd", 0.0) or 0.0) + float(
            e_out.get("market_impact_slippage_usd", 0.0) or 0.0
        )
        commission_cost = float(e_in.get("commission_and_clearing_fees_usd", 0.0) or 0.0) + float(
            e_out.get("commission_and_clearing_fees_usd", 0.0) or 0.0
        )
        entry_friction = float(e_in.get("total_friction_usd", 0.0) or 0.0)
        exit_friction = float(e_out.get("total_friction_usd", 0.0) or 0.0)
        borrow = float(borrow_cost or 0.0)

        net_pnl = gross_pnl - entry_friction - exit_friction - borrow
        return {
            "gross_pnl": round(gross_pnl, 2),
            "spread_cost": round(spread_cost, 2),
            "slippage_cost": round(slippage_cost, 2),
            "commission_cost": round(commission_cost, 2),
            "borrow_cost": round(borrow, 2),
            "entry_tca_friction_usd": round(entry_friction, 2),
            "exit_tca_friction_usd": round(exit_friction, 2),
            "total_tca_friction_usd": round(entry_friction + exit_friction + borrow, 2),
            "net_pnl": round(net_pnl, 2),
        }
