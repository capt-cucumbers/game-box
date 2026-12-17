import asyncio
from collections.abc import AsyncIterator
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse

from game_box.app.config import APP_NAME, HOST, MAX_CONCURRENT_JOBS, PENDING_QUEUE_MAX, PORT, get_api_key
from game_box.app.desktop import build_base_url, desktop_controller, resolve_navigation_url
from game_box.app.errors import ApiError
from game_box.app.events import event_broker, format_sse_event
from game_box.app.executor import _registry
from game_box.app.routes.v1.helpers import require_api_key, respond_with_job
from game_box.app.schedule_runner import schedule_runner
from game_box.app.schemas.jobs import JobResource
from game_box.app.schemas.system import (
    DesktopOpenRequest,
    DesktopOpenResponse,
    SchedulesListResponse,
    ScheduleTaskResource,
    SystemCapabilitiesResponse,
)
from game_box.app.services.library_service import list_module_operations
from game_box.app.services.meta_service import list_meta_providers

system_router: APIRouter = APIRouter(dependencies=[Depends(require_api_key)])


def _resolve_app_version() -> str:
    """Resolve installed game-box package version cleanly."""
    try:
        return pkg_version("game-box")
    except PackageNotFoundError:
        return "2.0.0"


@system_router.get("/system/capabilities", response_model=SystemCapabilitiesResponse)
async def get_system_capabilities() -> SystemCapabilitiesResponse:
    """Return runtime scheduler limits, auth mode, sources, providers, and module names."""
    sources = [src for src, plugin in _registry.items() if getattr(plugin, "enabled", True)]
    provider_items, module_items = await asyncio.gather(
        asyncio.to_thread(list_meta_providers),
        asyncio.to_thread(list_module_operations),
    )
    providers = [item["meta_source"] for item in provider_items]
    modules = sorted({item["module"] for item in module_items})
    return SystemCapabilitiesResponse(
        app=APP_NAME,
        version=_resolve_app_version(),
        api_version="v1",
        auth_required=get_api_key() is not None,
        max_concurrent_jobs=min(1, MAX_CONCURRENT_JOBS),
        pending_queue_max=PENDING_QUEUE_MAX,
        desktop_window_active=desktop_controller.has_window(),
        sources=sources,
        meta_providers=providers,
        global_modules=modules,
    )


@system_router.post("/desktop/open", response_model=DesktopOpenResponse)
async def open_desktop_window(payload: DesktopOpenRequest) -> DesktopOpenResponse:
    """Focus the active desktop window and optionally navigate to a filtered view or game."""
    base_url = build_base_url(HOST, PORT)
    try:
        navigated_url = resolve_navigation_url(
            base_url,
            source_id=payload.source_id,
            game_id=payload.game_id,
            url=payload.url,
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_navigation_url", str(exc))

    handled = await asyncio.to_thread(
        desktop_controller.open_target,
        navigated_url,
    )
    window_active = desktop_controller.has_window()
    event_broker.publish(
        "desktop.navigate",
        {
            "handled": handled,
            "navigated_url": navigated_url,
            "source_id": payload.source_id,
            "game_id": payload.game_id,
        },
    )
    return DesktopOpenResponse(
        handled=handled,
        server_only=not window_active,
        window_active=window_active,
        navigated_url=navigated_url,
    )


@system_router.get("/events")
async def stream_global_events(
    request: Request,
    after: str | None = Query(default=None),
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """Stream global server events (jobs, manifests, overrides, desktop) over SSE."""
    raw_cursor = after if after is not None else last_event_id_header
    last_id: int | None = None
    if raw_cursor is not None and raw_cursor.strip():
        try:
            last_id = int(raw_cursor.strip())
        except ValueError:
            raise ApiError(422, "invalid_cursor", "Event cursor must be an integer event ID.")

    async def event_generator() -> AsyncIterator[str]:
        latest_id = event_broker.latest_event_id
        yield format_sse_event(
            "connected",
            {"latest_event_id": latest_id},
            event_id=str(latest_id),
        )
        effective_cursor = last_id if last_id is not None else latest_id
        async for evt in event_broker.subscribe(last_event_id=effective_cursor, heartbeat_interval=15.0):
            if await request.is_disconnected():
                break
            if evt is None:
                yield ": keepalive\n\n"
                continue
            yield evt.to_sse()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _build_schedules_response() -> SchedulesListResponse:
    cfg = schedule_runner.config
    gcfg = cfg.global_config
    tasks = [ScheduleTaskResource(**item) for item in schedule_runner.list_tasks()]
    return SchedulesListResponse(
        enabled=schedule_runner.is_enabled,
        source_file=cfg.source_path.name if cfg.source_path else None,
        tick_seconds=gcfg.tick_seconds,
        startup_delay_seconds=gcfg.startup_delay_seconds,
        skip_when_busy=gcfg.skip_when_busy,
        tasks=tasks,
    )


@system_router.get("/schedules", response_model=SchedulesListResponse)
async def list_schedules() -> SchedulesListResponse:
    """Return configured schedule.toml tasks and persisted execution timestamps."""
    return await asyncio.to_thread(_build_schedules_response)


@system_router.post("/schedules/reload", response_model=SchedulesListResponse)
async def reload_schedules() -> SchedulesListResponse:
    """Reload schedule.toml from disk and return the updated schedule table."""
    await asyncio.to_thread(schedule_runner.reload)
    return await asyncio.to_thread(_build_schedules_response)


@system_router.post("/schedules/{task_id}/run", response_model=JobResource)
async def trigger_schedule_task(task_id: str) -> Response:
    """Manually trigger a configured schedule.toml task immediately."""
    submission = await schedule_runner.run_task_now(task_id)
    return respond_with_job(submission)
