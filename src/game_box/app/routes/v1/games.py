import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Response

from game_box.app.errors import ApiError
from game_box.app.executor import executor
from game_box.app.routes.v1.helpers import get_idempotency_key, require_api_key, respond_with_job
from game_box.app.schemas.games import (
    GameDetailResponse,
    GameIgnoreRequest,
    GameLaunchResponse,
    GameLinksUpdateRequest,
    GameMoveRequest,
    GameOverridePatchRequest,
    GamesListResponse,
    OpenDirRequest,
    OpenDirResponse,
)
from game_box.app.schemas.jobs import JobResource
from game_box.app.schemas.sources import (
    SourceActionRequest,
    SourceInstallRequest,
    SourceRemoveRequest,
    SourceUpdateRequest,
    SourceVerifyRequest,
)
from game_box.app.services.games_service import (
    delete_game_overrides,
    get_game_detail,
    ignore_game,
    launch_game,
    list_games,
    open_game_directory,
    patch_game_overrides,
    unignore_game,
    update_game_links,
)
from game_box.app.services.sources_service import (
    require_source_app,
    run_source_install,
    run_source_move,
    run_source_remove,
    run_source_sync,
    run_source_update,
    run_source_verify,
)
from game_box.app.task_names import format_source_or_game_task

games_router: APIRouter = APIRouter(prefix="/games", dependencies=[Depends(require_api_key)])


