from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from tools.vercel_gateway import FREE_VERCEL_MODELS, VercelAiGatewayClient


def test_vercel_free_models_and_client_success():
    client_obj = VercelAiGatewayClient(api_key="vck_dummy_test_key_12345")
    assert client_obj.is_configured()
    assert client_obj.default_model in FREE_VERCEL_MODELS

    mock_comp = MagicMock()
    mock_comp.choices = [MagicMock(message=MagicMock(content="Verified Vercel free synthesis."))]
    mock_openai_inst = MagicMock()
    mock_openai_inst.chat.completions.create.return_value = mock_comp

    with patch("tools.vercel_gateway.OpenAI", return_value=mock_openai_inst):
        res = client_obj.chat_completion([{"role": "user", "content": "Hello"}])

    assert res["ok"] is True
    assert res["content"] == "Verified Vercel free synthesis."
    assert res["model"] in FREE_VERCEL_MODELS


def test_vercel_403_credit_card_graceful_handling():
    client_obj = VercelAiGatewayClient(api_key="vck_dummy_test_key_12345")
    mock_openai_inst = MagicMock()
    mock_openai_inst.chat.completions.create.side_effect = RuntimeError(
        "Error code: 403 - AI Gateway requires a valid credit card on file to service requests."
    )

    with patch("tools.vercel_gateway.OpenAI", return_value=mock_openai_inst):
        res = client_obj.chat_completion([{"role": "user", "content": "Hello"}])

    assert res["ok"] is False
    assert res["billing_verification_required"] is True


def test_no_hardcoded_vercel_secret_in_tracked_code():
    import re
    pat = re.compile(r"vck_[A-Za-z0-9]{40,}")
    root = Path(__file__).resolve().parent.parent
    for sub in ("agents", "analytics", "config", "data", "reports", "scripts", "tests", "tools", "views"):
        d = root / sub
        if not d.exists():
            continue
        for fp in d.rglob("*"):
            if fp.is_file() and fp.suffix in (".py", ".md", ".json", ".sql", ".txt"):
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                assert not pat.search(txt), f"Hardcoded Vercel key detected in {fp}"
    dash = (root / "dashboard.py").read_text(encoding="utf-8", errors="ignore")
    assert not pat.search(dash)
