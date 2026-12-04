import asyncio
import contextlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from game_box.app.config import BASE_DIR
from game_box.app.db import ScheduledTaskModel, get_db
from game_box.app.errors import ApiError
from game_box.app.events import event_broker
from game_box.app.executor import (
    JobSubmissionResult,
    _get_cached_managers,
    _registry,
    executor,
    get_game_orchestrator,
    get_plugin_managers,
)
from game_box.app.schemas.meta import MetaJobRequest
from game_box.app.services.library_service import resolve_module_callback
from game_box.app.services.meta_service import run_meta_job
from game_box.core.base.config import load_toml_cached
from game_box.core.services.launcher_bridge import LauncherBridgeClient
from game_box.core.services.tool_runner import ToolRunner
from game_box.modules.nonsteamupdater.config import NonSteamUpdaterConfig

logger = logging.getLogger(__name__)

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdSMHD])\s*$")
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")
_DURATION_MULTIPLIERS: dict[str, float] = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
}
_WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}

_DEFAULT_MODULE_ACTIONS: dict[str, str] = {
    "ignoresgenerator": "generate_duplicates",
    "launchboxupdater": "update_all",
    "playniteupdater": "update_all",
    "nonsteamupdater": "update_all",
    "backuphandler": "backup_all",
}

_BRIDGE_DEFAULTS: dict[str, tuple[str, str]] = {
    "launchboxupdater": ("LaunchBox", "http://127.0.0.1:58100"),
    "playniteupdater": ("Playnite", "http://127.0.0.1:58101"),
}

_DISALLOWED_SCHEDULED_MODULES: frozenset[str] = frozenset()

ScheduleOperationType = Literal["sync", "meta", "link", "verify", "module", "chain"]


class ScheduleGlobalConfig(BaseModel):
    """Global scheduler runtime settings loaded from [global] in schedule.toml."""

    enabled: bool = True
    tick_seconds: int = Field(default=60, ge=5, le=3600)
    startup_delay_seconds: int = Field(default=15, ge=0, le=600)
    skip_when_busy: bool = True
    max_catch_up_per_tick: int = Field(default=1, ge=1, le=10)


class ScheduleTaskConfig(BaseModel):
    """Single scheduled task definition loaded from [task.<id>] in schedule.toml."""

    id: str
    enabled: bool = True
    operation: ScheduleOperationType
    sources: list[str] = Field(default_factory=list)
    exclude_sources: list[str] = Field(default_factory=list)
    module: str | None = None
    action: str | None = None
    steps: list[str] = Field(default_factory=list)
    run_on_startup: bool = False
    every: str | None = None
    at: str | None = None
    days: list[str] = Field(default_factory=list)
    min_interval: str | None = None
    catch_up: bool = True


@dataclass(frozen=True)
class ScheduleConfig:
    """Parsed schedule.toml configuration with global settings and named tasks."""

    global_config: ScheduleGlobalConfig
    tasks: dict[str, ScheduleTaskConfig]
    source_path: Path | None = None


@dataclass(frozen=True)
class TaskRunState:
    """In-memory snapshot of a ScheduledTaskModel database row."""

    task_id: str
    last_run_at: float | None = None
    last_success_at: float | None = None
    last_status: str | None = None
    last_job_id: str | None = None
    last_skip_reason: str | None = None


def parse_duration_seconds(raw: str | None) -> float | None:
    """Parse a human duration like '30m', '6h', or '7d' into seconds."""
    if not raw or not raw.strip():
        return None
    match = _DURATION_RE.match(raw)
    if not match:
        logger.warning(f"Invalid schedule duration '{raw}'; expected e.g. '30m', '6h', '1d'.")
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    if amount <= 0:
        return None
    return amount * _DURATION_MULTIPLIERS[unit]


