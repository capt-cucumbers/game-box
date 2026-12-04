import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response

from game_box.app.errors import ApiError
from game_box.app.executor import executor
from game_box.app.routes.v1.helpers import get_idempotency_key, json_with_etag, require_api_key, respond_with_job
from game_box.app.schemas.jobs import JobResource
from game_box.app.schemas.sources import (
    SourceActionRequest,
    SourceIgnoresAddRequest,
    SourceIgnoresResponse,
    SourceImportRequest,
    SourceInstallRequest,
    SourceManifestResponse,
    SourceMoveRequest,
    SourceOverridesResponse,
    SourceRemoveRequest,
    SourcesListResponse,
    SourceStatusResponse,
    SourceSyncRequest,
    SourceUpdateRequest,
    SourceVerifyRequest,
)
from game_box.app.services.sources_service import (
    add_source_ignore,
    clear_source_ignores,
    collect_source_manifest,
    collect_sources,
    get_source_ignores,
    get_source_overrides,
    get_source_status,
    parse_updated_since,
    require_source_app,
    run_source_auth,
    run_source_import,
    run_source_install,
    run_source_move,
    run_source_remove,
    run_source_sync,
    run_source_update,
    run_source_verify,
)
from game_box.app.task_names import format_source_or_game_task

sources_router: APIRouter = APIRouter(prefix="/sources", dependencies=[Depends(require_api_key)])


def _validate_single_selection(selection: str, game_id: str | None) -> None:
    """Reject selection='single' without a non-empty game_id before submitting a job."""
    if selection == "single" and not (game_id or "").strip():
        raise ApiError(422, "missing_game_id", "'game_id' is required when selection='single'.")


@sources_router.get("", response_model=SourcesListResponse)
async def list_sources(request: Request, reload: bool = False) -> Response:
    """Return configured GameBox sources, counts, capabilities, and ETag caching headers."""
    sources = await asyncio.to_thread(collect_sources, reload=reload)
    return json_with_etag(request, {"sources": sources, "total": len(sources)})


@sources_router.get("/{source_id}/status", response_model=SourceStatusResponse)
async def source_status(source_id: str) -> dict[str, Any]:
    """Return live inventory breakdown and status entries for a single source."""
    return await asyncio.to_thread(get_source_status, source_id)


@sources_router.get("/{source_id}/manifest", response_model=SourceManifestResponse)
async def get_source_manifest(
    source_id: str,
    request: Request,
    game_id: str | None = None,
    reload: bool = False,
    updated_since: str | None = Query(default=None),
) -> Response:
    """Return normalized manifest entries for source_id with optional ETag and delta filter."""
    since_ts = parse_updated_since(updated_since)
    payload = await asyncio.to_thread(
        collect_source_manifest,
        source_id,
        game_id=game_id,
        reload=reload,
        updated_since=since_ts,
    )
    return json_with_etag(request, payload)


@sources_router.get("/{source_id}/overrides", response_model=SourceOverridesResponse)
async def list_source_overrides(source_id: str) -> dict[str, Any]:
    """Return all configured overrides for source_id."""
    return await asyncio.to_thread(get_source_overrides, source_id)


