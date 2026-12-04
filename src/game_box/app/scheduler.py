import json
from dataclasses import dataclass
from typing import Any, Literal

QueueMode = Literal["queue", "coalesce", "reject"]
ConflictPolicy = Literal["queue", "reject"]


@dataclass(frozen=True)
class CategoryPolicy:
    """Concurrency lock group and queue behavior for a background job category."""

    bucket: str
    lock_group: str | None = None
    global_exclusive: bool = False
    queue_mode: QueueMode = "queue"


@dataclass(frozen=True)
class QueuedJobSnapshot:
    """Lightweight view of an active or pending job inspected by the scheduler."""

    id: str
    category: str
    lock_group: str | None = None
    signature: str | None = None


@dataclass(frozen=True)
class ScheduleDecision:
    """Deterministic scheduling outcome returned by evaluate_submission()."""

    action: Literal["start", "queue", "coalesce", "reject"]
    conflict_job_id: str | None = None
    existing_job_id: str | None = None
    reason: str | None = None
    lock_group: str | None = None


CATEGORY_POLICIES: dict[str, CategoryPolicy] = {
    "sync": CategoryPolicy(bucket="sync", lock_group="library_write", queue_mode="coalesce"),
    "meta": CategoryPolicy(bucket="meta", lock_group="library_write", queue_mode="coalesce"),
    "link": CategoryPolicy(bucket="meta", lock_group="library_write", queue_mode="coalesce"),
    "check": CategoryPolicy(bucket="check", lock_group="library_write", queue_mode="coalesce"),
    "install": CategoryPolicy(bucket="install", lock_group="game_files", queue_mode="queue"),
    "update": CategoryPolicy(bucket="update", lock_group="game_files", queue_mode="queue"),
    "verify": CategoryPolicy(bucket="verify", lock_group="game_files", queue_mode="queue"),
    "import": CategoryPolicy(bucket="import", lock_group="game_files", queue_mode="queue"),
    "module": CategoryPolicy(bucket="module", lock_group="library_write", queue_mode="queue"),
    "remove": CategoryPolicy(bucket="remove", lock_group="library_write", global_exclusive=True, queue_mode="reject"),
    "move": CategoryPolicy(bucket="move", lock_group="game_files", global_exclusive=True, queue_mode="reject"),
    "clean": CategoryPolicy(bucket="clean", lock_group="library_write", global_exclusive=True, queue_mode="reject"),
    "backup": CategoryPolicy(bucket="backup", lock_group="library_write", global_exclusive=True, queue_mode="reject"),
    "auth": CategoryPolicy(bucket="auth", lock_group="auth", global_exclusive=True, queue_mode="reject"),
    "launch": CategoryPolicy(bucket="launch", lock_group=None, global_exclusive=False, queue_mode="queue"),
}


def resolve_category_policy(category: str, *, lock_group: str | None = None) -> CategoryPolicy:
    """Resolve explicit or fallback CategoryPolicy for a job category."""
    cleaned = (category or "").strip().lower()
    policy = CATEGORY_POLICIES.get(cleaned)
    if policy is None:
        policy = CategoryPolicy(bucket=cleaned or "general", lock_group="library_write", queue_mode="queue")
    if lock_group is not None and lock_group != policy.lock_group:
        return CategoryPolicy(
            bucket=policy.bucket,
            lock_group=lock_group,
            global_exclusive=policy.global_exclusive,
            queue_mode=policy.queue_mode,
        )
    return policy


def build_job_signature(
    category: str,
    operation: str | None = None,
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> str:
    """Build a canonical deduplication/coalesce key from category, operation, payload, or Idempotency-Key."""
    clean_key = (idempotency_key or "").strip()
    if clean_key:
        return f"idem:{clean_key}"
    serialized = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), default=str)
    return f"cat:{category}:op:{operation or category}:{serialized}"