@games_router.get("", response_model=GamesListResponse)
async def list_all_games(
    source_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    state: str | None = Query(default=None),
    installed: bool | None = Query(default=None),
    ignored: bool | None = Query(default=None),
    missing_meta: bool | None = Query(default=None),
    missing_media: bool | None = Query(default=None),
    has_update: bool | None = Query(default=None),
    sort: str = Query(default="game_name"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """List paginated games with source_id, text query, and status filters."""
    items, total = await asyncio.to_thread(
        list_games,
        source_id=source_id,
        q=q,
        state=state,
        installed=installed,
        ignored=ignored,
        missing_meta=missing_meta,
        missing_media=missing_media,
        has_update=has_update,
        sort=sort,
        limit=limit,
        offset=offset,
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@games_router.get("/{source_id}/{game_id}", response_model=GameDetailResponse)
async def get_game(source_id: str, game_id: str) -> dict[str, Any]:
    """Return full resolved manifest, catalog, overrides, links, and media URLs for one game."""
    return await asyncio.to_thread(get_game_detail, source_id, game_id)


@games_router.post("/{source_id}/{game_id}/sync", response_model=JobResource)
async def sync_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[SourceActionRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule manifest sync for a single game."""
    req = payload or SourceActionRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "sync_game", source_id=clean_src, plugin=plugin, app=app, game_id=game_id
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="sync",
        operation="games.sync",
        payload={"source_id": clean_src, "game_id": game_id},
        fn=lambda: run_source_sync(clean_src, game_id=game_id, force=True),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@games_router.post("/{source_id}/{game_id}/launch", response_model=GameLaunchResponse)
async def launch_single_game(source_id: str, game_id: str) -> GameLaunchResponse:
    """Launch a single game directly without occupying the background job queue."""
    clean_src = source_id.strip().lower()
    launched = await asyncio.to_thread(launch_game, clean_src, game_id)
    if not launched:
        raise ApiError(409, "launch_failed", f"Failed to launch '{game_id}' from '{clean_src}'.")
    return GameLaunchResponse(status="launched", source_id=clean_src, game_id=game_id, launched=True)


@games_router.post("/{source_id}/{game_id}/install", response_model=JobResource)
async def install_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[SourceInstallRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule installation of a single game."""
    req = payload or SourceInstallRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "install_game", source_id=clean_src, plugin=plugin, app=app, game_id=game_id
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="install",
        operation="games.install",
        payload={"source_id": clean_src, "game_id": game_id, "target_dir": req.target_dir},
        fn=lambda: run_source_install(
            clean_src,
            game_id=game_id,
            selection="single",
            target_dir=req.target_dir,
            extra_args=req.extra_args,
        ),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@games_router.post("/{source_id}/{game_id}/update", response_model=JobResource)
async def update_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[SourceUpdateRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule update for a single game."""
    req = payload or SourceUpdateRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "update_game", source_id=clean_src, plugin=plugin, app=app, game_id=game_id
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="update",
        operation="games.update",
        payload={"source_id": clean_src, "game_id": game_id},
        fn=lambda: run_source_update(
            clean_src,
            game_id=game_id,
            selection="single",
            updates=req.updates,
            extra_args=req.extra_args,
        ),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@games_router.post("/{source_id}/{game_id}/verify", response_model=JobResource)
async def verify_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[SourceVerifyRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule file integrity verification for a single game."""
    req = payload or SourceVerifyRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "verify_game", source_id=clean_src, plugin=plugin, app=app, game_id=game_id
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="verify",
        operation="games.verify",
        payload={"source_id": clean_src, "game_id": game_id},
        fn=lambda: run_source_verify(clean_src, game_id=game_id, extra_args=req.extra_args),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@games_router.post("/{source_id}/{game_id}/move", response_model=JobResource)
async def move_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[GameMoveRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule moving a game directory (prompting interactively if target_dir is omitted)."""
    req = payload or GameMoveRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)

    def _run_move() -> Any:
        if req.target_dir:
            return run_source_move(
                clean_src,
                game_id=game_id,
                selection="single",
                target_dir=req.target_dir,
                extra_args=req.extra_args,
            )
        return executor._run_move_game_with_prompt(app.game_manager, game_id)

    command, title = format_source_or_game_task(
        "move_game", source_id=clean_src, plugin=plugin, app=app, game_id=game_id
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="move",
        operation="games.move",
        payload={"source_id": clean_src, "game_id": game_id, "target_dir": req.target_dir},
        fn=_run_move,
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@games_router.post("/{source_id}/{game_id}/remove", response_model=JobResource)
async def remove_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[SourceRemoveRequest | None, Body()] = None,
    idempotency_key: str | None = Depends(get_idempotency_key),
) -> Response:
    """Schedule uninstall/removal for a single game."""
    req = payload or SourceRemoveRequest()
    clean_src, plugin, app = await asyncio.to_thread(require_source_app, source_id)
    command, title = format_source_or_game_task(
        "remove_game", source_id=clean_src, plugin=plugin, app=app, game_id=game_id
    )
    submission = await executor.submit_callable(
        command=command,
        title=title,
        category="remove",
        operation="games.remove",
        payload={"source_id": clean_src, "game_id": game_id, "delete_files": req.delete_files},
        fn=lambda: run_source_remove(
            clean_src,
            game_id=game_id,
            selection="single",
            delete_files=req.delete_files,
            extra_args=req.extra_args,
        ),
        conflict_policy=req.conflict_policy,
        idempotency_key=idempotency_key,
        wire_prompts_for_source=clean_src,
    )
    return respond_with_job(submission)


@games_router.post("/{source_id}/{game_id}/ignore")
async def ignore_single_game(
    source_id: str,
    game_id: str,
    payload: Annotated[GameIgnoreRequest | None, Body()] = None,
) -> dict[str, Any]:
    """Manually ignore a single game immediately."""
    req = payload or GameIgnoreRequest()
    return await asyncio.to_thread(ignore_game, source_id, game_id, reason=req.reason)


@games_router.delete("/{source_id}/{game_id}/ignore")
async def unignore_single_game(source_id: str, game_id: str) -> dict[str, Any]:
    """Restore a manually ignored game immediately."""
    return await asyncio.to_thread(unignore_game, source_id, game_id)


@games_router.post("/{source_id}/{game_id}/open-dir", response_model=OpenDirResponse)
async def open_game_dir(source_id: str, game_id: str, payload: OpenDirRequest) -> OpenDirResponse:
    """Open the resolved metadata, media, or game installation folder on host desktop."""
    target_dir = await asyncio.to_thread(open_game_directory, source_id, game_id, payload.target)
    return OpenDirResponse(status="ok", target=payload.target, path=str(target_dir))


@games_router.patch("/{source_id}/{game_id}/overrides", response_model=GameDetailResponse)
async def patch_single_game_overrides(
    source_id: str,
    game_id: str,
    payload: GameOverridePatchRequest,
) -> dict[str, Any]:
    """Merge partial override updates for a game and return updated detail."""
    updates = payload.model_dump(exclude_none=True)
    return await asyncio.to_thread(patch_game_overrides, source_id, game_id, updates)


@games_router.delete("/{source_id}/{game_id}/overrides", response_model=GameDetailResponse)
async def delete_single_game_overrides(
    source_id: str,
    game_id: str,
    field: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    """Clear all or selected override fields for a game and return updated detail."""
    return await asyncio.to_thread(delete_game_overrides, source_id, game_id, fields=field)


@games_router.put("/{source_id}/{game_id}/links", response_model=GameDetailResponse)
async def put_single_game_links(
    source_id: str,
    game_id: str,
    payload: GameLinksUpdateRequest,
) -> dict[str, Any]:
    """Update or re-derive cross-source provider IDs for a game."""
    return await asyncio.to_thread(
        update_game_links,
        source_id,
        game_id,
        links=payload.links,
        merge=payload.merge,
        force_rederive=payload.force_rederive,
    )
