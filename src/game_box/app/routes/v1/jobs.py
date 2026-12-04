import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from game_box.app.errors import ApiError
from game_box.app.events import format_sse_event
from game_box.app.executor import executor, read_log_tail
from game_box.app.routes.v1.helpers import require_api_key, validate_job_id
from game_box.app.schemas.jobs import (
    JobCancelResponse,
    JobClearResponse,
    JobDeleteResponse,
    JobInputRequest,
    JobInputResponse,
    JobLogLine,
    JobResource,
    JobsListResponse,
)
from game_box.core.logger import JOB_LOG_DIR

jobs_v1_router: APIRouter = APIRouter(prefix="/jobs", dependencies=[Depends(require_api_key)])


def _read_job_log(job_id: str, limit: int) -> list[dict[str, Any]]:
    """Read tail log lines from disk with cursor metadata in O(limit) memory."""
    log_file = JOB_LOG_DIR / f"{job_id}.log"
    if not log_file.exists():
        return []
    lines, start_idx = read_log_tail(log_file, limit=limit)
    return [
        {"seq": idx, "cursor": str(idx), "source": "log", "data": line}
        for idx, line in enumerate(lines, start=start_idx)
    ]


@jobs_v1_router.get("", response_model=JobsListResponse)
async def list_jobs(
    status: str | None = Query(default=None),
    category: str | None = Query(default=None),
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """List paginated job execution history with optional status/category filtering."""
    items, total = await asyncio.to_thread(
        executor.query_jobs,
        limit=limit,
        offset=offset,
        status=status,
        category=category,
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@jobs_v1_router.delete("", response_model=JobClearResponse)
async def clear_jobs(only_completed: bool = Query(default=False)) -> JobClearResponse:
    """Clear persisted job records (or only completed/failed/cancelled rows)."""
    if only_completed:
        await asyncio.to_thread(executor.clear_jobs, True)
    else:
        async with executor._task_lock:
            await asyncio.to_thread(executor.clear_jobs, False)
    return JobClearResponse(cleared=True, only_completed=only_completed)


@jobs_v1_router.get("/{job_id}", response_model=JobResource)
async def get_job(job_id: str) -> dict[str, Any]:
    """Return status, metadata, result, and error detail for one job."""
    validate_job_id(job_id)
    job = await asyncio.to_thread(executor.get_job, job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"Job '{job_id}' not found.")
    return {**job, "deduplicated": False}


@jobs_v1_router.delete("/{job_id}", response_model=JobDeleteResponse)
async def delete_job(job_id: str) -> JobDeleteResponse:
    """Delete a completed/failed/cancelled job record and its log file."""
    validate_job_id(job_id)
    outcome = await asyncio.to_thread(executor.delete_job, job_id)
    if outcome == "not_found":
        raise ApiError(404, "job_not_found", f"Job '{job_id}' not found.")
    if outcome == "active":
        raise ApiError(409, "job_active", "Cannot delete a running or queued job; cancel it first.")
    return JobDeleteResponse(job_id=job_id, deleted=True)


@jobs_v1_router.post("/{job_id}/cancel", response_model=JobCancelResponse)
async def cancel_job(job_id: str) -> JobCancelResponse:
    """Cancel a queued job or interrupt an actively running job."""
    validate_job_id(job_id)
    existing = await asyncio.to_thread(executor.get_job, job_id)
    if existing is None:
        raise ApiError(404, "job_not_found", f"Job '{job_id}' not found.")

    cancelled, detail = await executor.cancel_job(job_id)
    latest = await asyncio.to_thread(executor.get_job, job_id) or existing
    if not cancelled:
        raise ApiError(409, "job_not_cancellable", detail)
    return JobCancelResponse(
        job_id=job_id,
        status=str(latest.get("status") or "cancelled"),
        cancelled=True,
        detail=detail,
    )


@jobs_v1_router.post("/{job_id}/input", response_model=JobInputResponse)
async def send_job_input(job_id: str, payload: JobInputRequest) -> JobInputResponse:
    """Deliver interactive prompt input for a waiting background job."""
    validate_job_id(job_id)
    job = await asyncio.to_thread(executor.get_job, job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"Job '{job_id}' not found.")

    accepted = await executor.send_input(job_id, payload.data)
    if not accepted:
        raise ApiError(409, "prompt_not_active", "Job is not awaiting interactive input.")
    return JobInputResponse(job_id=job_id, accepted=True)


@jobs_v1_router.get("/{job_id}/events")
async def stream_job_events(
    job_id: str,
    request: Request,
    after: str | None = None,
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """Stream cursor-resumable SSE telemetry, prompt, and lifecycle status for one job."""
    validate_job_id(job_id)
    job = await asyncio.to_thread(executor.get_job, job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"Job '{job_id}' not found.")

    cursor = after if after is not None else last_event_id_header

    async def event_generator() -> AsyncIterator[str]:
        pending_prompt = await asyncio.to_thread(executor.get_pending_prompt, job_id)
        snapshot_payload = {**job, "pending_prompt": pending_prompt}
        yield format_sse_event("snapshot", snapshot_payload)

        async for frame in executor.stream_output(job_id, after=cursor, include_heartbeat=True):
            if await request.is_disconnected():
                break
            frame_type = frame.get("type")
            if frame_type == "telemetry":
                event_cursor = frame.get("cursor")
                if event_cursor is None and frame.get("seq") is not None:
                    event_cursor = str(frame["seq"])
                yield format_sse_event(
                    "log",
                    {
                        "job_id": job_id,
                        "source": frame.get("source", "log"),
                        "data": frame.get("data", ""),
                        "seq": frame.get("seq"),
                        "cursor": str(event_cursor) if event_cursor is not None else None,
                        "timestamp": frame.get("timestamp"),
                    },
                    event_id=str(event_cursor) if event_cursor is not None else None,
                )
            elif frame_type == "prompt":
                yield format_sse_event(
                    "prompt",
                    {"job_id": job_id, "message": frame.get("message", "")},
                )
            elif frame_type == "prompt_cleared":
                yield format_sse_event("prompt_cleared", {"job_id": job_id})
            elif frame_type == "status":
                status_val = str(frame.get("status") or "")
                latest = await asyncio.to_thread(executor.get_job, job_id)
                exit_code = (
                    latest["exit_code"] if latest and latest.get("exit_code") is not None else frame.get("exit_code")
                )
                status_payload = {
                    "job_id": job_id,
                    "status": status_val,
                    "exit_code": exit_code,
                    "started_at": latest.get("started_at") if latest else frame.get("started_at"),
                    "finished_at": latest.get("finished_at") if latest else frame.get("finished_at"),
                    "result": latest.get("result") if latest else frame.get("result"),
                    "error": latest.get("error") if latest else frame.get("error"),
                }
                yield format_sse_event("status", status_payload)
                if status_val in ("completed", "failed", "cancelled"):
                    break
            elif frame_type == "heartbeat":
                yield ": keepalive\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@jobs_v1_router.get("/{job_id}/log", response_model=list[JobLogLine])
async def get_job_log(job_id: str, limit: Annotated[int, Query(ge=1, le=20000)] = 2000) -> list[dict[str, Any]]:
    """Return persisted tail log lines for a job from disk."""
    validate_job_id(job_id)
    job = await asyncio.to_thread(executor.get_job, job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"Job '{job_id}' not found.")
    return await asyncio.to_thread(_read_job_log, job_id, limit)