def parse_time_of_day(raw: str | None) -> tuple[int, int] | None:
    """Parse a 24-hour 'HH:MM' wall-clock time string."""
    if not raw or not raw.strip():
        return None
    match = _TIME_RE.match(raw)
    if not match:
        logger.warning(f"Invalid schedule time '{raw}'; expected 'HH:MM'.")
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        logger.warning(f"Out-of-range schedule time '{raw}'.")
        return None
    return hour, minute


def normalize_weekdays(days: list[str]) -> set[int]:
    """Normalize weekday names ('mon'..'sun') into Python weekday integers (0..6)."""
    result: set[int] = set()
    for raw in days:
        key = raw.strip().lower()
        if key in _WEEKDAY_MAP:
            result.add(_WEEKDAY_MAP[key])
        elif key:
            logger.warning(f"Ignoring unknown schedule weekday '{raw}'.")
    return result


def latest_scheduled_window(now_ts: float, *, hour: int, minute: int, weekdays: set[int] | None = None) -> float:
    """Return the most recent local timestamp <= now_ts matching HH:MM and optional weekdays."""
    now_dt = datetime.fromtimestamp(now_ts)
    candidate = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > now_dt:
        candidate -= timedelta(days=1)
    if weekdays:
        for _ in range(8):
            if candidate.weekday() in weekdays:
                break
            candidate -= timedelta(days=1)
    return candidate.timestamp()


def compute_next_run_at(task: ScheduleTaskConfig, state: TaskRunState, *, now: float) -> float | None:
    """Estimate the next scheduled unix timestamp for a task (or None if disabled/unscheduled)."""
    if not task.enabled:
        return None

    every_sec = parse_duration_seconds(task.every)
    tod = parse_time_of_day(task.at)
    weekdays = normalize_weekdays(task.days)
    last_ref = state.last_success_at or state.last_run_at

    if tod is not None:
        hour, minute = tod
        now_dt = datetime.fromtimestamp(now)
        candidate = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now_dt:
            candidate += timedelta(days=1)
        if weekdays:
            for _ in range(8):
                if candidate.weekday() in weekdays:
                    break
                candidate += timedelta(days=1)
        return candidate.timestamp()

    if every_sec is not None:
        if last_ref is None:
            return now if task.catch_up or task.run_on_startup else now + every_sec
        return max(now, last_ref + every_sec)

    return None


def is_task_due(
    task: ScheduleTaskConfig,
    state: TaskRunState,
    *,
    now: float,
    boot_time: float,
    is_startup_pass: bool = False,
) -> tuple[bool, str]:
    """Evaluate whether a scheduled task should fire now, returning (is_due, reason)."""
    if not task.enabled:
        return False, "disabled"

    min_sec = parse_duration_seconds(task.min_interval)
    if min_sec is not None and state.last_run_at is not None and (now - state.last_run_at) < min_sec:
        return False, "min_interval"

    if is_startup_pass and task.run_on_startup:
        return True, "startup"

    every_sec = parse_duration_seconds(task.every)
    tod = parse_time_of_day(task.at)
    weekdays = normalize_weekdays(task.days)
    last_ref = state.last_success_at or state.last_run_at

    if tod is not None:
        hour, minute = tod
        window_ts = latest_scheduled_window(now, hour=hour, minute=minute, weekdays=weekdays or None)
        if last_ref is None:
            if task.catch_up:
                return True, "catch_up"
            if window_ts >= boot_time:
                return True, "scheduled_window"
            return False, "waiting_window"
        if last_ref < window_ts:
            if every_sec is not None and (now - last_ref) < every_sec and not task.catch_up:
                return False, "interval_not_elapsed"
            if task.catch_up or window_ts >= boot_time:
                return True, "catch_up" if window_ts < boot_time else "scheduled_window"
        return False, "waiting_window"

    if every_sec is not None:
        if last_ref is None:
            if task.catch_up:
                return True, "catch_up"
            if (now - boot_time) >= every_sec:
                return True, "interval"
            return False, "waiting_interval"
        if (now - last_ref) >= every_sec:
            return True, "interval"
        return False, "waiting_interval"

    return False, "no_trigger"


