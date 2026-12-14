"""
tests/test_llm_router.py - Offline unit tests for tools/llm_router.py
"""

from __future__ import annotations

from typing import Any, Dict

from tools.llm_router import (
    LLMRouter,
    QUOTA_COOLDOWN_SECONDS,
    TRANSIENT_COOLDOWN_SECONDS,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _SimulatedStatusError(RuntimeError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def test_nvidia_to_gemini_to_custom_openai_failover_on_429(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    monkeypatch.setenv("CUSTOM_LLM_BASE_URL", "https://custom.example.com/v1")
    monkeypatch.setenv("CUSTOM_LLM_API_KEY", "custom-test")

    clock = _FakeClock()
    calls = []

    def nvidia_fail(**kwargs: Any) -> Dict[str, Any]:
        calls.append("nvidia")
        raise _SimulatedStatusError("HTTP 429 rate_limit_exceeded", 429)

    def gemini_fail(**kwargs: Any) -> Dict[str, Any]:
        calls.append("gemini")
        raise RuntimeError("ResourceExhausted: quota exceeded")

    def custom_ok(**kwargs: Any) -> Dict[str, Any]:
        calls.append("custom_openai")
        return {"content": "custom-ok-response", "model": "custom-model-v1"}

    router = LLMRouter(
        provider_priority=["nvidia", "gemini", "custom_openai"],
        clock=clock,
        provider_invokers={
            "nvidia": nvidia_fail,
            "gemini": gemini_fail,
            "custom_openai": custom_ok,
        },
    )

    res = router.generate_text("Analyze AAPL trend")
    assert res["ok"] is True
    assert res["provider"] == "custom_openai"
    assert res["content"] == "custom-ok-response"
    assert res["attempted_providers"] == ["nvidia", "gemini", "custom_openai"]
    assert calls == ["nvidia", "gemini", "custom_openai"]

    health = router.get_provider_health()
    assert health["active_provider"] == "custom_openai"
    assert health["providers"]["nvidia"]["in_cooldown"] is True
    assert health["providers"]["nvidia"]["cooldown_remaining_seconds"] == QUOTA_COOLDOWN_SECONDS
    assert health["providers"]["gemini"]["in_cooldown"] is True
    assert len(health["failover_history"]) == 2
    assert health["failover_history"][0]["from_provider"] == "nvidia"
    assert health["failover_history"][0]["to_provider"] == "gemini"
    assert health["failover_history"][1]["from_provider"] == "gemini"
    assert health["failover_history"][1]["to_provider"] == "custom_openai"


def test_cooldown_expiry_allows_retry_and_vision_call(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")

    clock = _FakeClock(start=5000.0)
    nvidia_should_fail = True

    def nvidia_invoker(**kwargs: Any) -> Dict[str, Any]:
        if nvidia_should_fail:
            raise _SimulatedStatusError("HTTP 503 service unavailable", 503)
        return {"content": "nvidia-vision-ok", "model": "moonshotai/kimi-k3.1-pro"}

    def gemini_invoker(**kwargs: Any) -> Dict[str, Any]:
        return {"content": "gemini-vision-ok", "model": "gemini-4-hydrogen"}

    router = LLMRouter(
        provider_priority=["nvidia", "gemini"],
        clock=clock,
        provider_invokers={
            "nvidia": nvidia_invoker,
            "gemini": gemini_invoker,
        },
    )

    # First call: nvidia fails with 503 -> 2 min cooldown -> gemini succeeds
    res1 = router.generate_vision("Read chart", image_bytes=b"\x89PNG\r\n\x1a\n")
    assert res1["ok"] is True
    assert res1["mode"] == "vision"
    assert res1["provider"] == "gemini"

    # Immediate second call: nvidia is skipped due to cooldown
    res2 = router.generate_vision("Read chart again", image_bytes=b"\x89PNG\r\n\x1a\n")
    assert res2["provider"] == "gemini"
    assert "nvidia" in res2["skipped_cooldown"]

    # Advance past 2-minute transient cooldown and recover nvidia
    nvidia_should_fail = False
    clock.advance(TRANSIENT_COOLDOWN_SECONDS + 1.0)

    res3 = router.generate_vision("Read chart recovered", image_bytes=b"\x89PNG\r\n\x1a\n")
    assert res3["ok"] is True
    assert res3["provider"] == "nvidia"
    assert res3["content"] == "nvidia-vision-ok"


def test_quant_only_fallback_when_all_providers_exhausted_or_unconfigured(monkeypatch) -> None:
    for var in (
        "NVIDIA_API_KEY",
        "NVIDIA_API_KEYS",
        "NVAPI_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "CUSTOM_LLM_API_KEY",
        "CUSTOM_LLM_BASE_URL",
        "AI_GATEWAY_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    router = LLMRouter(provider_priority=["nvidia", "gemini", "openrouter", "custom_openai"])
    res = router.generate_text("Should fall back cleanly")
    assert res["ok"] is False
    assert res["status"] == "quant_only_fallback"
    assert res["quant_only_fallback"] is True
    assert res["provider"] == "quant_only_fallback"
    assert set(res["unconfigured_providers"]) == {
        "nvidia",
        "gemini",
        "openrouter",
        "custom_openai",
    }
