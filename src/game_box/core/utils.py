import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import unicodedata
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


# --- Platform Setup ---


def enable_ansi_utf8() -> None:
    """Enable ANSI escape sequences and UTF-8 output on Windows consoles."""
    if sys.platform != "win32":
        return
    os.system("")
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]


def get_windows_no_window_kwargs() -> dict[str, int]:
    """Return creationflags that suppress child console windows on Windows."""
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            return {"creationflags": flags}
    return {}


def now_iso() -> str:
    """Return current local timestamp formatted to second precision."""
    return datetime.now().isoformat(timespec="seconds")


# --- File I/O ---


def read_toml(path: str | Path | None, default: Any = None) -> Any:
    """Load data from a TOML file with specified fallback."""
    fallback = {} if default is None else default
    if not path:
        return fallback

    p = Path(path)
    if not p.exists():
        return fallback

    try:
        with p.open("rb") as f:
            return tomllib.load(f)
    except Exception as e:
        logger.error(f"Failed to read TOML from {path}: {e}")

    return fallback


def read_json(path: str | Path | None, default: Any = None) -> Any:
    """Load data from a JSON file with specified fallback."""
    fallback = {} if default is None else default
    if not path:
        return fallback

    p = Path(path)
    if not p.exists():
        return fallback

    try:
        with p.open("r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to read JSON from {path}: {e}")

    return fallback


def _atomic_write_file(
    path: str | Path | None,
    writer: Callable[[IO[str]], Any],
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    label: str = "file",
) -> bool:
    """Write text content atomically via same-directory temp file, fsync, and replace."""
    if not path:
        return False

    p = Path(path)
    tmp_path: Path | None = None
    try:
        make_dir_if_none(p.parent)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline=newline,
            dir=p.parent,
            prefix=f".{p.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            writer(f)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(p)
        return True
    except Exception as e:
        logger.error(f"Failed to save {label} {path}: {e}")
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(Exception):
                tmp_path.unlink()
        return False


def write_text_atomic(
    path: str | Path | None,
    content: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
) -> bool:
    """Atomically write string content to disk using same-directory temp file + replace."""
    return _atomic_write_file(
        path,
        lambda f: f.write(content),
        encoding=encoding,
        newline=newline,
        label="file",
    )


def write_json(path: str | Path | None, data: Any, indent: int = 4) -> bool:
    """Save data to a JSON file atomically via same-directory temp file + replace."""
    return _atomic_write_file(
        path,
        lambda f: json.dump(data, f, indent=indent),
        encoding="utf-8",
        label="JSON",
    )


def make_dir_if_none(path: str | Path | None) -> None:
    """Robustly create a directory tree, handling network share and latency edge cases."""
    if not path:
        return

    p = Path(path)
    if not p.is_dir():
        try:
            p.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            if not p.is_dir():
                logger.error(f"Failed to ensure directory {path}: {e}")
                raise


def remove_dir_if_exists(path: str | Path | None) -> None:
    """Recursively remove a directory tree if it exists on disk."""
    if not path:
        return
    p = Path(path)
    if p.exists():
        try:
            shutil.rmtree(p)
        except Exception as e:
            logger.error(f"Failed to remove directory {path}: {e}")


def backup_file(path: str | Path | None) -> bool:
    """Create a .bak redundancy copy of a file if it exists."""
    if not path:
        return False

    p = Path(path)
    if not p.exists():
        return False

    try:
        backup_p = p.with_suffix(p.suffix + ".bak")
        shutil.copyfile(p, backup_p)
        logger.info(f"Successfully created backup: {backup_p}")
        return True
    except Exception as e:
        logger.error(f"Failed to backup file {path}: {e}")

    return False


# --- Path & URL ---


def get_abs_path(path: str, base_dir: str | Path | None = None) -> str:
    """
    Ensure a path value is absolute, resolving relative paths to base_dir.
    Args:
        path: The path value (could be absolute, relative, or empty).
        base_dir: Reference directory for relative path resolution.
    Returns:
        Absolute path, or empty string.
    """
    if not path:
        return ""

    p = Path(path)
    if p.is_absolute():
        return str(p)

    ref_dir = Path(base_dir) if base_dir else Path.cwd()
    return str((ref_dir / p).resolve())


def get_url_ext(url: str) -> str:
    """
    Parse a URL or path to identify the file extension.
    Args:
        url: The string to parse.
    Returns:
        The file extension including the leading dot.
    """
    if not url:
        return ""

    parsed_url = urlparse(url)
    return Path(parsed_url.path).suffix


# --- String Sanitization ---


def sanitize_text(text: str) -> str:
    """
    Purify text by stripping HTML, junk characters, and junk whitespace.
    Args:
        text: Raw input text.
    Returns:
        Cleaned, normalized string.
    """
    if not text:
        return ""

    soup = BeautifulSoup(text, "html.parser")
    text = soup.get_text(separator=" ")

    text = unicodedata.normalize("NFC", text)

    control_chars = dict.fromkeys(range(32))
    del control_chars[10], control_chars[13], control_chars[9]
    text = text.translate(control_chars)

    text = re.sub(r"\s+", " ", text)
    return text.strip()


