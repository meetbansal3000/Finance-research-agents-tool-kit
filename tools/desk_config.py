"""
tools/desk_config.py - Validated Desk V2 Institutional Risk Configuration Spine.

Provides a Pydantic-validated configuration schema (`DeskV2Config`) loaded from
`config/desk_v2_config.json` with safe defaults when the config file is absent
and strict paper-by-default trading safety enforcement.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DESK_V2_CONFIG_PATH = PROJECT_ROOT / "config" / "desk_v2_config.json"

_TIME_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: Dict[str, tuple[int, int, DeskV2Config]] = {}


class SleeveConfig(BaseModel):
    """Per-strategy sleeve execution mode and horizon configuration."""

    model_config = ConfigDict(extra="ignore")

    mode: Literal["live", "shadow"] = "live"
    horizon: Literal["intraday", "swing"] = "swing"
    enabled: bool = True


def _default_sleeves() -> Dict[str, SleeveConfig]:
    return {
        "ChartEngine": SleeveConfig(mode="live", horizon="swing", enabled=True),
        "day-trader-skill ORB": SleeveConfig(mode="live", horizon="intraday", enabled=True),
        "Meridian Auto-Pilot": SleeveConfig(mode="live", horizon="swing", enabled=True),
        "Manual": SleeveConfig(mode="live", horizon="swing", enabled=True),
    }


class DeskV2Config(BaseModel):
    """Validated Desk V2 institutional risk, execution, and sleeve configuration."""

    model_config = ConfigDict(extra="ignore")

    schema_version: str = "2.0.0"
    trading_mode: Literal["paper", "live"] = "paper"
    live_trading_enabled: bool = False

    # Core Desk V2 feature flags
    enable_tca_v2: bool = True
    enable_vol_targeted_sizing: bool = True
    enable_sector_beta_caps: bool = True
    enable_shadow_mode: bool = True

    # Calibrated risk & microstructure defaults
    risk_per_trade_nav_pct: float = Field(default=0.0035, gt=0.0, le=0.05)
    max_single_position_pct: float = Field(default=0.08, gt=0.0, le=0.50)
    max_sector_gross_pct: float = Field(default=0.25, gt=0.0, le=1.0)
    max_net_beta_exposure: float = Field(default=0.35, gt=0.0, le=2.0)
    min_short_price_usd: float = Field(default=10.0, ge=0.0, le=500.0)
    min_short_avg_volume: float = Field(default=500_000.0, ge=0.0, le=100_000_000.0)
    max_vol_participation_pct: float = Field(default=0.02, gt=0.0, le=0.50)

    # Sizing, circuit-breaker, and EOD safety parameters
    atr_stop_multiplier: float = Field(default=1.5, gt=0.1, le=10.0)
    min_stop_distance_pct: float = Field(default=0.005, gt=0.0, le=0.25)
    intraday_drawdown_halt_pct: float = Field(default=0.02, gt=0.0, le=0.25)
    daily_closed_trade_anomaly_cap: int = Field(default=40, ge=1, le=500)
    post_exit_cooldown_minutes: int = Field(default=20, ge=0, le=1440)
    max_entries_per_symbol_per_day: int = Field(default=3, ge=1, le=50)
    eod_entry_cutoff_et: str = "15:25"
    enable_macro_regime_gate: bool = True
    macro_regime_action: Literal["block", "scale"] = "scale"
    macro_regime_scale_factor: float = Field(default=0.5, gt=0.0, le=1.0)

    # Intraday ORB pre-trade TCA friction & liquidity guardrails
    enable_orb_friction_guard: bool = True
    orb_max_roundtrip_tca_bps: float = Field(default=25.0, gt=0.0, le=500.0)
    orb_max_friction_reward_pct: float = Field(default=0.25, gt=0.0, le=1.0)
    orb_min_adv_usd: float = Field(default=25_000_000.0, ge=0.0, le=10_000_000_000.0)
    orb_min_net_rr: float = Field(default=1.8, ge=0.5, le=20.0)

    # Quote sanity & microstructure carry defaults
    max_quote_age_seconds: float = Field(default=120.0, gt=0.0, le=86400.0)
    max_tick_jump_pct: float = Field(default=0.15, gt=0.0, le=1.0)
    short_borrow_annual_rate_general: float = Field(default=0.03, ge=0.0, le=2.0)
    short_borrow_annual_rate_htb: float = Field(default=0.12, ge=0.0, le=5.0)
    ssr_drop_threshold_pct: float = Field(default=-0.10, lt=0.0, ge=-0.95)

    # Promotion scorecard & statistical gating
    soak_target_trading_days: int = Field(default=20, ge=1, le=252)
    min_trades_for_stats: int = Field(default=30, ge=5, le=500)
    promotion_min_profit_factor: float = Field(default=1.25, ge=0.0, le=20.0)
    promotion_max_drift_bps: float = Field(default=25.0, ge=0.0, le=500.0)
    promotion_max_daily_drawdown_pct: float = Field(default=0.02, gt=0.0, le=0.25)
    promotion_max_peak_drawdown_pct: float = Field(default=0.06, gt=0.0, le=0.50)

    sleeves: Dict[str, SleeveConfig] = Field(default_factory=_default_sleeves)

    @field_validator("eod_entry_cutoff_et")
    @classmethod
    def _validate_cutoff_hhmm(cls, v: str) -> str:
        clean = str(v or "").strip()
        if not _TIME_HHMM_RE.match(clean):
            raise ValueError(f"eod_entry_cutoff_et must be HH:MM (24h), got {v!r}")
        return clean

    @field_validator("trading_mode", mode="before")
    @classmethod
    def _normalize_trading_mode(cls, v: Any) -> str:
        return str(v or "paper").strip().lower()

    def is_sleeve_shadow(self, signal_source: str) -> bool:
        """Return True if shadow mode is globally enabled and the sleeve is set to shadow."""
        if not self.enable_shadow_mode:
            return False
        sleeve = self.sleeves.get(signal_source)
        return bool(sleeve and sleeve.mode == "shadow")


def validate_desk_v2_config(raw: Optional[Dict[str, Any]]) -> DeskV2Config:
    """Validate a raw dictionary into a `DeskV2Config`, preserving paper-safe defaults."""
    if not raw:
        return DeskV2Config()
    if not isinstance(raw, dict):
        raise ValueError("Desk V2 config payload must be a JSON object.")
    merged = dict(raw)
    if merged.get("trading_mode", "paper") != "paper":
        # Live trading requires explicit dual environment opt-in elsewhere; config stays paper-safe
        merged["trading_mode"] = "paper"
        merged["live_trading_enabled"] = False
    return DeskV2Config.model_validate(merged)


def load_desk_v2_config(
    config_path: Optional[Union[str, Path]] = None,
    *,
    strict: bool = False,
) -> DeskV2Config:
    """
    Load and validate `config/desk_v2_config.json`.
    When `strict=False` (default), missing or malformed config files fall back cleanly
    to validated defaults so fresh clones and cloud boots never crash.
    """
    target = Path(config_path) if config_path is not None else DEFAULT_DESK_V2_CONFIG_PATH
    raw_t = str(target)
    if "\x00" in raw_t:
        if strict:
            raise ValueError("Invalid null byte in config_path")
        return DeskV2Config()
    norm_t = os.path.normpath(os.path.abspath(raw_t))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(norm_t)))
    if not norm_t.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe config path: {norm_t!r}")
    if not os.path.isfile(norm_t):
        with _CONFIG_CACHE_LOCK:
            _CONFIG_CACHE.pop(norm_t, None)
        if strict:
            raise FileNotFoundError(f"Desk V2 config file not found: {norm_t}")
        return DeskV2Config()

    try:
        st = os.stat(norm_t)
        cache_key = (st.st_mtime_ns, st.st_size)
        with _CONFIG_CACHE_LOCK:
            cached = _CONFIG_CACHE.get(norm_t)
            if cached is not None and cached[0] == cache_key[0] and cached[1] == cache_key[1]:
                return cached[2].model_copy(deep=True)
        with open(norm_t, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        cfg = validate_desk_v2_config(raw)
        with _CONFIG_CACHE_LOCK:
            _CONFIG_CACHE[norm_t] = (cache_key[0], cache_key[1], cfg)
        return cfg.model_copy(deep=True)
    except Exception as exc:
        if strict:
            raise
        logger.warning("Failed to load Desk V2 config from %s (%s); using validated defaults.", norm_t, exc)
        return DeskV2Config()


def save_desk_v2_config(
    config: Union[DeskV2Config, Dict[str, Any]],
    config_path: Optional[Union[str, Path]] = None,
) -> Path:
    """Validate and atomically write Desk V2 configuration to JSON."""
    cfg = config if isinstance(config, DeskV2Config) else validate_desk_v2_config(config)
    target = Path(config_path) if config_path is not None else DEFAULT_DESK_V2_CONFIG_PATH
    raw_t = str(target)
    if "\x00" in raw_t:
        raise ValueError("Invalid null byte in config_path")
    target_path = os.path.normpath(os.path.abspath(raw_t))
    base_dir = os.path.normpath(os.path.abspath(os.path.dirname(target_path)))
    if not target_path.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe config path outside base directory: {target_path!r}")
    os.makedirs(base_dir, exist_ok=True)
    target_name = os.path.basename(target_path)
    tmp_path = os.path.normpath(
        os.path.abspath(os.path.join(base_dir, f"{target_name}.tmp.{os.getpid()}.{threading.get_ident()}"))
    )
    if not tmp_path.startswith(base_dir + os.sep):
        raise ValueError(f"Unsafe temp config path outside base directory: {tmp_path!r}")
    payload = cfg.model_dump(mode="json")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, indent=2) + "\n")
    os.replace(tmp_path, target_path)
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE.pop(target_path, None)
    return Path(target_path)
