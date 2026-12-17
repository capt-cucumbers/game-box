import asyncio
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Request, Response

from game_box.app.errors import ApiError
from game_box.app.executor import _registry, executor
from game_box.app.routes.v1.helpers import (
    build_bulk_task_descriptor,
    get_idempotency_key,
    json_with_etag,
    require_api_key,
    resolve_cached_game_name,
    respond_with_job,
)
from game_box.app.schemas.common import ConflictPolicyType
from game_box.app.schemas.jobs import JobResource
from game_box.app.schemas.modules import (
    BulkIgnoreOperationRequest,
    BulkOperationRequest,
    ManifestEntriesRequest,
    ManifestEntriesResponse,
    ModuleOperationsResponse,
    ModuleRunRequest,
)
from game_box.app.services.library_service import (
    list_module_operations,
    resolve_module_callback,
    run_library_clear_ignores,
    run_library_ignore,
    run_library_sync,
    run_library_update,
    run_library_verify,
)
from game_box.app.services.sources_service import collect_manifest_entries
from game_box.app.task_names import format_bulk_task, format_module_task

library_router: APIRouter = APIRouter(dependencies=[Depends(require_api_key)])


@library_router.post("/manifests/entries", response_model=ManifestEntriesResponse)
async def get_manifest_entries(request: Request, payload: ManifestEntriesRequest) -> Response:
    """Return normalized manifest entries for specific {source_id, game_id} coordinates."""
    targets = [{"source_id": t.source_id, "game_id": t.game_id} for t in payload.targets]
    result = await asyncio.to_thread(collect_manifest_entries, targets, reload=payload.reload)
    return json_with_etag(request, result)


async def _submit_bulk_library_job(
    action_key: str,
    *,
    category: str,
    operation: str,
    req: BulkOperationRequest,
    runner: Callable[[list[dict[str, str]] | None], Any],
    idempotency_key: str | None,
) -> Response:
    """Build canonical descriptor and submit a bulk sync/update/verify job."""
    if req.scope == "targets" and not req.targets:
        raise ApiError(422, "missing_targets", "'targets' is required when scope='targets'.")
    use_targets = bool(req.targets) and (req.scope == "targets" or "scope" not in req.model_fields_set)
    targets = [{"source_id": t.source_id, "game_id": t.game_id} for t in req.targets] if use_targets else None
    effective_scope = "targets" if targets else "all"
    command, title = build_bulk_task_descriptor(action_key, targets=targets)
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category=category,
        operation=operation,
        payload={"targets": targets or [], "scope": effective_scope},
        fn=lambda: runner(targets),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
    )
    return respond_with_job(submission)


@library_router.post("/operations/sync", response_model=JobResource)
async def sync_library_operations(
    payload: Annotated[BulkOperationRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule manifest sync across selected targets or all enabled sources."""
    return await _submit_bulk_library_job(
        "sync",
        category="sync",
        operation="operations.sync",
        req=payload or BulkOperationRequest(),
        runner=lambda targets: run_library_sync(targets=targets),
        idempotency_key=idempotency_key,
    )


@library_router.post("/operations/update", response_model=JobResource)
async def update_library_operations(
    payload: Annotated[BulkOperationRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule game updates across selected targets or all sources."""
    return await _submit_bulk_library_job(
        "update",
        category="update",
        operation="operations.update",
        req=payload or BulkOperationRequest(),
        runner=lambda targets: run_library_update(targets=targets),
        idempotency_key=idempotency_key,
    )


@library_router.post("/operations/verify", response_model=JobResource)
async def verify_library_operations(
    payload: Annotated[BulkOperationRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule integrity checks across selected targets or all sources."""
    return await _submit_bulk_library_job(
        "verify",
        category="verify",
        operation="operations.verify",
        req=payload or BulkOperationRequest(),
        runner=lambda targets: run_library_verify(targets=targets),
        idempotency_key=idempotency_key,
    )


@library_router.post("/operations/ignores", response_model=JobResource)
async def ignore_library_operations(
    payload: BulkIgnoreOperationRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule bulk ignoring for selected game targets."""
    targets = [{"source_id": t.source_id, "game_id": t.game_id} for t in payload.targets]
    command, title = build_bulk_task_descriptor("ignore", targets=targets)
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="sync",
        operation="operations.ignores.add",
        payload={"targets": targets},
        fn=lambda: run_library_ignore(targets=targets),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
    )
    return respond_with_job(submission)


@library_router.delete("/operations/ignores", response_model=JobResource)
async def clear_library_ignores(
    scope: Annotated[Literal["duplicates_only", "all"], Query()] = "duplicates_only",
    conflict_policy: Annotated[ConflictPolicyType | None, Query()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule clearing duplicate or all ignores across all configured sources."""
    command, title = format_bulk_task("clear_ignores", source_id="all", selection=scope, registry=_registry)
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="sync",
        operation="operations.ignores.clear",
        payload={"scope": scope},
        fn=lambda: run_library_clear_ignores(scope=scope),
        conflict_policy=conflict_policy,
        idempotency_key=idempotency_key,
    )
    return respond_with_job(submission)


@library_router.get("/modules", response_model=ModuleOperationsResponse)
async def get_modules() -> dict[str, Any]:
    """List discoverable global and module operations."""
    ops = await asyncio.to_thread(list_module_operations)
    return {"operations": ops}


@library_router.post("/modules/run", response_model=JobResource)
async def run_module_operation(
    payload: ModuleRunRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Execute a registered global, platform, or game module operation in the background queue."""
    resolved_id, category, fn = await asyncio.to_thread(
        resolve_module_callback,
        action=payload.action,
        module=payload.module,
        source_id=payload.source_id,
        game_id=payload.game_id,
    )
    clean_source = payload.source_id.strip().lower() if payload.source_id else None
    plugin = _registry.get(clean_source) if clean_source else None
    source_name = getattr(plugin, "source_name", None) if plugin else None
    game_name = resolve_cached_game_name(clean_source, payload.game_id) if clean_source and payload.game_id else None
    command, title = format_module_task(
        action_id=resolved_id,
        module_name=payload.module,
        source_id=clean_source,
        source_name=source_name,
        game_id=payload.game_id,
        game_name=game_name,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category=category,
        operation=f"modules.{resolved_id}",
        payload={
            "module": payload.module,
            "action": resolved_id,
            "source_id": clean_source,
            "game_id": payload.game_id,
        },
        fn=fn,
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_source,
    )
    return respond_with_job(submission)
