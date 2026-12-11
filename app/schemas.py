"""HTTP request and response schemas."""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class ApprovalDecisionRequest(BaseModel):
    """Optional note accompanying an approval or rejection."""

    model_config = ConfigDict(extra="forbid")

    decision_note: str = Field(default="", max_length=500)


class ReviewResubmissionRequest(BaseModel):
    """Human-corrected deadline date and time for a clarification item."""

    model_config = ConfigDict(extra="forbid")

    corrected_at: AwareDatetime
