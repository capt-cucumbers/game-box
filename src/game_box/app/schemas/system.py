from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Public unauthenticated liveness check payload."""

    status: str
    app: str
    version: str
    api_version: str


class SystemCapabilitiesResponse(BaseModel):
    """Server configuration summary exposed to API clients."""

    app: str
    version: str
    api_version: str
    auth_required: bool
    max_concurrent_jobs: int
    pending_queue_max: int
    desktop_window_active: bool
    sources: list[str]
    meta_providers: list[str]
    global_modules: list[str]


class DesktopOpenRequest(BaseModel):
    """Payload accepted by POST /api/v1/desktop/open."""

    source_id: str | None = None
    game_id: str | None = None
    url: str | None = None


class DesktopOpenResponse(BaseModel):
    """Result returned by POST /api/v1/desktop/open."""

    handled: bool
    server_only: bool
    window_active: bool
    navigated_url: str | None = None


class ScheduleTaskResource(BaseModel):
    """Runtime status summary for a single task configured in schedule.toml."""

    id: str
    enabled: bool
    operation: str
    module: str | None = None
    steps: list[str] = []
    sources: list[str] = []
    exclude_sources: list[str] = []
    run_on_startup: bool = False
    every: str | None = None
    at: str | None = None
    days: list[str] = []
    min_interval: str | None = None
    catch_up: bool = True
    last_run_at: float | None = None
    last_success_at: float | None = None
    last_status: str | None = None
    last_job_id: str | None = None
    last_skip_reason: str | None = None
    next_run_at: float | None = None


class SchedulesListResponse(BaseModel):
    """Summary of scheduler state and configured tasks from GET /api/v1/schedules."""

    enabled: bool
    source_file: str | None = None
    tick_seconds: int
    startup_delay_seconds: int
    skip_when_busy: bool
    tasks: list[ScheduleTaskResource]