def load_schedule_config(base_dir: Path = BASE_DIR, *, reload: bool = False) -> ScheduleConfig:
    """Load schedule.toml (falling back to schedule.dist.toml) into validated Pydantic models."""
    live_path = base_dir / "schedule.toml"
    dist_path = base_dir / "schedule.dist.toml"
    target = live_path if live_path.is_file() else (dist_path if dist_path.is_file() else None)
    if target is None:
        return ScheduleConfig(global_config=ScheduleGlobalConfig(enabled=False), tasks={}, source_path=None)

    raw = load_toml_cached(target, reload=reload)
    if not isinstance(raw, dict):
        return ScheduleConfig(global_config=ScheduleGlobalConfig(enabled=False), tasks={}, source_path=target)

    raw_global = raw.get("global", {})
    if not isinstance(raw_global, dict):
        raw_global = {}
    try:
        global_cfg = ScheduleGlobalConfig(**raw_global)
    except Exception as exc:
        logger.warning(f"Invalid [global] section in {target.name}: {exc}; using defaults.")
        global_cfg = ScheduleGlobalConfig()

    raw_tasks = raw.get("task", {})
    if not isinstance(raw_tasks, dict):
        raw_tasks = {}

    tasks: dict[str, ScheduleTaskConfig] = {}
    for task_id, task_data in raw_tasks.items():
        if not isinstance(task_data, dict):
            continue
        clean_id = str(task_id).strip()
        if not clean_id:
            continue
        try:
            tasks[clean_id] = ScheduleTaskConfig(id=clean_id, **task_data)
        except Exception as exc:
            logger.warning(f"Skipping invalid [task.{clean_id}] in {target.name}: {exc}")

    return ScheduleConfig(global_config=global_cfg, tasks=tasks, source_path=target)


def _is_module_enabled(module_name: str, base_dir: Path = BASE_DIR) -> bool:
    """Check whether an extension module is enabled in modules.toml."""
    clean = module_name.strip().lower()
    modules_cfg = load_toml_cached(base_dir / "modules.toml")
    if not isinstance(modules_cfg, dict):
        return clean == "ignoresgenerator"
    section = modules_cfg.get(clean)
    if not isinstance(section, dict):
        return clean == "ignoresgenerator"
    default_enabled = clean == "ignoresgenerator"
    val = section.get("enabled", default_enabled)
    return bool(val)


def _check_module_precondition(module_name: str, base_dir: Path = BASE_DIR) -> str | None:
    """Return a skip reason string if a scheduled module should be skipped, else None."""
    clean = module_name.strip().lower()
    if clean in _DISALLOWED_SCHEDULED_MODULES or clean not in _DEFAULT_MODULE_ACTIONS:
        return "module_not_schedulable"

    if not _is_module_enabled(clean, base_dir=base_dir):
        return "module_disabled"

    if clean in _BRIDGE_DEFAULTS:
        launcher_name, default_url = _BRIDGE_DEFAULTS[clean]
        modules_cfg = load_toml_cached(base_dir / "modules.toml")
        section = modules_cfg.get(clean, {}) if isinstance(modules_cfg, dict) else {}
        if not isinstance(section, dict):
            section = {}
        bridge_url = str(section.get("bridge_url") or default_url).strip()
        bridge_token = str(section.get("bridge_token") or "").strip()
        client = LauncherBridgeClient(bridge_url, launcher_name=launcher_name, token=bridge_token)
        if not client.is_reachable():
            return "launcher_not_running"

    if clean == "nonsteamupdater":
        cfg = NonSteamUpdaterConfig.load()
        if cfg.check_steam_running:
            runner = ToolRunner(cfg.non_steam_updater_dir, tool_name="Non-Steam updater")
            if runner.is_process_running("steam.exe"):
                return "steam_running"

    return None


