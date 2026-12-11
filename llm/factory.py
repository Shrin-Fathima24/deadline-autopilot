"""Provider selection for configured LLM adapters."""

from llm.base import LLMAdapter
from llm.gemini_llm import GeminiLLM
from llm.mock_llm import MockLLM
from app.config import Settings, get_settings


def build_llm_adapter(settings: Settings | None = None) -> LLMAdapter:
    """Create the configured provider, failing explicitly for unsupported choices."""
    settings = settings or get_settings()
    provider = settings.llm_provider.casefold()
    if provider == "mock":
        return MockLLM(
            timezone_name=settings.email_timezone,
            spreadsheet_id=settings.spreadsheet_id,
            notification_recipient=settings.default_notification_recipient,
        )
    if provider == "gemini":
        return GeminiLLM(settings)
    if provider == "anthropic":
        raise ValueError("LLM_PROVIDER=anthropic is not implemented")
    raise ValueError(f"Unknown LLM_PROVIDER: {settings.llm_provider}")
