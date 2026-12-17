import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Response

from game_box.app.executor import executor
from game_box.app.routes.v1.helpers import (
    build_bulk_task_descriptor,
    get_idempotency_key,
    require_api_key,
    respond_with_job,
)
from game_box.app.schemas.jobs import JobResource
from game_box.app.schemas.meta import (
    MetaCheckRequest,
    MetaCheckResponse,
    MetaJobRequest,
    MetaLinkJobRequest,
    MetaProvidersResponse,
    MetaSearchRequest,
    MetaSearchResponse,
)
from game_box.app.services.meta_service import (
    list_meta_providers,
    run_check_meta,
    run_link_job,
    run_meta_job,
    search_meta_provider,
    validate_meta_job_request,
)

meta_router: APIRouter = APIRouter(prefix="/meta", dependencies=[Depends(require_api_key)])


@meta_router.get("/providers", response_model=MetaProvidersResponse)
async def get_meta_providers() -> dict[str, Any]:
    """List configured metadata/media providers and their capabilities."""
    providers = await asyncio.to_thread(list_meta_providers)
    return {"providers": providers}


@meta_router.post("/jobs", response_model=JobResource)
async def submit_meta_job(
    payload: MetaJobRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule download or import metadata/media operations with scope and import-mode validation."""
    await asyncio.to_thread(validate_meta_job_request, payload)
    targets_payload = (
        [{"source_id": t.source_id.strip().lower(), "game_id": t.game_id} for t in payload.targets]
        if payload.targets
        else []
    )
    source_filter = payload.source_id.strip().lower() if payload.source_id else None
    action_key = f"{payload.mode}_{payload.scope}"
    selection = None if payload.selection == "targets" else payload.selection
    command, title = build_bulk_task_descriptor(
        action_key,
        targets=targets_payload or None,
        source_id=source_filter,
        selection=selection,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="meta",
        operation=f"meta.{payload.mode}",
        payload={
            "mode": payload.mode,
            "scope": payload.scope,
            "selection": payload.selection,
            "source_id": source_filter,
            "targets": targets_payload,
            "force_metadata": payload.force_metadata,
            "force_media": payload.force_media,
            "force_rederive": payload.force_rederive,
        },
        fn=lambda: run_meta_job(payload),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=source_filter,
    )
    return respond_with_job(submission)


@meta_router.post("/links", response_model=JobResource)
async def submit_link_job(
    payload: MetaLinkJobRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule cross-source ID linking across targeted games, one source, or the entire library."""
    targets_list = (
        [{"source_id": t.source_id.strip().lower(), "game_id": t.game_id} for t in payload.targets]
        if payload.targets
        else None
    )
    source_filter = payload.source_id.strip().lower() if payload.source_id else None
    command, title = build_bulk_task_descriptor(
        "link",
        targets=targets_list,
        source_id=source_filter,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="link",
        operation="meta.links",
        payload={"source_id": source_filter, "targets": targets_list or [], "force_rederive": payload.force_rederive},
        fn=lambda: run_link_job(
            source_id=source_filter,
            targets=targets_list,
            force_rederive=payload.force_rederive,
        ),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
    )
    return respond_with_job(submission)


@meta_router.post("/check", response_model=MetaCheckResponse)
async def check_meta_completeness(payload: MetaCheckRequest) -> dict[str, Any]:
    """Return metadata and media completeness summary across targets, source, or full library."""
    targets_list = (
        [{"source_id": t.source_id.strip().lower(), "game_id": t.game_id} for t in payload.targets]
        if payload.targets
        else None
    )
    return await asyncio.to_thread(
        run_check_meta,
        source_id=payload.source_id,
        targets=targets_list,
    )


@meta_router.post("/search", response_model=MetaSearchResponse)
async def search_provider(payload: MetaSearchRequest) -> dict[str, Any]:
    """Search an active metadata/media provider by title or resolved game identity."""
    return await asyncio.to_thread(
        search_meta_provider,
        payload.meta_source,
        query=payload.query,
        source_id=payload.source_id,
        game_id=payload.game_id,
    )