def sanitize_filename(filename: str, replacement_char: str = "") -> str:
    """
    Generate a safe filename from a raw string.
    Args:
        filename: The desired filename.
        replacement_char: Symbol to replace illegal characters with.
    Returns:
        A sanitized string safe for file system operations.
    """
    if not filename:
        return "unnamed_file"

    filename = unicodedata.normalize("NFC", filename)
    filename = re.sub(r"[<>:\"/\\|?*\x00]", replacement_char, filename)

    ignore_cats = {"C", "So"}
    filename = "".join(c for c in filename if unicodedata.category(c)[0] not in ignore_cats)

    filename = filename.strip().rstrip(". ")

    reserved_pattern = r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?$"
    if re.match(reserved_pattern, filename, re.IGNORECASE):
        filename = f"{replacement_char}{filename}"

    return filename[:250] if filename else "unnamed_file"


# --- Subprocess ---


DEFAULT_COMMAND_TIMEOUT: float = 300.0
_REDACTED_VALUE: str = "***REDACTED***"
_GOG_LOGIN_REPR_RE = re.compile(
    r"(['\"]gogrepoc(?:\.py)?['\"],\s*['\"]login['\"],\s*['\"][^'\"]*['\"],\s*)(['\"][^'\"]*['\"])",
    re.IGNORECASE,
)
_GOG_LOGIN_SHELL_RE = re.compile(
    r"(gogrepoc(?:\.py)?[\"']?\s+login\s+\S+\s+)(\S+)",
    re.IGNORECASE,
)


def _extract_gog_login_password_index(command: list[str]) -> int | None:
    """Return the positional password argument index for a gogrepoc login invocation, if present."""
    gog_idx: int | None = None
    for idx, part in enumerate(command):
        if Path(str(part)).name.lower().startswith("gogrepoc"):
            gog_idx = idx
            break
    if gog_idx is None:
        return None
    for idx in range(gog_idx + 1, len(command)):
        if str(command[idx]) == "login" and idx + 2 < len(command):
            return idx + 2
    return None


def redact_command_for_log(
    command: list[str] | str,
    redact_indices: Iterable[int] | None = None,
    redact_values: Iterable[str] | None = None,
) -> tuple[list[str] | str, set[str]]:
    """Return a log-safe copy of command and the set of secret strings scrubbed from it."""
    secrets: set[str] = {str(val) for val in (redact_values or ()) if val}

    if isinstance(command, str):
        safe_cmd = redact_text(command, secrets)
        return safe_cmd, secrets

    parts = [str(part) for part in command]
    indices: set[int] = set(redact_indices or ())
    if (auto_idx := _extract_gog_login_password_index(parts)) is not None:
        indices.add(auto_idx)

    for idx in indices:
        if 0 <= idx < len(parts):
            if parts[idx]:
                secrets.add(parts[idx])
            parts[idx] = _REDACTED_VALUE

    for idx, part in enumerate(parts):
        if secrets:
            parts[idx] = redact_text(part, secrets)

    return parts, secrets


def redact_text(text: str, secrets: Iterable[str] | None = None) -> str:
    """Scrub explicit secrets and gogrepoc login passwords from text for logs and telemetry."""
    if not text:
        return text

    scrubbed = text
    secret_list = sorted({str(s) for s in (secrets or ()) if s}, key=len, reverse=True)
    for secret in secret_list:
        scrubbed = scrubbed.replace(secret, _REDACTED_VALUE)

    if "gogrepoc" in scrubbed.lower() and "login" in scrubbed.lower():
        scrubbed = _GOG_LOGIN_REPR_RE.sub(rf"\1'{_REDACTED_VALUE}'", scrubbed)
        scrubbed = _GOG_LOGIN_SHELL_RE.sub(rf"\1{_REDACTED_VALUE}", scrubbed)

    return scrubbed


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    """Kill and reap a subprocess without raising if it already exited."""
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=2)