def resolve_target_sources(sources: list[str], exclude_sources: list[str]) -> list[str]:
    """Resolve active enabled source IDs from optional allow/exclude lists."""
    enabled_sources = [src for src, plugin in _registry.items() if getattr(plugin, "enabled", True)]
    excluded = {s.strip().lower() for s in exclude_sources if s and s.strip()}

    if sources:
        requested = [s.strip().lower() for s in sources if s and s.strip()]
        enabled_set = set(enabled_sources)
        return [s for s in requested if s in enabled_set and s not in excluded]
    return [s for s in enabled_sources if s not in excluded]


def _run_sync_sources(source_ids: list[str]) -> dict[str, Any]:
    """Sequentially sync manifests for the requested sources."""
    synced: list[str] = []
    failed: dict[str, str] = {}
    for src in source_ids:
        app = get_plugin_managers(src)
        if not app or not app.game_manager:
            continue
        try:
            app.game_manager.sync_manifest(force_reload=True)
            synced.append(src)
        except Exception as exc:
            logger.warning(f"Scheduled sync failed for '{src}': {exc}")
            failed[src] = str(exc)
    if synced:
        event_broker.publish("manifest.updated", {"scope": "scheduled", "sources": synced})
    return {"ok": not failed, "sources": synced, "failed": failed}


def _run_verify_sources(source_ids: list[str]) -> dict[str, Any]:
    """Run integrity verification across the requested sources."""
    orch = get_game_orchestrator()
    subset_registry = {src: _registry[src] for src in source_ids if src in _registry}
    summary = orch.run_bulk_game_operation(
        subset_registry,
        "verify_game",
        manager_getter=_get_cached_managers,
    )
    return {"ok": True, "sources": source_ids, "summary": summary}


def _run_link_sources(source_ids: list[str]) -> dict[str, Any]:
    """Run cross-provider ID linking across the requested sources."""
    orch = get_game_orchestrator()
    subset_registry = {src: _registry[src] for src in source_ids if src in _registry}
    summary = orch.run_bulk_game_operation(
        subset_registry,
        "link_game",
        manager_getter=_get_cached_managers,
    )
    return {"ok": True, "sources": source_ids, "summary": summary}


def _run_meta_sources(source_ids: list[str]) -> dict[str, Any]:
    """Run missing metadata & media backfill across the requested sources."""
    results: dict[str, Any] = {}
    failed: dict[str, str] = {}
    for src in source_ids:
        try:
            payload = MetaJobRequest(mode="download", scope="meta", selection="missing", source_id=src)
            results[src] = run_meta_job(payload)
        except Exception as exc:
            logger.warning(f"Scheduled meta backfill failed for '{src}': {exc}")
            failed[src] = str(exc)
    return {"ok": not failed, "sources": source_ids, "results": results, "failed": failed}


