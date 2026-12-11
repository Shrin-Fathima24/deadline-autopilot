"""Google Gemini adapter returning structured JSON responses."""

import httpx

from app.config import Settings, get_settings


class GeminiLLM:
    """Call the Gemini generateContent REST API for JSON-only model output."""

    API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        timeout_seconds: float = 60,
    ) -> None:
        self.settings = settings or get_settings()
        if not self.settings.gemini_api_key:
            raise ValueError("GEMINI_API_KEY is required when LLM_PROVIDER=gemini")
        self.timeout_seconds = timeout_seconds

    def generate_json(self, prompt: str) -> str:
        """Return the model's JSON text; HTTP and provider errors propagate."""
        response = httpx.post(
            f"{self.API_BASE_URL}/{self.settings.gemini_model}:generateContent",
            headers={"x-goog-api-key": self.settings.gemini_api_key},
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 0,
                },
            },
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        payload = response.json()
        candidates = payload.get("candidates", [])
        text = "".join(
            part.get("text", "")
            for candidate in candidates
            for part in candidate.get("content", {}).get("parts", [])
            if isinstance(part.get("text", ""), str)
        )
        if not text:
            raise ValueError("Gemini returned no structured text candidate")
        return text
