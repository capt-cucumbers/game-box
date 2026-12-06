import re
from typing import Any

from fastapi import Header, Query, Request, Response
from fastapi.responses import JSONResponse

from game_box.app.config import is_valid_api_key
from game_box.app.errors import ApiError
from game_box.app.executor import JobSubmissionResult, _managers_cache, _registry
from game_box.app.schemas.jobs import JobResource
from game_box.app.services.sources_service import compute_etag, matches_etag
from game_box.app.task_names import format_bulk_task, resolve_game_display_name

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


async def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    api_key: str | None = Query(default=None),
) -> None:
    """Validate optional GAMEBOX_API_KEY via X-API-Key, Bearer token, or SSE query param."""
    candidate = x_api_key
    if not candidate and authorization:
        scheme, _, token = authorization.strip().partition(" ")
        if scheme.lower() == "bearer" and token:
            candidate = token.strip()
    if not candidate and api_key:
        candidate = api_key

    if not is_valid_api_key(candidate):
        raise ApiError(401, "unauthorized", "Missing or invalid API key.")


async def get_idempotency_key(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str | None:
    """Normalize and validate an optional Idempotency-Key request header."""
    if idempotency_key is None:
        return None
    cleaned = idempotency_key.strip()
    if not cleaned:
        return None
    if len(cleaned) > 128:
        raise ApiError(422, "invalid_idempotency_key", "Idempotency-Key header must not exceed 128 characters.")
    return cleaned


def resolve_cached_game_name(source_id: str, game_id: str) -> str:
    """Resolve a game title from already-loaded SourceApp caches without triggering plugin init."""
    return resolve_game_display_name(_managers_cache.get(source_id), game_id)


def build_bulk_task_descriptor(
    action_key: str,
    *,
    targets: list[dict[str, str]] | None = None,
    source_id: str | None = None,
    selection: str | None = None,
) -> tuple[str, str]:
    """Build canonical (command, title) using live registry source names and cached game titles."""
    return format_bulk_task(
        action_key,
        targets=targets,
        source_id=source_id,
        selection=selection,
        registry=_registry,
        resolve_game=resolve_cached_game_name,
    )


def validate_job_id(job_id: str) -> str:
    """Validate URL path job_id format and reject invalid identifiers with 400."""
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ApiError(400, "invalid_job_id", "Invalid job_id format.")
    return job_id


def respond_with_job(submission: JobSubmissionResult) -> JSONResponse:
    """Serialize a JobSubmissionResult with 202 Accepted (new/queued) or 200 OK (coalesced)."""
    payload = JobResource(
        **submission.job,
        deduplicated=(submission.outcome == "coalesced"),
    ).model_dump()
    status_code = 200 if submission.outcome == "coalesced" else 202
    return JSONResponse(status_code=status_code, content=payload)


def json_with_etag(request: Request, payload: Any) -> Response:
    """Return 304 Not Modified when If-None-Match matches payload ETag, else 200 JSONResponse."""
    etag = compute_etag(payload)
    if matches_etag(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers={"ETag": etag})
    return JSONResponse(status_code=200, content=payload, headers={"ETag": etag})
