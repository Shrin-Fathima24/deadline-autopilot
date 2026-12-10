"""Provider-agnostic interface for structured LLM responses."""

from typing import Protocol


class LLMAdapter(Protocol):
    """An adapter that returns a JSON response for a bounded prompt."""

    def generate_json(self, prompt: str) -> str:
        """Return one raw JSON response; validation and retry belong to the agent."""
        ...
