import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from game_box.app.config import (
    APP_NAME,
    BASE_DIR,
    HOST,
    LOG_LEVEL,
    PORT,
    RELOAD,
    is_allowed_host,
    is_allowed_origin,
)
from game_box.app.db import init_db, reconcile_interrupted_jobs
from game_box.app.errors import (
    ApiError,
    api_error_handler,
    error_payload,
    format_http_exception,
    format_validation_exception,
    is_v1_api_request,
)
from game_box.app.executor import executor
from game_box.app.routes.media import media_router
from game_box.app.routes.pages import pages_router
from game_box.app.routes.v1 import api_v1_router
from game_box.app.schedule_runner import schedule_runner
from game_box.app.schemas.system import HealthResponse
from game_box.core.logger import setup_logger

logger = logging.getLogger(__name__)


try:
    APP_VERSION: str = pkg_version("game-box")
except PackageNotFoundError:
    APP_VERSION = "2.0.0"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize logging/job state on startup and manage background scheduler lifecycle cleanly."""
    setup_logger(verbose=LOG_LEVEL.upper() == "DEBUG")
    init_db()
    reconcile_interrupted_jobs()
    schedule_task = schedule_runner.start()
    startup_task = None if schedule_task is not None else await executor.start_startup_auto_sync()
    try:
        yield
    finally:
        await schedule_runner.stop()
        if startup_task is not None and not startup_task.done():
            sync_job_id = executor.startup_sync_job_id
            if sync_job_id:
                await executor.cancel_job(sync_job_id)
            else:
                startup_task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(startup_task, return_exceptions=True)


app: FastAPI = FastAPI(title="GameBox API", version=APP_VERSION, lifespan=lifespan)

app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Serialize HTTPException uniformly using the v1 error envelope under /api/v1."""
    if is_v1_api_request(request):
        return format_http_exception(exc)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=getattr(exc, "headers", None) or {},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Serialize validation errors uniformly using the v1 error envelope under /api/v1."""
    if is_v1_api_request(request):
        return format_validation_exception(exc)
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.middleware("http")
async def enforce_local_origin(
    request: Request,
    call_next: Callable[[Request], Any],
) -> Response:
    """Reject untrusted Host/Origin requests and apply local caching policy headers."""
    host = request.headers.get("host")
    if not is_allowed_host(host):
        if is_v1_api_request(request):
            return JSONResponse(status_code=403, content=error_payload("forbidden_host", "Forbidden host."))
        return JSONResponse(status_code=403, content={"detail": "Forbidden host."})

    path = request.url.path
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and (path.startswith("/api/") or path.startswith("/ui/")):
        origin = request.headers.get("origin")
        if not is_allowed_origin(origin):
            if is_v1_api_request(request):
                return JSONResponse(
                    status_code=403,
                    content=error_payload("forbidden_origin", "Forbidden cross-origin request."),
                )
            return JSONResponse(status_code=403, content={"detail": "Forbidden cross-origin request."})

    response = await call_next(request)
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    elif path == "/" or path.startswith("/ui/") or (path.startswith("/api/v1/jobs") and not path.endswith("/events")):
        response.headers["Cache-Control"] = "no-store"
    return response


static_dir = BASE_DIR / "web" / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/health", response_model=HealthResponse, tags=["system"])
def health() -> dict[str, str]:
    """Return unauthenticated liveness status for LauncherBridge and desktop startup."""
    return {
        "status": "ok",
        "app": APP_NAME,
        "version": APP_VERSION,
        "api_version": "v1",
    }


app.include_router(pages_router)
app.include_router(media_router)
app.include_router(api_v1_router)


def main() -> None:
    """Launch the ASGI server for local web dashboard and API hosting."""
    uvicorn.run(
        "game_box.app.main:app",
        host=HOST,
        port=PORT,
        reload=RELOAD,
    )


if __name__ == "__main__":
    main()