def normalize_conflict_policy(raw: str | None) -> ConflictPolicy | None:
    """Validate an explicit conflict_policy override ('queue' or 'reject')."""
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if cleaned not in ("queue", "reject"):
        raise ValueError("Invalid conflict_policy: expected 'queue' or 'reject'.")
    return cleaned  # type: ignore[return-value]


def find_execution_conflict(
    category: str,
    active_jobs: list[QueuedJobSnapshot],
    *,
    max_concurrent_jobs: int = 1,
    lock_group: str | None = None,
) -> tuple[str | None, str | None]:
    """Check whether category can start alongside active_jobs; return (conflict_job_id, reason)."""
    policy = resolve_category_policy(category, lock_group=lock_group)
    if len(active_jobs) >= max_concurrent_jobs:
        conflict_id = active_jobs[0].id if active_jobs else None
        return conflict_id, f"Job '{conflict_id}' is currently running."

    if policy.global_exclusive and active_jobs:
        return active_jobs[0].id, f"Exclusive operation '{category}' cannot run while other jobs are active."

    for active in active_jobs:
        active_policy = resolve_category_policy(active.category, lock_group=active.lock_group)
        if active_policy.global_exclusive:
            return active.id, f"Cannot start '{category}': exclusive job '{active.id}' is currently running."

    if policy.lock_group:
        for active in active_jobs:
            active_policy = resolve_category_policy(active.category, lock_group=active.lock_group)
            if active_policy.lock_group == policy.lock_group:
                return (
                    active.id,
                    f"Lock group '{policy.lock_group}' conflict: job '{active.id}' is already running.",
                )

    return None, None


def evaluate_submission(
    category: str,
    active_jobs: list[QueuedJobSnapshot],
    pending_jobs: list[QueuedJobSnapshot],
    *,
    max_concurrent_jobs: int = 1,
    pending_queue_max: int = 16,
    lock_group: str | None = None,
    conflict_policy: ConflictPolicy | None = None,
    signature: str | None = None,
    idempotency_key: str | None = None,
) -> ScheduleDecision:
    """Determine whether a job submission should start, queue, coalesce, or reject (HTTP 409)."""
    policy = resolve_category_policy(category, lock_group=lock_group)
    effective_mode: QueueMode = conflict_policy if conflict_policy is not None else policy.queue_mode

    # Explicit Idempotency-Key deduplicates across both active and pending jobs.
    if idempotency_key and signature:
        for job in (*active_jobs, *pending_jobs):
            if job.signature == signature:
                return ScheduleDecision(
                    action="coalesce",
                    existing_job_id=job.id,
                    lock_group=policy.lock_group,
                )

    # Coalesce categories deduplicate matching pending jobs (not already running ones).
    if effective_mode == "coalesce" and signature:
        for pending in pending_jobs:
            if pending.signature == signature:
                return ScheduleDecision(
                    action="coalesce",
                    existing_job_id=pending.id,
                    lock_group=policy.lock_group,
                )

    conflict_id, reason = find_execution_conflict(
        category,
        active_jobs,
        max_concurrent_jobs=max_concurrent_jobs,
        lock_group=policy.lock_group,
    )
    if conflict_id is None and max_concurrent_jobs <= 1 and pending_jobs:
        conflict_id = pending_jobs[0].id
        reason = "A job is already queued ahead in the local execution queue."

    if conflict_id is None:
        return ScheduleDecision(action="start", lock_group=policy.lock_group)

    if effective_mode == "reject":
        return ScheduleDecision(
            action="reject",
            conflict_job_id=conflict_id,
            reason=reason or "A conflicting job is already running.",
            lock_group=policy.lock_group,
        )

    if len(pending_jobs) >= pending_queue_max:
        queue_conflict = pending_jobs[0].id if pending_jobs else conflict_id
        return ScheduleDecision(
            action="reject",
            conflict_job_id=queue_conflict,
            reason=f"Pending job queue limit ({pending_queue_max}) exceeded.",
            lock_group=policy.lock_group,
        )

    return ScheduleDecision(
        action="queue",
        conflict_job_id=conflict_id,
        reason=reason,
        lock_group=policy.lock_group,
    )
