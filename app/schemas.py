"""HTTP request and response schemas."""

from pydantic import BaseModel, ConfigDict, Field


class ApprovalDecisionRequest(BaseModel):
    """Optional note accompanying an approval or rejection."""

    model_config = ConfigDict(extra="forbid")

    decision_note: str = Field(default="", max_length=500)