def _run_module_action(
    module_name: str,
    *,
    action: str | None = None,
    source_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Invoke a global or per-source module action safely."""
    clean_module = module_name.strip().lower()
    resolved_action = (action or _DEFAULT_MODULE_ACTIONS.get(clean_module) or "").strip()
    if not resolved_action:
        raise ApiError(422, "invalid_module_action", f"No default action known for module '{clean_module}'.")

    # Try global callback first (ignoresgenerator, launchboxupdater, playniteupdater, nonsteamupdater).
    try:
        _aid, _cat, fn = resolve_module_callback(action=resolved_action, module=clean_module)
        result = fn()
        return {"ok": True, "module": clean_module, "action": resolved_action, "result": result}
    except ApiError:
        pass

    # Fallback to per-source invocation (e.g. backuphandler).
    targets = source_ids if source_ids is not None else resolve_target_sources([], [])
    executed: list[str] = []
    failed: dict[str, str] = {}
    for src in targets:
        try:
            _aid, _cat, fn = resolve_module_callback(action=resolved_action, module=clean_module, source_id=src)
            fn()
            executed.append(src)
        except ApiError:
            continue
        except Exception as exc:
            logger.warning(f"Scheduled module '{clean_module}' failed for '{src}': {exc}")
            failed[src] = str(exc)
    return {"ok": not failed, "module": clean_module, "action": resolved_action, "sources": executed, "failed": failed}


class ScheduleRunner:
    """In-app asyncio scheduler that evaluates schedule.toml and dispatches jobs to executor."""

    def __init__(self, *, base_dir: Path = BASE_DIR) -> None:
        self._base_dir: Path = base_dir
        self._config: ScheduleConfig = load_schedule_config(base_dir=base_dir, reload=True)
        self._task: asyncio.Task[None] | None = None
        self._boot_time: float = time.time()
        self._startup_pass_done: bool = False

    @property
    def config(self) -> ScheduleConfig:
        """Return the currently loaded ScheduleConfig."""
        return self._config

    @property
    def is_enabled(self) -> bool:
        """Return True when schedule.toml is loaded and [global].enabled is True."""
        return self._config.global_config.enabled and self._config.source_path is not None

    def reload(self) -> ScheduleConfig:
        """Reload schedule.toml from disk."""
        self._config = load_schedule_config(base_dir=self._base_dir, reload=True)
        return self._config

    def _read_state(self, task_id: str) -> TaskRunState:
        with get_db() as db:
            row = db.query(ScheduledTaskModel).filter(ScheduledTaskModel.task_id == task_id).first()
            if row is None:
                return TaskRunState(task_id=task_id)
            return TaskRunState(
                task_id=row.task_id,
                last_run_at=row.last_run_at,
                last_success_at=row.last_success_at,
                last_status=row.last_status,
                last_job_id=row.last_job_id,
                last_skip_reason=row.last_skip_reason,
            )

    def _read_all_states(self) -> dict[str, TaskRunState]:
        with get_db() as db:
            rows = db.query(ScheduledTaskModel).all()
            return {
                row.task_id: TaskRunState(
                    task_id=row.task_id,
                    last_run_at=row.last_run_at,
                    last_success_at=row.last_success_at,
                    last_status=row.last_status,
                    last_job_id=row.last_job_id,
                    last_skip_reason=row.last_skip_reason,
                )
                for row in rows
            }

    def _record_state(
        self,
        task_id: str,
        *,
        last_run_at: float | None = None,
        last_success_at: float | None = None,
        last_status: str | None = None,
        last_job_id: str | None = None,
        last_skip_reason: str | None = None,
    ) -> None:
        now = time.time()
        with get_db() as db:
            row = db.query(ScheduledTaskModel).filter(ScheduledTaskModel.task_id == task_id).first()
            if row is None:
                row = ScheduledTaskModel(task_id=task_id, updated_at=now)
                db.add(row)
            if last_run_at is not None:
                row.last_run_at = last_run_at
            if last_success_at is not None:
                row.last_success_at = last_success_at
            if last_status is not None:
                row.last_status = last_status
            if last_job_id is not None:
                row.last_job_id = last_job_id
            row.last_skip_reason = last_skip_reason
            row.updated_at = now
            db.commit()

    def check_preconditions(self, task: ScheduleTaskConfig) -> str | None:
        """Return a skip reason if the task cannot run right now, else None."""
        if task.operation == "module":
            if not task.module:
                return "missing_module"
            return _check_module_precondition(task.module, base_dir=self._base_dir)

        if task.operation == "chain":
            if not task.steps:
                return "empty_chain"
            for step in task.steps:
                clean = step.strip().lower()
                if clean in _DISALLOWED_SCHEDULED_MODULES:
                    return "module_not_schedulable"
            return None

        sources = resolve_target_sources(task.sources, task.exclude_sources)
        if not sources:
            return "no_enabled_sources"
        return None

    def _build_callable(self, task: ScheduleTaskConfig) -> tuple[str, Any]:
        """Build (job_category, callable) for a scheduled task."""
        sources = resolve_target_sources(task.sources, task.exclude_sources)

        if task.operation == "sync":
            return "sync", lambda: _run_sync_sources(sources)
        if task.operation == "meta":
            return "meta", lambda: _run_meta_sources(sources)
        if task.operation == "link":
            return "meta", lambda: _run_link_sources(sources)
        if task.operation == "verify":
            return "verify", lambda: _run_verify_sources(sources)
        if task.operation == "module":
            mod = (task.module or "").strip().lower()
            cat = "backup" if mod == "backuphandler" else "module"
            return cat, lambda: _run_module_action(mod, action=task.action, source_ids=sources)

        # chain
        def _run_chain() -> dict[str, Any]:
            step_results: list[dict[str, Any]] = []
            for raw_step in task.steps:
                step = raw_step.strip().lower()
                if step == "sync":
                    step_results.append({"step": step, "result": _run_sync_sources(sources)})
                elif step == "meta":
                    step_results.append({"step": step, "result": _run_meta_sources(sources)})
                elif step == "link":
                    step_results.append({"step": step, "result": _run_link_sources(sources)})
                elif step == "verify":
                    step_results.append({"step": step, "result": _run_verify_sources(sources)})
                else:
                    skip_reason = _check_module_precondition(step, base_dir=self._base_dir)
                    if skip_reason:
                        step_results.append({"step": step, "skipped": True, "reason": skip_reason})
                        continue
                    step_results.append({"step": step, "result": _run_module_action(step, source_ids=sources)})
            return {"ok": True, "steps": step_results}

        return "sync", _run_chain

    async def dispatch_task(self, task: ScheduleTaskConfig, *, trigger: str) -> JobSubmissionResult | None:
        """Check preconditions and submit a scheduled task through the job executor."""
        skip_reason = await asyncio.to_thread(self.check_preconditions, task)
        if skip_reason is not None:
            logger.info(f"Skipping scheduled task '{task.id}' ({trigger}): {skip_reason}")
            self._record_state(task.id, last_status="skipped", last_skip_reason=skip_reason)
            event_broker.publish(
                "schedule.skipped",
                {"task_id": task.id, "trigger": trigger, "reason": skip_reason},
            )
            return None

        category, inner_fn = self._build_callable(task)

        def _tracked_fn() -> Any:
            try:
                res = inner_fn()
                ok = res.get("ok", True) if isinstance(res, dict) else bool(res is not False)
                finished = time.time()
                self._record_state(
                    task.id,
                    last_success_at=finished if ok else None,
                    last_status="completed" if ok else "failed",
                    last_skip_reason=None,
                )
                return res
            except Exception:
                self._record_state(task.id, last_status="failed", last_skip_reason=None)
                raise

        now = time.time()
        submission = await executor.submit_callable(
            command=f"schedule:{task.id}",
            title=f"[scheduled] {task.id}",
            category=category,
            operation=f"schedule.{task.operation}",
            payload={"task_id": task.id, "trigger": trigger, "operation": task.operation},
            fn=_tracked_fn,
            conflict_policy="queue",
        )
        job_id = str(submission.job.get("id") or "")
        self._record_state(
            task.id,
            last_run_at=now,
            last_status="queued" if submission.outcome == "queued" else "running",
            last_job_id=job_id or None,
            last_skip_reason=None,
        )
        event_broker.publish(
            "schedule.triggered",
            {"task_id": task.id, "trigger": trigger, "job_id": job_id, "outcome": submission.outcome},
        )
        return submission

    async def run_task_now(self, task_id: str) -> JobSubmissionResult:
        """Manually trigger a configured scheduled task immediately via API."""
        task = self._config.tasks.get(task_id)
        if task is None:
            raise ApiError(404, "schedule_task_not_found", f"Scheduled task '{task_id}' not found.")
        submission = await self.dispatch_task(task, trigger="manual")
        if submission is None:
            state = self._read_state(task_id)
            raise ApiError(
                409,
                "schedule_precondition_unmet",
                f"Scheduled task '{task_id}' was skipped ({state.last_skip_reason or 'precondition_unmet'}).",
            )
        return submission

    def _is_executor_busy(self) -> bool:
        """Return True when the executor already has active or queued jobs."""
        with executor._state_lock:
            return bool(executor._active_jobs or executor._pending_queue)

    async def tick(self, *, now: float | None = None, is_startup_pass: bool = False) -> list[str]:
        """Evaluate all tasks once and dispatch due jobs (up to max_catch_up_per_tick)."""
        if not self.is_enabled:
            return []

        gcfg = self._config.global_config
        if gcfg.skip_when_busy and self._is_executor_busy():
            return []

        ts = time.time() if now is None else now
        states = self._read_all_states()
        dispatched: list[str] = []

        for task in self._config.tasks.values():
            state = states.get(task.id, TaskRunState(task_id=task.id))
            due, reason = is_task_due(
                task,
                state,
                now=ts,
                boot_time=self._boot_time,
                is_startup_pass=is_startup_pass,
            )
            if not due:
                continue

            sub = await self.dispatch_task(task, trigger=reason)
            if sub is not None:
                dispatched.append(task.id)
                if len(dispatched) >= gcfg.max_catch_up_per_tick:
                    break

        return dispatched

    async def _loop(self) -> None:
        """Background asyncio loop honoring startup delay and tick_seconds."""
        gcfg = self._config.global_config
        if gcfg.startup_delay_seconds > 0:
            await asyncio.sleep(gcfg.startup_delay_seconds)

        if not self._startup_pass_done:
            self._startup_pass_done = True
            with contextlib.suppress(Exception):
                await self.tick(is_startup_pass=True)

        while True:
            await asyncio.sleep(self._config.global_config.tick_seconds)
            try:
                await self.tick(is_startup_pass=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"ScheduleRunner tick error: {exc}")

    def start(self) -> asyncio.Task[None] | None:
        """Start the background scheduler loop if enabled in schedule.toml."""
        self.reload()
        self._boot_time = time.time()
        self._startup_pass_done = False
        if not self.is_enabled:
            return None
        if self._task is not None and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self._loop(), name="gamebox_schedule_runner")
        logger.info(
            f"Started ScheduleRunner ({len(self._config.tasks)} task(s) from "
            f"{self._config.source_path.name if self._config.source_path else 'defaults'})"
        )
        return self._task

    async def stop(self) -> None:
        """Cancel and await the background scheduler loop cleanly."""
        if self._task is None:
            return
        if not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None

    def list_tasks(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Return serializable status summaries for all configured scheduled tasks."""
        ts = time.time() if now is None else now
        states = self._read_all_states()
        items: list[dict[str, Any]] = []
        for task in self._config.tasks.values():
            state = states.get(task.id, TaskRunState(task_id=task.id))
            items.append(
                {
                    "id": task.id,
                    "enabled": task.enabled,
                    "operation": task.operation,
                    "module": task.module,
                    "steps": list(task.steps),
                    "sources": list(task.sources),
                    "exclude_sources": list(task.exclude_sources),
                    "run_on_startup": task.run_on_startup,
                    "every": task.every,
                    "at": task.at,
                    "days": list(task.days),
                    "min_interval": task.min_interval,
                    "catch_up": task.catch_up,
                    "last_run_at": state.last_run_at,
                    "last_success_at": state.last_success_at,
                    "last_status": state.last_status,
                    "last_job_id": state.last_job_id,
                    "last_skip_reason": state.last_skip_reason,
                    "next_run_at": compute_next_run_at(task, state, now=ts),
                }
            )
        return items


schedule_runner: ScheduleRunner = ScheduleRunner()
