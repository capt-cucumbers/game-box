from typing import Any

from pydantic import BaseModel, Field


class JobResource(BaseModel):
    """Normalized job representation across all /api/v1 endpoints."""

    id: str
    command: str
    title: str | None = None
    category: str
    operation: str | None = None
    lock_group: str | None = None
    status: str
    exit_code: int | None = None
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    deduplicated: bool = False


class JobsListResponse(BaseModel):
    """Paginated response payload for GET /api/v1/jobs."""

    items: list[JobResource]
    total: int
    limit: int
    offset: int


class JobCancelResponse(BaseModel):
    """Response payload for POST /api/v1/jobs/{job_id}/cancel."""

    job_id: str
    status: str
    cancelled: bool
    detail: str


class JobInputRequest(BaseModel):
    """Payload for POST /api/v1/jobs/{job_id}/input."""

    data: str


class JobInputResponse(BaseModel):
    """Response payload for POST /api/v1/jobs/{job_id}/input."""

    job_id: str
    accepted: bool


class JobClearResponse(BaseModel):
    """Response payload for DELETE /api/v1/jobs."""

    cleared: bool
    only_completed: bool


class JobLogLine(BaseModel):
    """Single persisted log line entry returned by GET /api/v1/jobs/{job_id}/log."""

    seq: int
    cursor: str
    source: str = "log"
    data: str


class JobDeleteResponse(BaseModel):
    """Response payload for DELETE /api/v1/jobs/{job_id}."""

    job_id: str
    deleted: bool
    detail: str = Field(default="Job deleted.")
