import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Column, Float, Integer, String, Text, create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from game_box.app.config import BASE_DIR

logger = logging.getLogger(__name__)


def default_db_path(base_dir: Path = BASE_DIR) -> Path:
    """Return the canonical runtime SQLite jobs database path under data/app/jobs.db."""
    return Path(base_dir) / "data" / "app" / "jobs.db"


DATABASE_URL: str | None = os.getenv("JOBS_DATABASE_URL") or os.getenv("DATABASE_URL")

if not DATABASE_URL:
    db_path = default_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    DATABASE_URL = f"sqlite:///{db_path}"

connect_args: dict[str, bool | int] = {}
if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False, "timeout": 30}

engine: Engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal: sessionmaker[Session] = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class JobModel(Base):
    """Database model representing background/local tasks and execution state."""

    __tablename__ = "jobs"

    id = Column(String, primary_key=True, index=True)
    command = Column(String, nullable=False)
    title = Column(String, nullable=True)
    category = Column(String, nullable=False, index=True)
    operation = Column(String, nullable=True, index=True)
    lock_group = Column(String, nullable=True, index=True)
    status = Column(String, default="pending", index=True)
    exit_code = Column(Integer, nullable=True)
    created_at = Column(Float, default=time.time)
    started_at = Column(Float, nullable=True)
    finished_at = Column(Float, nullable=True)
    result_json = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)


class ScheduledTaskModel(Base):
    """Database model tracking persistent execution state for schedule.toml tasks."""

    __tablename__ = "scheduled_tasks"

    task_id = Column(String, primary_key=True, index=True)
    last_run_at = Column(Float, nullable=True)
    last_success_at = Column(Float, nullable=True)
    last_status = Column(String, nullable=True)
    last_job_id = Column(String, nullable=True)
    last_skip_reason = Column(String, nullable=True)
    updated_at = Column(Float, default=time.time)


_JOBS_SCHEMA_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("title", "VARCHAR"),
    ("operation", "VARCHAR"),
    ("lock_group", "VARCHAR"),
    ("started_at", "FLOAT"),
    ("result_json", "TEXT"),
    ("error_message", "TEXT"),
)


def _ensure_jobs_columns() -> None:
    """Apply idempotent ALTER TABLE migrations for newly added JobModel columns."""
    inspector = inspect(engine)
    if not inspector.has_table("jobs"):
        return
    existing = {col["name"] for col in inspector.get_columns("jobs")}
    missing = [(name, sql_type) for name, sql_type in _JOBS_SCHEMA_MIGRATIONS if name not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for name, sql_type in missing:
            conn.execute(text(f"ALTER TABLE jobs ADD COLUMN {name} {sql_type}"))


def init_db() -> None:
    """Initializes the database schema and applies lightweight SQLite migrations."""
    Base.metadata.create_all(bind=engine)
    _ensure_jobs_columns()


def reconcile_interrupted_jobs(now: float | None = None) -> list[str]:
    """Mark any stale pending/running jobs from an exited process as failed."""
    timestamp = time.time() if now is None else now
    reconciled_ids: list[str] = []
    with get_db() as db:
        stale_jobs = db.query(JobModel).filter(JobModel.status.in_(["pending", "running"])).all()
        if not stale_jobs:
            return reconciled_ids
        for job in stale_jobs:
            job.status = "failed"
            if job.exit_code is None:
                job.exit_code = -1
            if job.finished_at is None:
                job.finished_at = timestamp
            if not job.error_message:
                job.error_message = "Job interrupted by process shutdown or restart."
            reconciled_ids.append(job.id)
        db.commit()
    logger.warning(f"Marked {len(reconciled_ids)} interrupted pending/running job(s) as failed on startup")
    return reconciled_ids


@contextmanager
def get_db() -> Iterator[Session]:
    """Context manager yielding a transactional database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
