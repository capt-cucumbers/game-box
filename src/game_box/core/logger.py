import contextvars
import logging
import logging.config
import logging.handlers
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
LOG_DIR = PROJECT_ROOT / "logs"
JOB_LOG_DIR = LOG_DIR / "jobs"

MAX_BYTES: int = 5 * 1024 * 1024
BACKUP_COUNT: int = 5

SIMPLE_FORMAT: str = "%(levelname)s: %(message)s"
DETAILED_FORMAT: str = "%(asctime)s %(levelname)-8s [%(name)s] [job=%(job_id)s] %(message)s"
JOB_FORMAT: str = "%(asctime)s %(levelname)-8s %(name)s - %(message)s"

ACTIVE_JOB_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("active_job_id", default=None)

_subscribers: list[Callable[..., Any]] = []
_subscribers_lock: threading.Lock = threading.Lock()
_job_handlers: dict[str, logging.Handler] = {}
_job_lock: threading.Lock = threading.Lock()


# --- Job Routing ---


def subscribe(callback: Callable[..., Any]) -> None:
    """Register a callback to receive record frames for active jobs."""
    cb_key = (getattr(callback, "__module__", None), getattr(callback, "__name__", None))
    with _subscribers_lock:
        _subscribers[:] = [
            s for s in _subscribers if (getattr(s, "__module__", None), getattr(s, "__name__", None)) != cb_key
        ]
        _subscribers.append(callback)


def close_job_logger(job_id: str) -> None:
    """Close and remove the file handler for the completed job to release resources."""
    with _job_lock:
        handler = _job_handlers.pop(job_id, None)
        if handler:
            handler.close()


class ContextFilter(logging.Filter):
    """Enriches log records with active job tracing context."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.job_id = ACTIVE_JOB_ID.get() or "-"
        return True


class NonGameBoxFilter(logging.Filter):
    """Prevents root console handler from duplicating game_box logger records."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith("game_box")


class JobRoutingHandler(logging.Handler):
    """Bridge handler that dynamically routes records to job log files and registered subscribers."""

    def emit(self, record: logging.LogRecord) -> None:
        job_id = ACTIVE_JOB_ID.get()
        if not job_id or record.name.startswith("jobs"):
            return

        msg = self.format(record)

        # Get or create FileHandler for this job
        with _job_lock:
            handler = _job_handlers.get(job_id)
            if not handler:
                JOB_LOG_DIR.mkdir(parents=True, exist_ok=True)
                log_file = JOB_LOG_DIR / f"{job_id}.log"
                handler = logging.FileHandler(str(log_file), encoding="utf-8")
                handler.setFormatter(logging.Formatter(JOB_FORMAT))
                _job_handlers[job_id] = handler

            try:
                handler.emit(record)
            except Exception:
                self.handleError(record)

        # Dispatch to registered subscribers (SSE streams / console queues)
        with _subscribers_lock:
            subscribers = list(_subscribers)
        for callback in subscribers:
            try:
                callback(job_id, msg, record)
            except Exception:
                self.handleError(record)


# --- Configuration ---


def build_logging_config(verbose: bool = False) -> dict[str, Any]:
    """Build a logging configuration dict for dictConfig."""
    level = "DEBUG" if verbose else "INFO"
    if sys.stdout is not None:
        console_stream: str | None = "ext://sys.stdout"
    elif sys.stderr is not None:
        console_stream = "ext://sys.stderr"
    else:
        console_stream = None

    handlers: dict[str, Any] = {
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "level": level,
            "formatter": "detailed",
            "filters": ["context"],
            "filename": str(LOG_DIR / "app.log"),
            "maxBytes": MAX_BYTES,
            "backupCount": BACKUP_COUNT,
            "encoding": "utf-8",
        },
        "job_routing": {
            "()": f"{__name__}.JobRoutingHandler",
            "level": level,
            "formatter": "job",
            "filters": ["context"],
        },
    }
    game_box_handlers = ["file", "job_routing"]
    root_handlers: list[str] = []

    if console_stream is not None:
        handlers["console"] = {
            "class": "logging.StreamHandler",
            "level": level,
            "formatter": "simple",
            "filters": ["context"],
            "stream": console_stream,
        }
        handlers["root_console"] = {
            "class": "logging.StreamHandler",
            "level": "WARNING",
            "formatter": "simple",
            "filters": ["context", "non_gamebox"],
            "stream": console_stream,
        }
        game_box_handlers = ["console", "file", "job_routing"]
        root_handlers = ["root_console"]

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "context": {"()": ContextFilter},
            "non_gamebox": {"()": NonGameBoxFilter},
        },
        "formatters": {
            "simple": {"format": SIMPLE_FORMAT},
            "detailed": {"format": DETAILED_FORMAT},
            "job": {"format": JOB_FORMAT},
        },
        "handlers": handlers,
        "loggers": {
            "game_box": {
                "level": level,
                "handlers": game_box_handlers,
                "propagate": True,
            },
            "uvicorn.access": {"level": "WARNING", "propagate": True},
        },
        "root": {
            "level": "WARNING",
            "handlers": root_handlers,
        },
    }


_configured: bool = False


def setup_logger(verbose: bool = False) -> logging.Logger:
    """Configure console, rotating file, and job-routing logging."""
    global _configured
    if _configured:
        return logging.getLogger()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.config.dictConfig(build_logging_config(verbose=verbose))
    _configured = True
    return logging.getLogger()
