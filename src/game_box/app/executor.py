import asyncio
import collections
import contextlib
import json
import logging
import queue
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from game_box.app.config import MAX_CONCURRENT_JOBS, PENDING_QUEUE_MAX
from game_box.app.db import JobModel, get_db
from game_box.app.errors import ApiError
from game_box.app.events import event_broker
from game_box.app.scheduler import (
    QueuedJobSnapshot,
    build_job_signature,
    evaluate_submission,
    normalize_conflict_policy,
)
from game_box.app.task_names import format_legacy_job_title
from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import JobRecord
from game_box.core.logger import ACTIVE_JOB_ID, JOB_LOG_DIR, close_job_logger, subscribe
from game_box.core.orchestrators.game import GameOrchestrator
from game_box.core.orchestrators.meta import MetaOrchestrator
from game_box.core.plugin import SourceApp, SourcePlugin
from game_box.core.registry import load_registry

logger = logging.getLogger(__name__)

TERMINAL_STATUSES: tuple[str, ...] = ("completed", "failed", "cancelled")
TELEMETRY_BUFFER_MAX: int = 5000
PERSISTED_LOG_REPLAY_MAX: int = 2000
STREAM_HEARTBEAT_SECONDS: float = 15.0


def read_log_tail(log_file: Path, limit: int = PERSISTED_LOG_REPLAY_MAX) -> tuple[list[str], int]:
    """Stream a log file in O(limit) memory, returning (tail_lines, start_seq_index)."""
    if limit <= 0 or not log_file.exists():
        return [], 0
    tail: collections.deque[str] = collections.deque(maxlen=limit)
    total = 0
    with log_file.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            tail.append(raw_line.rstrip("\r\n"))
            total += 1
    lines = list(tail)
    start_idx = max(0, total - len(lines))
    return lines, start_idx


thread_executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="job_worker")

_registry: dict[str, SourcePlugin] = load_registry()
_managers_cache: dict[str, SourceApp] = {}


@dataclass(frozen=True)
class JobSubmissionResult:
    """Structured result returned by executor job submission."""

    job: JobRecord
    outcome: str  # "started" | "queued" | "coalesced"


