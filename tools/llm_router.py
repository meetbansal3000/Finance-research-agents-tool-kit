"""
tools/llm_router.py - Multi-Provider AI Router with Automatic Token/Quota Failover

Supports both text reasoning and Vision-LLM (image + text) calls across pluggable
providers:
  - nvidia: NVIDIA NIM OpenAI-compatible endpoint (reuses NVIDIA_API_KEY / NVIDIA_API_KEYS)
  - gemini: Google Gen AI SDK (`google-genai`, reuses GEMINI_API_KEY / GOOGLE_API_KEY)
  - openrouter: OpenRouter OpenAI-compatible endpoint (OPENROUTER_API_KEY)
  - openai: OpenAI endpoint (OPENAI_API_KEY)
  - custom_openai: Any OpenAI-compatible endpoint (CUSTOM_LLM_BASE_URL / CUSTOM_LLM_API_KEY)

Detects token/quota exhaustion (HTTP 429, HTTP 402, ResourceExhausted,
insufficient_quota, rate_limit_exceeded, context_length_exceeded), timeouts,
and 5xx errors; places the failed provider in timed cooldown (15 min for
quota/429, 2 min for transient 5xx/timeouts), logs the handoff, and retries
on the next configured provider.

If all providers are exhausted or unconfigured, returns a structured
`quant_only_fallback` response so the application never crashes.
"""

from __future__ import annotations

import base64
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except Exception:
    pass

logger = logging.getLogger(__name__)

DEFAULT_PROVIDER_PRIORITY: List[str] = [
    "nvidia",
    "gemini",
    "openrouter",
    "custom_openai",
]

QUOTA_COOLDOWN_SECONDS: float = 15 * 60.0  # 15 minutes
TRANSIENT_COOLDOWN_SECONDS: float = 2 * 60.0  # 2 minutes

DEFAULT_NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NVIDIA_TEXT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_NVIDIA_VISION_MODEL = "moonshotai/kimi-k3.1-pro"

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "nvidia/llama-3.1-nemotron-70b-instruct:free"

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


def _is_truthy(val: Optional[str], default: bool = False) -> bool:
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def enforce_paper_safety_env() -> Dict[str, Any]:
    """Return safety flags ensuring paper-only defaults are respected."""
    trading_mode = (os.environ.get("TRADING_MODE") or "paper").strip().lower()
    live_enabled = _is_truthy(os.environ.get("LIVE_TRADING_ENABLED"), default=False)
    return {
        "trading_mode": trading_mode if trading_mode == "paper" else "paper",
        "live_trading_enabled": False if trading_mode == "paper" else live_enabled,
        "paper_only_enforced": trading_mode == "paper" and not live_enabled,
    }


def _classify_provider_error(exc: Exception) -> str:
    """
    Classify an exception into:
      - "quota": 429 / 402 / ResourceExhausted / insufficient_quota / rate_limit_exceeded / context_length_exceeded
      - "transient": 5xx / timeout / connection error
      - "other": unrecoverable or client error (still fails over in router)
    """
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code is None:
        resp = getattr(exc, "response", None)
        if resp is not None:
            status_code = getattr(resp, "status_code", None)

    msg = str(exc or "").lower()

    if status_code in (402, 429):
        return "quota"
    quota_tokens = (
        "429",
        "402",
        "resourceexhausted",
        "resource_exhausted",
        "insufficient_quota",
        "rate_limit_exceeded",
        "rate limit",
        "quota",
        "context_length_exceeded",
        "tokens per min",
        "too many requests",
    )
    if any(tok in msg for tok in quota_tokens):
        return "quota"

    if isinstance(status_code, int) and 500 <= status_code < 600:
        return "transient"
    transient_tokens = (
        "500",
        "502",
        "503",
        "504",
        "timeout",
        "timed out",
        "deadline",
        "temporarily unavailable",
        "connection error",
        "connection reset",
        "service unavailable",
    )
    if any(tok in msg for tok in transient_tokens):
        return "transient"

    return "other"


@dataclass
class ProviderStats:
    provider: str
    calls: int = 0
    successes: int = 0
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: Optional[str] = None
    last_error_kind: Optional[str] = None
    last_model: Optional[str] = None
    last_used_ts: Optional[float] = None


