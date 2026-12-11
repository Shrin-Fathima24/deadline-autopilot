"""Provider adapter tests without external API calls."""

import pytest

from app.config import Settings
from llm.factory import build_llm_adapter
from llm.gemini_llm import GeminiLLM
from llm.mock_llm import MockLLM


def test_factory_builds_mock_provider():
    adapter = build_llm_adapter(Settings(llm_provider="mock"))

    assert isinstance(adapter, MockLLM)


def test_gemini_requires_api_key():
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        GeminiLLM(Settings(llm_provider="gemini", gemini_api_key=None))


def test_gemini_sends_json_request_and_returns_candidate_text(monkeypatch):
    settings = Settings(
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_model="gemini-test-model",
    )
    request = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "candidates": [
                    {"content": {"parts": [{"text": '{"category":"irrelevant"}'}]}}
                ]
            }

    def fake_post(url, **kwargs):
        request["url"] = url
        request.update(kwargs)
        return Response()

    monkeypatch.setattr("llm.gemini_llm.httpx.post", fake_post)

    result = GeminiLLM(settings).generate_json("Classify this synthetic email.")

    assert result == '{"category":"irrelevant"}'
    assert request["url"].endswith("/gemini-test-model:generateContent")
    assert request["headers"] == {"x-goog-api-key": "test-key"}
    assert request["json"]["generationConfig"]["responseMimeType"] == "application/json"