def run_command(
    command: list[str] | str,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    stream_output: bool = False,
    capture_output: bool = True,
    timeout: float | None = None,
    encoding: str = "utf-8",
    errors: str = "replace",
    text: bool = True,
    redact_indices: Iterable[int] | None = None,
    redact_values: Iterable[str] | None = None,
) -> dict[str, Any]:
    """
    Execute a background system command with logging, secret redaction, and timeout handling.
    When stream_output=True, stderr is merged into stdout via subprocess.STDOUT,
    so the 'stderr' key in the result will always be empty in that mode.
    When timeout is None and stream_output is False, defaults to DEFAULT_COMMAND_TIMEOUT (300s).

    Returns:
        Result dict with keys: success, returncode, stdout, stderr.
    """
    env = {**os.environ, **env} if env else None
    safe_command, secrets = redact_command_for_log(
        command,
        redact_indices=redact_indices,
        redact_values=redact_values,
    )
    effective_timeout = DEFAULT_COMMAND_TIMEOUT if (timeout is None and not stream_output) else timeout
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    if stream_output:
        stdout_dest, stderr_dest = subprocess.PIPE, subprocess.STDOUT
    elif capture_output:
        stdout_dest, stderr_dest = subprocess.PIPE, subprocess.PIPE
    else:
        stdout_dest, stderr_dest = subprocess.DEVNULL, subprocess.DEVNULL

    proc: subprocess.Popen[Any] | None = None
    watchdog: threading.Timer | None = None
    timed_out = threading.Event()

    try:
        proc = subprocess.Popen(
            command,
            shell=False,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout_dest,
            stderr=stderr_dest,
            text=text,
            encoding=encoding,
            errors=errors,
            **get_windows_no_window_kwargs(),
        )

        if stream_output and proc.stdout:
            if effective_timeout is not None and effective_timeout > 0:
                watchdog = threading.Timer(effective_timeout, lambda: (timed_out.set(), _terminate_process(proc)))
                watchdog.daemon = True
                watchdog.start()

            try:
                for line in proc.stdout:
                    if timed_out.is_set():
                        break
                    clean_line = redact_text(line.rstrip("\r\n"), secrets)
                    logger.info(clean_line)
                    if capture_output:
                        stdout_lines.append(redact_text(line, secrets))
            except (OSError, ValueError):
                if not timed_out.is_set():
                    raise

            if timed_out.is_set():
                raise subprocess.TimeoutExpired(safe_command, float(effective_timeout or 0))
            proc.wait(timeout=effective_timeout)
        else:
            stdout_data, stderr_data = proc.communicate(timeout=effective_timeout)
            if stdout_data:
                stdout_lines.append(redact_text(stdout_data, secrets))
            if stderr_data:
                stderr_lines.append(redact_text(stderr_data, secrets))

        final_stdout = "".join(stdout_lines)
        final_stderr = "".join(stderr_lines)
        success = proc.returncode == 0

        if not success:
            logger.error(f"Command failed (exit {proc.returncode}): {safe_command}")
            for line in final_stderr.strip().splitlines():
                logger.error(f"  [Command Error] {line}")

        return {
            "success": success,
            "returncode": proc.returncode,
            "stdout": final_stdout,
            "stderr": final_stderr,
        }

    except subprocess.TimeoutExpired:
        if proc is not None:
            _terminate_process(proc)
        timeout_msg = f"Command timed out after {effective_timeout}s: {safe_command}"
        logger.error(timeout_msg)
        return {
            "success": False,
            "returncode": -1,
            "stdout": redact_text("".join(stdout_lines), secrets),
            "stderr": timeout_msg,
        }

    except Exception as ex:
        safe_error = redact_text(str(ex), secrets)
        logger.error(f"Unexpected execution error for command {safe_command}: {safe_error}")
        return {
            "success": False,
            "returncode": -1,
            "stdout": "",
            "stderr": safe_error,
        }
    finally:
        if watchdog is not None:
            watchdog.cancel()


def split_cli_args(raw_args: str | None) -> list[str]:
    """Split a CLI argument string into argv tokens while preserving Windows backslashes."""
    if not raw_args:
        return []
    text = str(raw_args).strip()
    if not text:
        return []

    args: list[str] = []
    current: list[str] = []
    in_quote: str | None = None
    in_token = False

    for ch in text:
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            else:
                current.append(ch)
        elif ch in ('"', "'"):
            in_quote = ch
            in_token = True
        elif ch.isspace():
            if in_token:
                args.append("".join(current))
                current.clear()
                in_token = False
        else:
            current.append(ch)
            in_token = True

    if in_token or current:
        args.append("".join(current))
    return args


def run_interactive_command(
    command: list[str] | str,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    redact_indices: Iterable[int] | None = None,
    redact_values: Iterable[str] | None = None,
) -> bool:
    """
    Execute a command that requires direct user interaction in the terminal.
    Hands stdin/stdout/stderr entirely to the subprocess — no capture or logging.

    Returns:
        True if the command exited with code 0, False otherwise.
    """
    env = {**os.environ, **env} if env else None
    safe_command, secrets = redact_command_for_log(
        command,
        redact_indices=redact_indices,
        redact_values=redact_values,
    )
    try:
        result = subprocess.run(command, shell=False, cwd=cwd, env=env, timeout=timeout)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        logger.error(f"Interactive command timed out after {timeout}s: {safe_command}")
        return False
    except Exception as ex:
        safe_error = redact_text(str(ex), secrets)
        logger.error(f"Failed to start interactive command {safe_command}: {safe_error}")
        return False
