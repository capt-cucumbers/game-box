import hmac
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

BASE_DIR: Path = Path(__file__).resolve().parents[3]

# Server configuration defaults
APP_NAME: str = "gamebox"
DEFAULT_HOST: str = "127.0.0.1"
DEFAULT_PORT: int = 58000
DEFAULT_LOG_LEVEL: str = "INFO"
DEFAULT_RELOAD: bool = False
DEFAULT_MAX_CONCURRENT_JOBS: int = 1
DEFAULT_PENDING_QUEUE_MAX: int = 16
DEFAULT_CLOSE_TO_TRAY: bool = True


def _parse_bool_env(name: str, default: bool = False) -> bool:
    """Parse a boolean environment flag using common truthy strings."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    """Parse a positive integer environment setting with safe fallback."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


# Set server network configuration
HOST: str = os.getenv("HOST") or DEFAULT_HOST
PORT: int = int(os.getenv("PORT") or DEFAULT_PORT)
LOG_LEVEL: str = os.getenv("LOG_LEVEL", DEFAULT_LOG_LEVEL)
RELOAD: bool = _parse_bool_env("DEV_RELOAD", DEFAULT_RELOAD)
API_KEY: str | None = (os.getenv("GAMEBOX_API_KEY") or "").strip() or None
MAX_CONCURRENT_JOBS: int = _parse_int_env("MAX_CONCURRENT_JOBS", DEFAULT_MAX_CONCURRENT_JOBS, minimum=1)
PENDING_QUEUE_MAX: int = _parse_int_env("PENDING_QUEUE_MAX", DEFAULT_PENDING_QUEUE_MAX, minimum=1)
CLOSE_TO_TRAY: bool = _parse_bool_env("CLOSE_TO_TRAY", DEFAULT_CLOSE_TO_TRAY)

ALLOWED_LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", "testserver", HOST.lower()})


def get_api_key() -> str | None:
    """Return the configured GameBox API key, checking runtime environment overrides."""
    raw = os.getenv("GAMEBOX_API_KEY")
    if raw is not None:
        stripped = raw.strip()
        return stripped or None
    return API_KEY


def is_valid_api_key(provided: str | None, *, expected: str | None = None) -> bool:
    """Validate a caller-supplied API key with constant-time comparison when auth is enabled."""
    configured = get_api_key() if expected is None else (expected.strip() or None)
    if configured is None:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.strip(), configured)


def is_allowed_origin(origin: str | None) -> bool:
    """Return True if Origin header is absent or points to an HTTP(S) local host."""
    if not origin:
        return True
    parsed = urlparse(origin.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or "@" in parsed.netloc:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in ALLOWED_LOCAL_HOSTS


def is_allowed_host(host_header: str | None) -> bool:
    """Return True if Host header is absent or points strictly to a local host."""
    if not host_header:
        return True
    host = host_header.strip()
    if "@" in host:
        return False
    try:
        parsed = urlparse(f"//{host}")
    except ValueError:
        return False
    if parsed.path or parsed.params or parsed.query or parsed.fragment or not parsed.netloc:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in ALLOWED_LOCAL_HOSTS