@sources_router.post("/{source_id}/sync", response_model=JobResource)
async def sync_source(
    source_id: str,
    payload: Annotated[SourceSyncRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule manifest sync for a source (or single game within that source)."""
    req = payload or SourceSyncRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "sync",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_id=req.game_id,
        keep_action_on_single=True,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="sync",
        operation="sources.sync",
        payload={"source_id": clean_src, "game_id": req.game_id, "force": req.force},
        fn=lambda: run_source_sync(clean_src, game_id=req.game_id, force=req.force),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/auth", response_model=JobResource)
async def authenticate_source(
    source_id: str,
    payload: Annotated[SourceActionRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule interactive authentication flow for source_id."""
    req = payload or SourceActionRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task("auth", source_id=clean_src, plugin=plugin, app=app)
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="auth",
        operation="sources.auth",
        payload={"source_id": clean_src},
        fn=lambda: run_source_auth(clean_src),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/install", response_model=JobResource)
async def install_source_games(
    source_id: str,
    payload: SourceInstallRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule game installation for one, missing, or all games in source_id."""
    _validate_single_selection(payload.selection, payload.game_id)
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "install",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_id=payload.game_id,
        selection=payload.selection,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="install",
        operation="sources.install",
        payload={
            "source_id": clean_src,
            "game_id": payload.game_id,
            "selection": payload.selection,
            "target_dir": payload.target_dir,
        },
        fn=lambda: run_source_install(
            clean_src,
            game_id=payload.game_id,
            selection=payload.selection,
            target_dir=payload.target_dir,
            extra_args=payload.extra_args,
        ),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/update", response_model=JobResource)
async def update_source_games(
    source_id: str,
    payload: Annotated[SourceUpdateRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule game update for one, outdated, or all games in source_id."""
    req = payload or SourceUpdateRequest(selection="updated")
    _validate_single_selection(req.selection, req.game_id)
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "update",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_id=req.game_id,
        selection=req.selection,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="update",
        operation="sources.update",
        payload={"source_id": clean_src, "game_id": req.game_id, "selection": req.selection},
        fn=lambda: run_source_update(
            clean_src,
            game_id=req.game_id,
            selection=req.selection,
            updates=req.updates,
            extra_args=req.extra_args,
        ),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/verify", response_model=JobResource)
async def verify_source_games(
    source_id: str,
    payload: Annotated[SourceVerifyRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule integrity verification for one or all installed games in source_id."""
    req = payload or SourceVerifyRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "verify",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_id=req.game_id,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="verify",
        operation="sources.verify",
        payload={"source_id": clean_src, "game_id": req.game_id},
        fn=lambda: run_source_verify(clean_src, game_id=req.game_id, extra_args=req.extra_args),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/move", response_model=JobResource)
async def move_source_games(
    source_id: str,
    payload: SourceMoveRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule directory move for one or all games in source_id."""
    _validate_single_selection(payload.selection, payload.game_id)
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "move",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_id=payload.game_id,
        selection=payload.selection,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="move",
        operation="sources.move",
        payload={
            "source_id": clean_src,
            "game_id": payload.game_id,
            "selection": payload.selection,
            "target_dir": payload.target_dir,
        },
        fn=lambda: run_source_move(
            clean_src,
            game_id=payload.game_id,
            selection=payload.selection,
            target_dir=payload.target_dir,
            extra_args=payload.extra_args,
        ),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/remove", response_model=JobResource)
async def remove_source_games(
    source_id: str,
    payload: SourceRemoveRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule uninstall/removal of one or all games in source_id."""
    _validate_single_selection(payload.selection, payload.game_id)
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "remove",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_id=payload.game_id,
        selection=payload.selection,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="remove",
        operation="sources.remove",
        payload={
            "source_id": clean_src,
            "game_id": payload.game_id,
            "selection": payload.selection,
            "delete_files": payload.delete_files,
        },
        fn=lambda: run_source_remove(
            clean_src,
            game_id=payload.game_id,
            selection=payload.selection,
            delete_files=payload.delete_files,
            extra_args=payload.extra_args,
        ),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.post("/{source_id}/import", response_model=JobResource)
async def import_source_games(
    source_id: str,
    payload: SourceImportRequest,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule unmanaged game directory import for source_id."""
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "import",
        source_id=clean_src,
        plugin=plugin,
        app=app,
        game_name_override=payload.game_name,
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="import",
        operation="sources.import",
        payload={"source_id": clean_src, "game_dir": payload.game_dir, "game_root_dir": payload.game_root_dir},
        fn=lambda: run_source_import(
            clean_src,
            game_dir=payload.game_dir,
            game_root_dir=payload.game_root_dir,
            identifier=payload.identifier,
            game_name=payload.game_name,
        ),
        conflict_policy=payload.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@sources_router.get("/{source_id}/ignores", response_model=SourceIgnoresResponse)
async def list_source_ignores(source_id: str) -> dict[str, Any]:
    """List manual and generated ignores for source_id."""
    return await asyncio.to_thread(get_source_ignores, source_id)


@sources_router.post("/{source_id}/ignores", response_model=SourceIgnoresResponse)
async def create_source_ignore(source_id: str, payload: SourceIgnoresAddRequest) -> dict[str, Any]:
    """Add a manual ignore entry for source_id."""
    return await asyncio.to_thread(add_source_ignore, source_id, payload.game_id, payload.reason)


@sources_router.delete("/{source_id}/ignores", response_model=SourceIgnoresResponse)
async def delete_source_ignores(source_id: str, all: bool = False) -> dict[str, Any]:
    """Clear duplicate ignores (or all ignores when ?all=true) for source_id."""
    return await asyncio.to_thread(clear_source_ignores, source_id, include_manual=all)
