import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

AI_SUGGESTION_INPUT_MAX_CHARS = 4_000
AI_SUGGESTION_CONTEXT_MAX_CHARS = 50_000


class AISuggestionBase(BaseModel):
    output: dict[str, Any] | str | None = None


class AISuggestion(AISuggestionBase):
    model_config = ConfigDict(from_attributes=True)
    ai_suggestion_type: str
    ai_suggestion_id: str
    organization_id: str

    created_at: datetime
    modified_at: datetime


class AISuggestionRequest(BaseModel):
    input: str = Field(..., min_length=1, max_length=AI_SUGGESTION_INPUT_MAX_CHARS)
    context: dict[str, Any] | None = None

    @field_validator("context")
    @classmethod
    def _limit_context_size(cls, context: dict[str, Any] | None) -> dict[str, Any] | None:
        if context is not None and len(json.dumps(context, default=str)) > AI_SUGGESTION_CONTEXT_MAX_CHARS:
            raise ValueError(f"context must be at most {AI_SUGGESTION_CONTEXT_MAX_CHARS} characters as JSON")
        return context
