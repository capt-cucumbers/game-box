from typing import Any, Literal

from pydantic import BaseModel, Field

ConflictPolicyType = Literal["queue", "reject"]


class ErrorDetail(BaseModel):
    """Machine-readable error detail returned inside ErrorEnvelope."""

    code: str
    message: str
    details: Any = None


class ErrorEnvelope(BaseModel):
    """Canonical error response body across all /api/v1 endpoints."""

    error: ErrorDetail


class GameTarget(BaseModel):
    """Explicit single game coordinate identifying a source and game ID."""

    source_id: str = Field(..., min_length=1)
    game_id: str = Field(..., min_length=1)