@dataclass
class FailoverEvent:
    timestamp: float
    from_provider: str
    to_provider: Optional[str]
    reason: str
    error_kind: str
    cooldown_seconds: float


@dataclass
class ProviderConfig:
    name: str
    api_key: str
    base_url: str = ""
    text_model: str = ""
    vision_model: str = ""
    fallback_model: str = ""
    extra_keys: List[str] = field(default_factory=list)

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key or self.extra_keys)


class LLMRouter:
    """
    Multi-provider text + Vision-LLM router with automatic cooldown & failover.
    """

    def __init__(
        self,
        provider_priority: Optional[Sequence[str]] = None,
        quota_cooldown_seconds: float = QUOTA_COOLDOWN_SECONDS,
        transient_cooldown_seconds: float = TRANSIENT_COOLDOWN_SECONDS,
        timeout_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        provider_invokers: Optional[Dict[str, Callable[..., Dict[str, Any]]]] = None,
    ) -> None:
        self.provider_priority: List[str] = [
            p.strip().lower()
            for p in (provider_priority or DEFAULT_PROVIDER_PRIORITY)
            if p and p.strip()
        ]
        self.quota_cooldown_seconds = float(quota_cooldown_seconds)
        self.transient_cooldown_seconds = float(transient_cooldown_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._stats: Dict[str, ProviderStats] = {
            p: ProviderStats(provider=p) for p in self.provider_priority
        }
        self._failover_history: List[FailoverEvent] = []
        self._active_provider: Optional[str] = None
        # Optional dependency injection for unit tests
        self._custom_invokers: Dict[str, Callable[..., Dict[str, Any]]] = dict(
            provider_invokers or {}
        )

    def set_provider_priority(self, priority: Sequence[str]) -> None:
        cleaned = [p.strip().lower() for p in priority if p and p.strip()]
        if not cleaned:
            return
        with self._lock:
            self.provider_priority = cleaned
            for p in cleaned:
                if p not in self._stats:
                    self._stats[p] = ProviderStats(provider=p)

    def _load_provider_config(self, provider: str) -> ProviderConfig:
        p = provider.lower()
        if p == "nvidia":
            keys: List[str] = []
            raw_multi = os.environ.get("NVIDIA_API_KEYS", "")
            for k in raw_multi.split(","):
                ks = k.strip()
                if ks and ks not in keys:
                    keys.append(ks)
            single = (
                os.environ.get("NVIDIA_API_KEY")
                or os.environ.get("NVAPI_KEY")
                or ""
            ).strip()
            if single and single not in keys:
                keys.insert(0, single)
            return ProviderConfig(
                name="nvidia",
                api_key=keys[0] if keys else "",
                extra_keys=keys,
                base_url=(
                    os.environ.get("NVIDIA_BASE_URL") or DEFAULT_NVIDIA_BASE_URL
                ).rstrip("/"),
                text_model=(
                    os.environ.get("NVIDIA_MODEL") or DEFAULT_NVIDIA_TEXT_MODEL
                ).strip(),
                vision_model=(
                    os.environ.get("NVIDIA_VISION_MODEL")
                    or DEFAULT_NVIDIA_VISION_MODEL
                ).strip(),
            )

        if p == "gemini":
            key = (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or ""
            ).strip()
            primary_model = (
                os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
            ).strip()
            fallback_model = (
                os.environ.get("GEMINI_FALLBACK_MODEL")
                or DEFAULT_GEMINI_FALLBACK_MODEL
            ).strip()
            vision_model = (
                os.environ.get("GEMINI_VISION_MODEL") or primary_model
            ).strip()
            return ProviderConfig(
                name="gemini",
                api_key=key,
                text_model=primary_model,
                vision_model=vision_model,
                fallback_model=fallback_model,
            )

        if p == "openrouter":
            key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
            model = (
                os.environ.get("OPENROUTER_MODEL") or DEFAULT_OPENROUTER_MODEL
            ).strip()
            vision_model = (
                os.environ.get("OPENROUTER_VISION_MODEL") or model
            ).strip()
            return ProviderConfig(
                name="openrouter",
                api_key=key,
                base_url=(
                    os.environ.get("OPENROUTER_BASE_URL")
                    or DEFAULT_OPENROUTER_BASE_URL
                ).rstrip("/"),
                text_model=model,
                vision_model=vision_model,
            )

        if p == "openai":
            key = (os.environ.get("OPENAI_API_KEY") or "").strip()
            model = (
                os.environ.get("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
            ).strip()
            return ProviderConfig(
                name="openai",
                api_key=key,
                base_url=(
                    os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL
                ).rstrip("/"),
                text_model=model,
                vision_model=(os.environ.get("OPENAI_VISION_MODEL") or model).strip(),
            )

        if p == "custom_openai":
            base_url = (
                os.environ.get("CUSTOM_LLM_BASE_URL")
                or os.environ.get("VERCEL_AI_GATEWAY_BASE_URL")
                or ""
            ).strip().rstrip("/")
            key = (
                os.environ.get("CUSTOM_LLM_API_KEY")
                or os.environ.get("AI_GATEWAY_API_KEY")
                or ""
            ).strip()
            model = (
                os.environ.get("CUSTOM_LLM_MODEL")
                or os.environ.get("VERCEL_FREE_MODEL")
                or DEFAULT_OPENAI_MODEL
            ).strip()
            return ProviderConfig(
                name="custom_openai",
                api_key=key if base_url else "",
                base_url=base_url,
                text_model=model,
                vision_model=(
                    os.environ.get("CUSTOM_LLM_VISION_MODEL") or model
                ).strip(),
            )

        return ProviderConfig(name=p, api_key="")

    def _is_in_cooldown(self, provider: str, now_mono: float) -> float:
        with self._lock:
            st = self._stats.get(provider)
            if not st:
                return 0.0
            remaining = st.cooldown_until - now_mono
            if remaining <= 0:
                st.cooldown_until = 0.0
                return 0.0
            return remaining

    def _record_success(self, provider: str, model: str) -> None:
        with self._lock:
            st = self._stats.setdefault(provider, ProviderStats(provider=provider))
            st.calls += 1
            st.successes += 1
            st.cooldown_until = 0.0
            st.last_error = None
            st.last_error_kind = None
            st.last_model = model
            st.last_used_ts = self._wall_clock()
            self._active_provider = provider

    def _record_failure(
        self,
        provider: str,
        exc: Exception,
        next_provider: Optional[str],
    ) -> float:
        kind = _classify_provider_error(exc)
        if kind == "quota":
            cooldown = self.quota_cooldown_seconds
        elif kind == "transient":
            cooldown = self.transient_cooldown_seconds
        else:
            cooldown = self.transient_cooldown_seconds

        now_mono = self._clock()
        err_msg = str(exc)
        with self._lock:
            st = self._stats.setdefault(provider, ProviderStats(provider=provider))
            st.calls += 1
            st.failures += 1
            st.cooldown_until = now_mono + cooldown
            st.last_error = err_msg[:300]
            st.last_error_kind = kind
            st.last_used_ts = self._wall_clock()
            self._failover_history.append(
                FailoverEvent(
                    timestamp=self._wall_clock(),
                    from_provider=provider,
                    to_provider=next_provider,
                    reason=err_msg[:200],
                    error_kind=kind,
                    cooldown_seconds=cooldown,
                )
            )
            if len(self._failover_history) > 100:
                self._failover_history = self._failover_history[-100:]

        logger.warning(
            "LLM provider '%s' failed (%s: %s). Cooldown %.0fs; failing over to '%s'.",
            provider,
            kind,
            err_msg[:160],
            cooldown,
            next_provider or "quant_only_fallback",
        )
        return cooldown

    def _call_openai_compatible(
        self,
        cfg: ProviderConfig,
        prompt: str,
        system_prompt: Optional[str],
        image_bytes: Optional[bytes],
        image_mime_type: str,
        temperature: float,
        max_tokens: int,
        model_override: Optional[str],
    ) -> Dict[str, Any]:
        from openai import OpenAI

        model = model_override or (cfg.vision_model if image_bytes else cfg.text_model)
        client = OpenAI(
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            timeout=self.timeout_seconds,
        )
        messages: List[Dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        if image_bytes is not None:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            user_content: Any = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{image_mime_type};base64,{b64}"},
                },
            ]
        else:
            user_content = prompt

        messages.append({"role": "user", "content": user_content})
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        content = ""
        if resp and getattr(resp, "choices", None):
            msg_obj = resp.choices[0].message
            content = str(getattr(msg_obj, "content", "") or "").strip()
        return {
            "content": content,
            "model": model,
            "provider": cfg.name,
        }

    def _call_gemini(
        self,
        cfg: ProviderConfig,
        prompt: str,
        system_prompt: Optional[str],
        image_bytes: Optional[bytes],
        image_mime_type: str,
        temperature: float,
        max_tokens: int,
        model_override: Optional[str],
    ) -> Dict[str, Any]:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=cfg.api_key,
            http_options=types.HttpOptions(timeout=int(self.timeout_seconds * 1000)),
        )
        candidate_models = []
        primary = model_override or (cfg.vision_model if image_bytes else cfg.text_model)
        if primary:
            candidate_models.append(primary)
        if cfg.fallback_model and cfg.fallback_model not in candidate_models:
            candidate_models.append(cfg.fallback_model)

        contents: List[Any] = []
        if image_bytes is not None:
            contents.append(
                types.Part.from_bytes(data=image_bytes, mime_type=image_mime_type)
            )
        full_prompt = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
        contents.append(full_prompt)

        config = types.GenerateContentConfig(
            temperature=temperature,
            max_output_tokens=max_tokens,
        )

        last_err: Optional[Exception] = None
        for model_name in candidate_models:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                text = str(getattr(resp, "text", "") or "").strip()
                return {
                    "content": text,
                    "model": model_name,
                    "provider": "gemini",
                }
            except Exception as exc:
                last_err = exc
                # If model not found (404), try fallback model before failing over provider
                err_low = str(exc).lower()
                if "404" in err_low or "not found" in err_low:
                    continue
                raise

        if last_err is not None:
            raise last_err
        raise RuntimeError("No Gemini candidate models configured.")

    def _invoke_provider(
        self,
        provider: str,
        cfg: ProviderConfig,
        prompt: str,
        system_prompt: Optional[str],
        image_bytes: Optional[bytes],
        image_mime_type: str,
        temperature: float,
        max_tokens: int,
        model_override: Optional[str],
    ) -> Dict[str, Any]:
        if provider in self._custom_invokers:
            return self._custom_invokers[provider](
                cfg=cfg,
                prompt=prompt,
                system_prompt=system_prompt,
                image_bytes=image_bytes,
                image_mime_type=image_mime_type,
                temperature=temperature,
                max_tokens=max_tokens,
                model_override=model_override,
            )

        if provider == "gemini":
            return self._call_gemini(
                cfg=cfg,
                prompt=prompt,
                system_prompt=system_prompt,
                image_bytes=image_bytes,
                image_mime_type=image_mime_type,
                temperature=temperature,
                max_tokens=max_tokens,
                model_override=model_override,
            )

        return self._call_openai_compatible(
            cfg=cfg,
            prompt=prompt,
            system_prompt=system_prompt,
            image_bytes=image_bytes,
            image_mime_type=image_mime_type,
            temperature=temperature,
            max_tokens=max_tokens,
            model_override=model_override,
        )

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        image_mime_type: str = "image/png",
        temperature: float = 0.2,
        max_tokens: int = 1024,
        provider_priority: Optional[Sequence[str]] = None,
        model_overrides: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """
        Execute a text or Vision-LLM request across configured providers with
        automatic failover and cooldowns. Never raises on provider exhaustion;
        returns `quant_only_fallback` instead.
        """
        order = [
            p.strip().lower()
            for p in (provider_priority or self.provider_priority)
            if p and p.strip()
        ]
        now_mono = self._clock()
        attempted: List[str] = []
        skipped_cooldown: Dict[str, float] = {}
        unconfigured: List[str] = []
        errors: Dict[str, str] = {}

        eligible: List[tuple[str, ProviderConfig]] = []
        for prov in order:
            cfg = self._load_provider_config(prov)
            if prov not in self._custom_invokers and not cfg.is_configured:
                unconfigured.append(prov)
                continue
            rem = self._is_in_cooldown(prov, now_mono)
            if rem > 0:
                skipped_cooldown[prov] = round(rem, 2)
                continue
            eligible.append((prov, cfg))

        for idx, (prov, cfg) in enumerate(eligible):
            next_prov = eligible[idx + 1][0] if idx + 1 < len(eligible) else None
            attempted.append(prov)
            model_override = (model_overrides or {}).get(prov)
            try:
                res = self._invoke_provider(
                    provider=prov,
                    cfg=cfg,
                    prompt=prompt,
                    system_prompt=system_prompt,
                    image_bytes=image_bytes,
                    image_mime_type=image_mime_type,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    model_override=model_override,
                )
                used_model = str(
                    res.get("model")
                    or model_override
                    or (cfg.vision_model if image_bytes else cfg.text_model)
                )
                self._record_success(prov, used_model)
                return {
                    "ok": True,
                    "status": "OK",
                    "mode": "vision" if image_bytes is not None else "text",
                    "provider": prov,
                    "model": used_model,
                    "content": str(res.get("content") or ""),
                    "attempted_providers": attempted,
                    "skipped_cooldown": skipped_cooldown,
                    "unconfigured_providers": unconfigured,
                    "quant_only_fallback": False,
                }
            except Exception as exc:
                errors[prov] = str(exc)[:300]
                self._record_failure(prov, exc, next_prov)

        return {
            "ok": False,
            "status": "quant_only_fallback",
            "mode": "vision" if image_bytes is not None else "text",
            "provider": "quant_only_fallback",
            "model": "deterministic_quant",
            "content": "",
            "attempted_providers": attempted,
            "skipped_cooldown": skipped_cooldown,
            "unconfigured_providers": unconfigured,
            "errors": errors,
            "quant_only_fallback": True,
            "reason": "All configured LLM providers are exhausted, in cooldown, or unconfigured.",
        }

    def generate_text(
        self,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        provider_priority: Optional[Sequence[str]] = None,
        model_overrides: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        return self.generate(
            prompt,
            system_prompt=system_prompt,
            image_bytes=None,
            temperature=temperature,
            max_tokens=max_tokens,
            provider_priority=provider_priority,
            model_overrides=model_overrides,
        )

    def generate_vision(
        self,
        prompt: str,
        image_bytes: bytes,
        *,
        image_mime_type: str = "image/png",
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        provider_priority: Optional[Sequence[str]] = None,
        model_overrides: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        return self.generate(
            prompt,
            system_prompt=system_prompt,
            image_bytes=image_bytes,
            image_mime_type=image_mime_type,
            temperature=temperature,
            max_tokens=max_tokens,
            provider_priority=provider_priority,
            model_overrides=model_overrides,
        )

    def get_provider_health(self) -> Dict[str, Any]:
        """Return active provider, cooldown remaining, call counts, and failover history."""
        now_mono = self._clock()
        with self._lock:
            providers_info: Dict[str, Dict[str, Any]] = {}
            for prov in self.provider_priority:
                st = self._stats.get(prov) or ProviderStats(provider=prov)
                cfg = self._load_provider_config(prov)
                rem = max(0.0, st.cooldown_until - now_mono) if st.cooldown_until > 0 else 0.0
                providers_info[prov] = {
                    "configured": bool(cfg.is_configured or prov in self._custom_invokers),
                    "in_cooldown": rem > 0,
                    "cooldown_remaining_seconds": round(rem, 2),
                    "calls": st.calls,
                    "successes": st.successes,
                    "failures": st.failures,
                    "last_error": st.last_error,
                    "last_error_kind": st.last_error_kind,
                    "last_model": st.last_model,
                }
            history = [
                {
                    "timestamp": ev.timestamp,
                    "from_provider": ev.from_provider,
                    "to_provider": ev.to_provider,
                    "reason": ev.reason,
                    "error_kind": ev.error_kind,
                    "cooldown_seconds": ev.cooldown_seconds,
                }
                for ev in self._failover_history
            ]
            return {
                "active_provider": self._active_provider,
                "provider_priority": list(self.provider_priority),
                "providers": providers_info,
                "failover_history": history,
            }


_DEFAULT_ROUTER: Optional[LLMRouter] = None
_DEFAULT_ROUTER_LOCK = threading.Lock()


def get_llm_router() -> LLMRouter:
    global _DEFAULT_ROUTER
    with _DEFAULT_ROUTER_LOCK:
        if _DEFAULT_ROUTER is None:
            _DEFAULT_ROUTER = LLMRouter()
        return _DEFAULT_ROUTER


def get_provider_health() -> Dict[str, Any]:
    return get_llm_router().get_provider_health()