class IJobExecutor(ABC):
    """Abstract base executor interface enforcing typed job management methods."""

    @abstractmethod
    async def submit_callable(
        self,
        *,
        command: str,
        category: str,
        operation: str,
        fn: Callable[[], Any],
        title: str | None = None,
        payload: dict[str, Any] | None = None,
        lock_group: str | None = None,
        conflict_policy: str | None = None,
        idempotency_key: str | None = None,
        wire_prompts_for_source: str | None = None,
        job_id: str | None = None,
    ) -> JobSubmissionResult:
        """Schedule a typed Python callable through the category scheduler."""
        pass

    @abstractmethod
    async def cancel_job(self, job_id: str) -> tuple[bool, str]:
        """Cancel a running or pending job."""
        pass

    @abstractmethod
    async def send_input(self, job_id: str, data: str) -> bool:
        """Inject interactive user input into the task stdio."""
        pass

    @abstractmethod
    async def stream_output(
        self,
        job_id: str,
        after: str | int | None = None,
        *,
        include_heartbeat: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream cursor-resumable telemetry frames line-by-line for a specific task."""
        pass

    @abstractmethod
    async def get_status(self, job_id: str) -> JobRecord | None:
        """Query metadata and state of the execution record."""
        pass

    @abstractmethod
    def clear_jobs(self, only_completed: bool = False) -> None:
        """Delete job history records from the database."""
        pass


_managers_lock: threading.RLock = threading.RLock()
_meta_orchestrator: MetaOrchestrator | None = None
_game_orchestrator: GameOrchestrator | None = None


@dataclass(frozen=True)
class _QueuedJob:
    """In-memory pending/active descriptor held by SubprocessJobExecutor."""

    job_id: str
    command: str
    category: str
    operation: str
    lock_group: str | None
    signature: str
    title: str | None = None
    fn: Callable[[], Any] | None = None
    wire_prompts_for_source: str | None = None


def get_meta_orchestrator() -> MetaOrchestrator:
    """Return the shared lazy-instantiated MetaOrchestrator for the web app."""
    global _meta_orchestrator
    with _managers_lock:
        if _meta_orchestrator is None:
            _meta_orchestrator = MetaOrchestrator()
        return _meta_orchestrator


def get_game_orchestrator() -> GameOrchestrator:
    """Return the shared lazy-instantiated GameOrchestrator bound to MetaOrchestrator."""
    global _game_orchestrator
    with _managers_lock:
        if _game_orchestrator is None:
            _game_orchestrator = GameOrchestrator(meta_orchestrator=get_meta_orchestrator())
        return _game_orchestrator


def get_plugin_managers(source_id: str) -> SourceApp | None:
    """Initializes and returns cached managers for the given source_id without blocking on auto_sync."""
    with _managers_lock:
        if source_id in _managers_cache:
            return _managers_cache[source_id]

        if not (plugin := _registry.get(source_id)):
            return None

        managers = plugin.initialize(meta_orchestrator=get_meta_orchestrator(), run_auto_sync=False)
        _managers_cache[source_id] = managers
        return managers


def invalidate_ignores_cache(source_id: str | None = None) -> None:
    """Clear cached ignore mappings on active SourceApp GameManagers after ignore mutations."""
    with _managers_lock:
        targets = (
            [_managers_cache[source_id]]
            if source_id and source_id in _managers_cache
            else list(_managers_cache.values())
        )
    for app in targets:
        gm = getattr(app, "game_manager", None)
        if gm is not None:
            gm._ignores_data = None


def _get_cached_managers(source_id: str) -> tuple[BaseConfig, BaseGameManager] | None:
    """Returns cached (config, game_manager) tuple for GameOrchestrator bulk operations."""
    app = get_plugin_managers(source_id)
    if not app:
        return None
    return app.config, app.game_manager


class BaseJobExecutor(IJobExecutor):
    """Base class for task runners that manages output stream queues and job db status queries."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self._lock: threading.RLock = threading.RLock()
        self.active_output_queues: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}
        self.active_input_prompts: dict[str, str] = {}
        self.telemetry_buffers: dict[str, collections.deque[dict[str, Any]]] = {}
        self.line_counters: dict[str, int] = {}

    async def get_status(self, job_id: str) -> JobRecord | None:
        """Return the job metadata record for a job ID."""
        return await asyncio.to_thread(self.get_job, job_id)

    @staticmethod
    def _deserialize_result(raw: str | None) -> dict[str, Any] | None:
        """Decode persisted JSON job summary payload safely."""
        if not raw:
            return None
        try:
            decoded = json.loads(raw)
        except ValueError:
            return None
        return decoded if isinstance(decoded, dict) else {"value": decoded}

    @classmethod
    def _job_to_dict(cls, job: JobModel) -> JobRecord:
        """Convert a JobModel ORM row into its serialized JobRecord payload."""
        return {
            "id": job.id,
            "command": job.command,
            "title": job.title or format_legacy_job_title(job.command, operation=job.operation),
            "category": job.category,
            "status": job.status,
            "exit_code": job.exit_code,
            "created_at": job.created_at,
            "finished_at": job.finished_at,
            "operation": job.operation,
            "lock_group": job.lock_group,
            "started_at": job.started_at,
            "result": cls._deserialize_result(job.result_json),
            "error": job.error_message,
        }

    def get_job(self, job_id: str) -> JobRecord | None:
        """Query and return a job database record by its ID."""
        with get_db() as db:
            if job := db.query(JobModel).filter(JobModel.id == job_id).first():
                return self._job_to_dict(job)
        return None

    def query_jobs(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        category: str | None = None,
    ) -> tuple[list[JobRecord], int]:
        """List filtered jobs newest-first along with total matching count."""
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        with get_db() as db:
            query = db.query(JobModel)
            if status:
                query = query.filter(JobModel.status == status)
            if category:
                query = query.filter(JobModel.category == category)
            total = query.count()
            rows = query.order_by(JobModel.created_at.desc()).offset(safe_offset).limit(safe_limit).all()
            return [self._job_to_dict(row) for row in rows], total

    def _clear_job_memory_locked(self, job_id: str) -> None:
        """Clear in-memory telemetry, counters, and prompts for job_id while _lock is held."""
        self.telemetry_buffers.pop(job_id, None)
        self.line_counters.pop(job_id, None)
        self.active_input_prompts.pop(job_id, None)

    def _prune_old_buffers_locked(self, max_cached: int = 20) -> None:
        """Keep at most max_cached recent telemetry buffers in memory while _lock is held."""
        while len(self.telemetry_buffers) > max_cached:
            oldest_id = next(iter(self.telemetry_buffers))
            self._clear_job_memory_locked(oldest_id)

    def _delete_job_log_files(self, job_ids: list[str]) -> None:
        """Delete persisted per-job log files for removed history records."""
        for job_id in job_ids:
            log_file = JOB_LOG_DIR / f"{job_id}.log"
            with contextlib.suppress(OSError):
                log_file.unlink(missing_ok=True)

    def clear_jobs(self, only_completed: bool = False) -> None:
        """Delete jobs from database history and prune their cached buffers/log files."""
        with get_db() as db:
            query = db.query(JobModel)
            if only_completed:
                query = query.filter(JobModel.status.in_(list(TERMINAL_STATUSES)))
            deleted_ids = [row.id for row in query.with_entities(JobModel.id).all()]
            query.delete(synchronize_session=False)
            db.commit()

        with self._lock:
            if only_completed:
                for job_id in deleted_ids:
                    self._clear_job_memory_locked(job_id)
            else:
                self.telemetry_buffers.clear()
                self.line_counters.clear()
                self.active_input_prompts.clear()

        if deleted_ids:
            self._delete_job_log_files(deleted_ids)
        logger.info("Job history cleared")

    def delete_job(self, job_id: str) -> str:
        """Delete a single terminal job record and its log file."""
        with get_db() as db:
            job = db.query(JobModel).filter(JobModel.id == job_id).first()
            if not job:
                return "not_found"
            if job.status not in TERMINAL_STATUSES:
                return "active"
            db.delete(job)
            db.commit()

        with self._lock:
            self._clear_job_memory_locked(job_id)
        self._delete_job_log_files([job_id])
        return "deleted"

    def get_pending_prompt(self, job_id: str) -> str | None:
        """Return the active input prompt message waiting for job_id, if any."""
        with self._lock:
            return self.active_input_prompts.get(job_id)

    @staticmethod
    def _parse_after_seq(after: str | int | None) -> int:
        """Normalize an optional stream cursor into an integer line offset (-1 for start)."""
        if after is None or after == "":
            return -1
        try:
            return int(after)
        except (TypeError, ValueError):
            return -1

    def _read_persisted_lines(
        self, job_id: str, after_seq: int = -1, max_lines: int = PERSISTED_LOG_REPLAY_MAX
    ) -> list[dict[str, Any]]:
        """Read persisted log lines from disk with monotonic sequence numbers in O(max_lines) memory."""
        log_file = JOB_LOG_DIR / f"{job_id}.log"
        if not log_file.exists() or max_lines <= 0:
            return []
        try:
            now = time.time()
            if after_seq < 0:
                lines, start_idx = read_log_tail(log_file, limit=max_lines)
                return [
                    {
                        "type": "telemetry",
                        "job_id": job_id,
                        "source": "log",
                        "data": line,
                        "seq": idx,
                        "cursor": str(idx),
                        "timestamp": now,
                    }
                    for idx, line in enumerate(lines, start=start_idx)
                ]

            window: collections.deque[tuple[int, str]] = collections.deque(maxlen=max_lines)
            with log_file.open("r", encoding="utf-8", errors="replace") as f:
                for idx, raw_line in enumerate(f):
                    if idx > after_seq:
                        window.append((idx, raw_line.rstrip("\r\n")))
        except Exception:
            return []

        return [
            {
                "type": "telemetry",
                "job_id": job_id,
                "source": "log",
                "data": line,
                "seq": idx,
                "cursor": str(idx),
                "timestamp": now,
            }
            for idx, line in window
        ]

    def _broadcast_frames(self, job_id: str, frames: list[dict[str, Any]], *, clear_queues: bool = False) -> None:
        """Deliver frames to all active stream queues for a job."""
        if not frames and not clear_queues:
            return
        with self._lock:
            queues = (
                list(self.active_output_queues.pop(job_id, ()))
                if clear_queues
                else list(self.active_output_queues.get(job_id, ()))
            )
            loop = self.loop
        if not queues:
            return
        if not (loop and loop.is_running()):
            try:
                loop = asyncio.get_running_loop()
                self.loop = loop
            except RuntimeError:
                loop = None
        if loop and loop.is_running():
            for q in queues:
                for frame in frames:
                    loop.call_soon_threadsafe(q.put_nowait, frame)

    def _has_cached_replay_covering_locked(self, job_id: str, after_seq: int) -> bool:
        """Return True when in-memory telemetry buffer covers everything after after_seq while _lock is held."""
        cached_frames = self.telemetry_buffers.get(job_id)
        if not cached_frames:
            return False
        earliest_seq = int(cached_frames[0].get("seq", 0))
        return earliest_seq <= after_seq + 1

    def _read_stream_init_offloop(self, job_id: str, after_seq: int) -> tuple[JobRecord | None, list[dict[str, Any]]]:
        """Load job DB status and fallback disk lines on a worker thread without holding _lock."""
        status = self.get_job(job_id)
        with self._lock:
            has_cached = self._has_cached_replay_covering_locked(job_id, after_seq)
        disk_frames = [] if has_cached else self._read_persisted_lines(job_id, after_seq=after_seq)
        return status, disk_frames

    async def stream_output(
        self,
        job_id: str,
        after: str | int | None = None,
        *,
        include_heartbeat: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield output frames for a job without blocking the event loop under _lock."""
        if not (self.loop and self.loop.is_running()):
            self.loop = asyncio.get_running_loop()
        after_seq = self._parse_after_seq(after)
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        status, disk_frames = await asyncio.to_thread(self._read_stream_init_offloop, job_id, after_seq)

        with self._lock:
            cached_frames = list(self.telemetry_buffers.get(job_id, ()))
            if cached_frames and self._has_cached_replay_covering_locked(job_id, after_seq):
                replay_frames = [frame for frame in cached_frames if int(frame.get("seq", -1)) > after_seq]
            elif disk_frames:
                replay_frames = disk_frames
            else:
                replay_frames = [frame for frame in cached_frames if int(frame.get("seq", -1)) > after_seq]

            if status is None or status.get("status") in TERMINAL_STATUSES:
                is_terminal = True
            else:
                pending_prompt = self.active_input_prompts.get(job_id)
                if pending_prompt is not None:
                    q.put_nowait({"type": "prompt", "job_id": job_id, "message": pending_prompt})
                self.active_output_queues.setdefault(job_id, []).append(q)
                is_terminal = False

        if status is None:
            return

        if is_terminal:
            for frame in replay_frames:
                yield frame
            yield {
                "type": "status",
                "job_id": job_id,
                "status": status["status"],
                "exit_code": status.get("exit_code"),
            }
            return

        # Replay any early buffered/persisted frames emitted before the client joined
        last_replayed_seq = after_seq
        for frame in replay_frames:
            last_replayed_seq = max(last_replayed_seq, int(frame.get("seq", -1)))
            yield frame

        try:
            while True:
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=STREAM_HEARTBEAT_SECONDS)
                except TimeoutError:
                    latest = await asyncio.to_thread(self.get_job, job_id)
                    if latest is None:
                        break
                    if latest.get("status") in TERMINAL_STATUSES:
                        yield {
                            "type": "status",
                            "job_id": job_id,
                            "status": latest["status"],
                            "exit_code": latest.get("exit_code"),
                        }
                        break
                    if include_heartbeat:
                        yield {"type": "heartbeat"}
                    continue

                if frame.get("type") == "telemetry":
                    frame_seq = int(frame.get("seq", -1))
                    if frame_seq <= last_replayed_seq:
                        continue
                    last_replayed_seq = frame_seq
                yield frame
                if frame.get("type") == "status" and frame.get("status") in TERMINAL_STATUSES:
                    break
        finally:
            with self._lock:
                queues = self.active_output_queues.get(job_id)
                if queues and q in queues:
                    queues.remove(q)

    def dispatch_log_frame(self, job_id: str, msg: str, record: logging.LogRecord) -> None:
        """Puts log line frames into the job's active queues and telemetry buffer."""
        lines = msg.splitlines() or [""]
        frames: list[dict[str, Any]] = []
        with self._lock:
            if job_id not in self.telemetry_buffers and len(self.telemetry_buffers) >= 20:
                self._prune_old_buffers_locked(19)
            buffer = self.telemetry_buffers.setdefault(job_id, collections.deque(maxlen=TELEMETRY_BUFFER_MAX))
            for line in lines:
                seq = self.line_counters.get(job_id, 0)
                self.line_counters[job_id] = seq + 1
                frame: dict[str, Any] = {
                    "type": "telemetry",
                    "job_id": job_id,
                    "source": "log",
                    "data": line,
                    "seq": seq,
                    "cursor": str(seq),
                    "timestamp": record.created,
                }
                buffer.append(frame)
                frames.append(frame)

        self._broadcast_frames(job_id, frames)

    # -- HELPER METHODS --

    def _create_job_record(
        self,
        job_id: str,
        command: str,
        category: str,
        status: str = "pending",
        *,
        title: str | None = None,
        operation: str | None = None,
        lock_group: str | None = None,
        started_at: float | None = None,
    ) -> JobRecord:
        """Persist and return a pending or running job record in the database."""
        resolved_title = title or format_legacy_job_title(command, operation=operation)
        row = JobModel(
            id=job_id,
            command=command,
            title=resolved_title,
            category=category,
            operation=operation,
            lock_group=lock_group,
            status=status,
            created_at=time.time(),
            started_at=started_at,
        )
        with get_db() as db:
            db.add(row)
            db.commit()
            return self._job_to_dict(row)


class SubprocessJobExecutor(BaseJobExecutor):
    """Job runner that dispatches source and orchestration callables through a category scheduler."""

    def __init__(self) -> None:
        super().__init__()
        self._task_lock: asyncio.Lock = asyncio.Lock()
        self._active_task: asyncio.Task[Any] | None = None
        self._active_job_id: str | None = None
        self._active_queued_job: _QueuedJob | None = None
        self._pending_queue: collections.deque[_QueuedJob] = collections.deque()
        self.startup_sync_job_id: str | None = None
        self._active_prompt_queue: queue.Queue[Any] | None = None
        self._wired_prompt_callbacks: tuple[Any, Any, Any] | None = None
        self._cancel_event: threading.Event | None = None
        self._worker_busy: bool = False

    @staticmethod
    def get_game_orchestrator() -> GameOrchestrator:
        """Return the shared GameOrchestrator instance for resolved task callables."""
        return get_game_orchestrator()

    @staticmethod
    def get_plugin(source_id: str) -> SourcePlugin | None:
        """Return the registered SourcePlugin for a source_id, if loaded."""
        return _registry.get(source_id)

    @staticmethod
    def get_auto_sync_sources() -> list[str]:
        """Return enabled registered source keys configured with auto_sync = true."""
        sources: list[str] = []
        for source_key, plugin in _registry.items():
            if not getattr(plugin, "enabled", True):
                continue
            try:
                cfg = plugin.config_class.load(source_key)
                if getattr(cfg, "auto_sync", False):
                    sources.append(source_key)
            except Exception as e:
                logger.warning(f"Failed inspecting auto_sync config for '{source_key}': {e}")
        return sources

    @staticmethod
    def _run_startup_auto_sync(sources: list[str]) -> bool:
        """Synchronize manifests sequentially for sources with auto_sync enabled."""
        for source_key in sources:
            try:
                app = get_plugin_managers(source_key)
                if not app or not app.game_manager:
                    continue
                logger.info(f"Auto-syncing {app.game_manager.source_name or source_key}...")
                app.game_manager.sync_manifest(force_reload=True)
            except Exception as e:
                logger.error(f"Startup auto-sync failed for '{source_key}': {e}", exc_info=True)
        return True

    # -- SUBMIT & QUEUE SCHEDULING --

    def is_busy(self) -> bool:
        """Return True when a job is currently active or queued."""
        return bool(
            self._worker_busy or (self._active_task is not None and not self._active_task.done()) or self._pending_queue
        )

    def clear_jobs(self, only_completed: bool = False) -> None:
        """Delete jobs from DB/memory and drop queued pending jobs when clearing all history."""
        if not only_completed and (
            self._worker_busy or (self._active_task is not None and not self._active_task.done())
        ):
            raise ApiError(
                409,
                "job_active",
                "Cannot clear all jobs while a task is running; clear only completed jobs or cancel active jobs first.",
            )
        if not only_completed:
            self._pending_queue.clear()
        super().clear_jobs(only_completed=only_completed)

    def _snapshot_scheduler_state_locked(self) -> tuple[list[QueuedJobSnapshot], list[QueuedJobSnapshot]]:
        """Collect active and pending QueuedJobSnapshot lists while _task_lock is held."""
        active_snapshots: list[QueuedJobSnapshot] = []
        if self._worker_busy or (self._active_task is not None and not self._active_task.done()):
            if self._active_queued_job is not None:
                active_snapshots.append(
                    QueuedJobSnapshot(
                        id=self._active_queued_job.job_id,
                        category=self._active_queued_job.category,
                        lock_group=self._active_queued_job.lock_group,
                        signature=self._active_queued_job.signature,
                    )
                )
            else:
                active_snapshots.append(
                    QueuedJobSnapshot(
                        id=self._active_job_id or "active",
                        category="sync",
                        lock_group="library_write",
                        signature=None,
                    )
                )

        pending_snapshots = [
            QueuedJobSnapshot(
                id=item.job_id,
                category=item.category,
                lock_group=item.lock_group,
                signature=item.signature,
            )
            for item in self._pending_queue
        ]
        return active_snapshots, pending_snapshots

    async def _start_queued_locked(self, queued: _QueuedJob, *, create_record: bool = True) -> asyncio.Task[Any]:
        """Persist or transition queued job to running and dispatch on worker thread."""
        self.loop = asyncio.get_running_loop()
        now = time.time()
        resolved_title = queued.title or format_legacy_job_title(queued.command, operation=queued.operation)
        if create_record:
            self._create_job_record(
                queued.job_id,
                queued.command,
                queued.category,
                status="running",
                title=resolved_title,
                operation=queued.operation,
                lock_group=queued.lock_group,
                started_at=now,
            )
        else:
            with get_db() as db:
                if row := db.query(JobModel).filter(JobModel.id == queued.job_id).first():
                    row.status = "running"
                    row.started_at = now
                    if not row.title:
                        row.title = resolved_title
                    db.commit()

        self._active_queued_job = queued
        task = await self._dispatch(queued.job_id, queued.command)
        self._broadcast_frames(
            queued.job_id,
            [{"type": "status", "job_id": queued.job_id, "status": "running", "started_at": now}],
        )
        event_broker.publish(
            "job.started",
            {
                "job_id": queued.job_id,
                "command": queued.command,
                "title": resolved_title,
                "category": queued.category,
                "operation": queued.operation,
                "lock_group": queued.lock_group,
                "status": "running",
                "started_at": now,
            },
        )
        return task

    async def start_startup_auto_sync(self) -> asyncio.Task[Any] | None:
        """Schedule a non-blocking startup auto-sync job across enabled auto_sync sources."""
        sources = self.get_auto_sync_sources()
        if not sources:
            return None

        job_id = uuid.uuid4().hex
        async with self._task_lock:
            if self._worker_busy or (self._active_task is not None and not self._active_task.done()):
                return None
            queued = _QueuedJob(
                job_id=job_id,
                command="startup_auto_sync",
                category="sync",
                operation="startup.auto_sync",
                lock_group="library_write",
                signature=build_job_signature("sync", "startup.auto_sync", {"sources": sources}),
                title="Startup Auto-Sync",
                fn=lambda: self._run_startup_auto_sync(sources),
            )
            task = await self._start_queued_locked(queued, create_record=True)
            self.startup_sync_job_id = job_id
            return task

    async def _submit_internal(
        self,
        *,
        job_id: str,
        command: str,
        category: str,
        operation: str,
        fn: Callable[[], Any],
        title: str | None = None,
        payload: dict[str, Any] | None = None,
        lock_group: str | None = None,
        conflict_policy: str | None = None,
        idempotency_key: str | None = None,
        wire_prompts_for_source: str | None = None,
    ) -> JobSubmissionResult:
        """Evaluate category policy and start, queue, coalesce, or reject with 409."""
        try:
            normalized_policy = normalize_conflict_policy(conflict_policy)
        except ValueError as exc:
            raise ApiError(422, "invalid_conflict_policy", str(exc))

        async with self._task_lock:
            active_snapshots, pending_snapshots = self._snapshot_scheduler_state_locked()
            signature = build_job_signature(category, operation, payload, idempotency_key=idempotency_key)
            decision = evaluate_submission(
                category,
                active_snapshots,
                pending_snapshots,
                max_concurrent_jobs=min(1, MAX_CONCURRENT_JOBS),
                pending_queue_max=PENDING_QUEUE_MAX,
                lock_group=lock_group,
                conflict_policy=normalized_policy,
                signature=signature,
                idempotency_key=idempotency_key,
            )

            if decision.action == "reject":
                raise ApiError(
                    409,
                    "job_conflict",
                    decision.reason or "A conflicting job is already active.",
                    details={
                        "conflict_job_id": decision.conflict_job_id,
                        "category": category,
                        "lock_group": decision.lock_group,
                    },
                )

            if decision.action == "coalesce" and decision.existing_job_id:
                existing = self.get_job(decision.existing_job_id)
                if existing is not None:
                    return JobSubmissionResult(job=existing, outcome="coalesced")
                raise ApiError(
                    409,
                    "job_conflict",
                    decision.reason or "Conflicting job is currently active.",
                    details={"conflict_job_id": decision.existing_job_id},
                )

            resolved_title = title or format_legacy_job_title(command, operation=operation)
            queued = _QueuedJob(
                job_id=job_id,
                command=command,
                category=category,
                operation=operation,
                lock_group=decision.lock_group,
                signature=signature,
                title=resolved_title,
                fn=fn,
                wire_prompts_for_source=wire_prompts_for_source,
            )
            if decision.action == "queue":
                record = self._create_job_record(
                    queued.job_id,
                    queued.command,
                    queued.category,
                    status="pending",
                    title=resolved_title,
                    operation=queued.operation,
                    lock_group=queued.lock_group,
                    started_at=None,
                )
                self._pending_queue.append(queued)
                event_broker.publish(
                    "job.queued",
                    {
                        "job_id": queued.job_id,
                        "command": queued.command,
                        "title": resolved_title,
                        "category": queued.category,
                        "operation": queued.operation,
                        "lock_group": queued.lock_group,
                        "status": "pending",
                        "queue_position": len(self._pending_queue),
                    },
                )
                return JobSubmissionResult(job=record, outcome="queued")

            await self._start_queued_locked(queued, create_record=True)
            record = self.get_job(queued.job_id)
            if record is None:
                raise ApiError(500, "job_persist_failed", f"Started job '{queued.job_id}' missing from DB.")
            return JobSubmissionResult(job=record, outcome="started")

    async def submit_callable(
        self,
        *,
        command: str,
        category: str,
        operation: str,
        fn: Callable[[], Any],
        title: str | None = None,
        payload: dict[str, Any] | None = None,
        lock_group: str | None = None,
        conflict_policy: str | None = None,
        idempotency_key: str | None = None,
        wire_prompts_for_source: str | None = None,
        job_id: str | None = None,
    ) -> JobSubmissionResult:
        """Schedule a typed Python callable through the category scheduler."""
        assigned_id = job_id or uuid.uuid4().hex
        return await self._submit_internal(
            job_id=assigned_id,
            command=command,
            category=category,
            operation=operation,
            fn=fn,
            title=title,
            payload=payload,
            lock_group=lock_group,
            conflict_policy=conflict_policy,
            idempotency_key=idempotency_key,
            wire_prompts_for_source=wire_prompts_for_source,
        )

    async def cancel_job(self, job_id: str) -> tuple[bool, str]:
        """Cancel a queued job immediately, interrupt the active worker, or reconcile an orphaned row."""
        async with self._task_lock:
            pending_match = next((item for item in self._pending_queue if item.job_id == job_id), None)
            if pending_match is not None:
                self._pending_queue = collections.deque(item for item in self._pending_queue if item.job_id != job_id)
                finished_at = time.time()
                with get_db() as db:
                    if row := db.query(JobModel).filter(JobModel.id == job_id).first():
                        row.status = "cancelled"
                        row.exit_code = -1
                        row.finished_at = finished_at
                        row.error_message = "Cancelled while waiting in queue."
                        db.commit()
                self._broadcast_frames(
                    job_id,
                    [
                        {
                            "type": "status",
                            "job_id": job_id,
                            "status": "cancelled",
                            "exit_code": -1,
                            "finished_at": finished_at,
                            "error": "Cancelled while waiting in queue.",
                        }
                    ],
                    clear_queues=True,
                )
                event_broker.publish(
                    "job.finished",
                    {
                        "job_id": job_id,
                        "command": pending_match.command,
                        "title": pending_match.title
                        or format_legacy_job_title(pending_match.command, operation=pending_match.operation),
                        "category": pending_match.category,
                        "operation": pending_match.operation,
                        "status": "cancelled",
                        "exit_code": -1,
                        "finished_at": finished_at,
                        "error": "Cancelled while waiting in queue.",
                    },
                )
                return True, "Queued job cancelled."

            if (
                self._active_task is not None
                and not self._active_task.done()
                and (self._active_job_id is None or self._active_job_id == job_id)
            ):
                if self._cancel_event is not None:
                    self._cancel_event.set()

                # Unblock any thread waiting on prompt input
                prompt_queue = self._active_prompt_queue
                if prompt_queue is not None:
                    with contextlib.suppress(Exception):
                        prompt_queue.put(None)

                self._active_task.cancel()
                return True, "Job cancellation requested."

            # If a different live task owns the worker, refuse cancelling the mismatch.
            if self._active_task is not None and not self._active_task.done():
                return False, "No active task found for this job."

        # If no task is running in memory but DB still says pending/running, reconcile cleanly.
        finished_at = time.time()
        with get_db() as db:
            job = db.query(JobModel).filter(JobModel.id == job_id).first()
            if job and job.status not in TERMINAL_STATUSES:
                job.status = "cancelled"
                job.exit_code = -1
                job.finished_at = finished_at
                job.error_message = "Stale job marked cancelled."
                db.commit()
                self._broadcast_frames(
                    job_id,
                    [
                        {
                            "type": "status",
                            "job_id": job_id,
                            "status": "cancelled",
                            "exit_code": -1,
                            "finished_at": finished_at,
                        }
                    ],
                    clear_queues=True,
                )
                event_broker.publish(
                    "job.finished",
                    {
                        "job_id": job_id,
                        "command": job.command,
                        "title": job.title or format_legacy_job_title(job.command, operation=job.operation),
                        "category": job.category,
                        "operation": job.operation,
                        "status": "cancelled",
                        "exit_code": -1,
                        "finished_at": finished_at,
                    },
                )
                return True, "Stale job marked cancelled."
        return False, "No active task found for this job."

    async def send_input(self, job_id: str, data: str) -> bool:
        """Feeds interactive response input data into the active prompt queue."""
        async with self._task_lock:
            if self._active_prompt_queue is not None and (self._active_job_id is None or self._active_job_id == job_id):
                self._active_prompt_queue.put(data)
                with self._lock:
                    self.active_input_prompts.pop(job_id, None)
                self._broadcast_frames(job_id, [{"type": "prompt_cleared", "job_id": job_id}])
                return True
            return False

    # -- RUNNERS --

    async def _dispatch(self, job_id: str, command: str) -> asyncio.Task[Any]:
        """Spawns the callable task runner coroutine."""
        self._active_job_id = job_id
        self._cancel_event = threading.Event()
        self._worker_busy = True
        active_queued = self._active_queued_job
        queued = active_queued if (active_queued and active_queued.job_id == job_id) else None
        coro = self._run_callable(job_id, command, queued=queued)

        task = asyncio.create_task(coro)
        self._active_task = task

        def cleanup_task(t: asyncio.Task[Any]) -> None:
            if self._active_task is t:
                self._active_task = None
                self._active_job_id = None
                self._active_queued_job = None
                self._worker_busy = False
                self._cancel_event = None

        task.add_done_callback(cleanup_task)
        return task

    @staticmethod
    def _coerce_callable_outcome(res: Any) -> tuple[int, dict[str, Any] | None, str | None]:
        """Interpret return values from synchronous job callables into (exit_code, result, error)."""
        if isinstance(res, dict):
            ok = bool(res.get("ok", True))
            err = str(res["error"]) if res.get("error") else None
            if not ok and not err:
                failed = res.get("failed")
                if isinstance(failed, Mapping) and failed:
                    details = "; ".join(f"{k}: {v}" for k, v in list(failed.items())[:3])
                    err = f"{len(failed)} item(s) failed ({details})."
                elif isinstance(failed, list) and failed:
                    err = f"{len(failed)} item(s) failed."
                elif isinstance(failed, int) and not isinstance(failed, bool) and failed > 0:
                    err = f"{failed} item(s) failed."
                else:
                    err = "Task reported failure."
            return (0 if ok else -1, res, err)
        if isinstance(res, bool):
            return (0 if res else -1, None, None if res else "Task returned failure.")
        if isinstance(res, int):
            return (res, None, None if res == 0 else f"Task exited with code {res}.")
        return (0, None, None)

    async def _run_callable(
        self,
        job_id: str,
        command_string: str,
        *,
        queued: _QueuedJob | None = None,
    ) -> None:
        """Runs a queued Python callable inside the single-worker background thread executor."""
        outer_token = ACTIVE_JOB_ID.set(job_id)
        exit_code: int | str = -1
        result_payload: dict[str, Any] | None = None
        error_message: str | None = None
        cancel_event = self._cancel_event or threading.Event()
        self._cancel_event = cancel_event
        loop = asyncio.get_running_loop()
        worker_state_lock = threading.Lock()
        worker_state: dict[str, str] = {"status": "pending"}
        worker_done_async = asyncio.Event()

        try:
            if queued is None or queued.fn is None:
                error_message = f"Command '{command_string}' could not be dispatched."
                logger.error(error_message)
                return

            if queued.wire_prompts_for_source:
                source_app = get_plugin_managers(queued.wire_prompts_for_source)
                if source_app and source_app.game_manager:
                    self._wire_prompts(job_id, source_app.game_manager)
            func = queued.fn

            captured_outcome: dict[str, Any] = {"result": None, "error": None}

            def run_with_context() -> int:
                inner_token = ACTIVE_JOB_ID.set(job_id)
                try:
                    with worker_state_lock:
                        if worker_state["status"] == "aborted" or cancel_event.is_set():
                            worker_state["status"] = "aborted"
                            with contextlib.suppress(RuntimeError):
                                loop.call_soon_threadsafe(worker_done_async.set)
                            return -1
                        worker_state["status"] = "running"

                    try:
                        raw = func()
                        code, parsed_result, parsed_error = self._coerce_callable_outcome(raw)
                        captured_outcome["result"] = parsed_result
                        captured_outcome["error"] = parsed_error
                        if code != 0 and parsed_error:
                            logger.error(parsed_error)
                        return code
                    except Exception as exc:
                        logger.error(f"Callable error in job {job_id}: {exc}", exc_info=True)
                        captured_outcome["error"] = str(exc)
                        return -1
                finally:
                    ACTIVE_JOB_ID.reset(inner_token)
                    with worker_state_lock:
                        if worker_state["status"] != "aborted":
                            worker_state["status"] = "finished"
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(worker_done_async.set)

            exit_code = await loop.run_in_executor(thread_executor, run_with_context)
            result_payload = captured_outcome["result"]
            error_message = captured_outcome["error"]
            if cancel_event.is_set():
                exit_code = "cancelled"

        except asyncio.CancelledError:
            logger.warning(f"Job {job_id} callable cancelled")
            cancel_event.set()
            exit_code = "cancelled"
            error_message = "Job cancelled."
            with worker_state_lock:
                already_started = worker_state["status"] == "running"
                if worker_state["status"] == "pending":
                    worker_state["status"] = "aborted"
            if already_started and not worker_done_async.is_set():
                # Keep callbacks wired and the single-worker slot locked until the thread exits.
                wait_task = asyncio.ensure_future(worker_done_async.wait())
                while not worker_done_async.is_set():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.shield(wait_task)
            raise
        except Exception as exc:
            logger.error(f"Job {job_id} callable dispatch failed: {exc}", exc_info=True)
            error_message = str(exc)
        finally:
            ACTIVE_JOB_ID.reset(outer_token)
            finalize_task = asyncio.ensure_future(
                self._finalize_job(job_id, exit_code, result=result_payload, error_message=error_message)
            )
            while not finalize_task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(finalize_task)

    def _run_move_game_with_prompt(self, game_mgr: BaseGameManager, game_id: str) -> bool:
        """Prompt for a destination root directory via the web terminal, then move the game."""
        target_root_dir = game_mgr.prompt_callback(f"Enter target root directory for {game_id}:")
        if not target_root_dir:
            logger.error("Move cancelled: no target directory provided")
            return False
        plugin = _registry.get(getattr(game_mgr, "source_id", ""))
        return self.get_game_orchestrator().run_game_operation(
            game_mgr,
            game_id,
            "move_game",
            target_dir=target_root_dir,
            plugin=plugin,
        )

    # -- PROMPTS --

    def _wire_prompts(self, job_id: str | None, game_mgr: Any) -> None:
        """Injects thread-safe blocking prompt callbacks into the game manager with a 60s timeout."""
        cancel_event = self._cancel_event
        if not (self.loop and self.loop.is_running()):
            with contextlib.suppress(RuntimeError):
                self.loop = asyncio.get_running_loop()
        self._wired_prompt_callbacks = (game_mgr, game_mgr.prompt_callback, game_mgr.confirm_callback)

        def web_prompt(message: str) -> Any:
            if cancel_event is not None and cancel_event.is_set():
                return None
            q: queue.Queue[Any] = queue.Queue()
            self._active_prompt_queue = q
            if job_id:
                with self._lock:
                    self.active_input_prompts[job_id] = message
                self._broadcast_frames(job_id, [{"type": "prompt", "job_id": job_id, "message": message}])
            val = None
            try:
                val = q.get(timeout=60.0)  # 60s timeout unblocks worker thread if user is idle/disconnected
            except queue.Empty:
                logger.warning(f"Interactive prompt timed out (60s) for job {job_id}")
            finally:
                if job_id:
                    with self._lock:
                        self.active_input_prompts.pop(job_id, None)
                    self._broadcast_frames(job_id, [{"type": "prompt_cleared", "job_id": job_id}])
                if self._active_prompt_queue is q:
                    self._active_prompt_queue = None
            if cancel_event is not None and cancel_event.is_set():
                return None
            return val

        game_mgr.prompt_callback = web_prompt
        game_mgr.confirm_callback = web_prompt

    # -- FINALIZATION --

    async def _finalize_job(
        self,
        job_id: str,
        exit_code: int | str,
        *,
        result: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> None:
        """Persists job completion, notifies clients, closes logs, and starts next queued job."""
        if self._wired_prompt_callbacks is not None:
            wired_mgr, orig_prompt, orig_confirm = self._wired_prompt_callbacks
            self._wired_prompt_callbacks = None
            wired_mgr.prompt_callback = orig_prompt
            wired_mgr.confirm_callback = orig_confirm

        if exit_code == "cancelled":
            status = "cancelled"
            code = -1
        else:
            code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else -1
            status = "completed" if code == 0 else "failed"

        # Close and flush job log handler before persisting/notifying completion so disk log reads are complete
        close_job_logger(job_id)

        finished_at = time.time()
        serialized_result = json.dumps(result, default=str) if result is not None else None
        job_command = ""
        job_title: str | None = None
        job_category = ""
        job_operation = None

        with get_db() as db:
            if job := db.query(JobModel).filter(JobModel.id == job_id).first():
                job.status = status
                job.exit_code = code
                job.finished_at = finished_at
                job.result_json = serialized_result
                job.error_message = error_message
                job_command = job.command
                job_title = job.title or format_legacy_job_title(job.command, operation=job.operation)
                job_category = job.category
                job_operation = job.operation
                db.commit()

        with self._lock:
            self.active_input_prompts.pop(job_id, None)
            self._prune_old_buffers_locked()

        self._broadcast_frames(
            job_id,
            [
                {
                    "type": "status",
                    "job_id": job_id,
                    "status": status,
                    "exit_code": code,
                    "finished_at": finished_at,
                    "result": result,
                    "error": error_message,
                }
            ],
            clear_queues=True,
        )
        event_broker.publish(
            "job.finished",
            {
                "job_id": job_id,
                "command": job_command,
                "title": job_title,
                "category": job_category,
                "operation": job_operation,
                "status": status,
                "exit_code": code,
                "finished_at": finished_at,
                "result": result,
                "error": error_message,
            },
        )

        async with self._task_lock:
            self._active_task = None
            if self._active_job_id == job_id:
                self._active_job_id = None
            if self._active_queued_job and self._active_queued_job.job_id == job_id:
                self._active_queued_job = None
            if self.startup_sync_job_id == job_id:
                self.startup_sync_job_id = None
            self._worker_busy = False
            self._cancel_event = None

            while self._pending_queue:
                next_job = self._pending_queue.popleft()
                try:
                    await self._start_queued_locked(next_job, create_record=False)
                    break
                except Exception as exc:
                    logger.error(f"Failed starting queued job {next_job.job_id}: {exc}", exc_info=True)
                    failed_at = time.time()
                    with get_db() as db:
                        if row := db.query(JobModel).filter(JobModel.id == next_job.job_id).first():
                            row.status = "failed"
                            row.exit_code = -1
                            row.finished_at = failed_at
                            row.error_message = str(exc)
                            db.commit()
                    self._broadcast_frames(
                        next_job.job_id,
                        [
                            {
                                "type": "status",
                                "job_id": next_job.job_id,
                                "status": "failed",
                                "exit_code": -1,
                                "finished_at": failed_at,
                                "error": str(exc),
                            }
                        ],
                        clear_queues=True,
                    )
                    event_broker.publish(
                        "job.finished",
                        {
                            "job_id": next_job.job_id,
                            "command": next_job.command,
                            "title": next_job.title
                            or format_legacy_job_title(next_job.command, operation=next_job.operation),
                            "category": next_job.category,
                            "operation": next_job.operation,
                            "status": "failed",
                            "exit_code": -1,
                            "finished_at": failed_at,
                            "error": str(exc),
                        },
                    )


executor: SubprocessJobExecutor = SubprocessJobExecutor()


def _dispatch_job_log(job_id: str, msg: str, record: logging.LogRecord) -> None:
    """Subscribed logging handler callback to dispatch logs to active telemetry streams."""
    executor.dispatch_log_frame(job_id, msg, record)


subscribe(_dispatch_job_log)
