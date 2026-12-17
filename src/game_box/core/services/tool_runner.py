import contextlib
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

from game_box.core.utils import get_windows_no_window_kwargs

logger = logging.getLogger(__name__)

DEFAULT_TOOL_TIMEOUT: float = 300.0


def _reap_timed_out_process(proc: subprocess.Popen[str]) -> None:
    """Terminate and wait on a timed-out subprocess without raising if already exited."""
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=2)


class ToolRunner:
    """Encapsulates discovery and execution of external Python CLI tools in dedicated venvs."""

    def __init__(self, tool_dir: str | Path | None, tool_name: str = "Tool") -> None:
        self.tool_dir = Path(tool_dir) if tool_dir else None
        self.tool_name = tool_name

    def is_configured(self) -> bool:
        """Return True if tool_dir is set and exists on disk."""
        return bool(self.tool_dir and self.tool_dir.exists())

    def resolve_python(self) -> Path:
        """Resolve python executable inside .venv, env, or fallback to sys.executable."""
        if not self.tool_dir:
            return Path(sys.executable)

        candidates = [
            self.tool_dir / ".venv" / "Scripts" / "python.exe",
            self.tool_dir / ".venv" / "bin" / "python",
            self.tool_dir / "env" / "Scripts" / "python.exe",
            self.tool_dir / "env" / "bin" / "python",
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate

        return Path(sys.executable)

    def run(
        self,
        module_name: str,
        subcommand_args: list[str],
        stdin_payload: str | None = None,
        capture_output: bool = True,
        stream_logs: bool = False,
        env_overrides: dict[str, str] | None = None,
        timeout: float | None = DEFAULT_TOOL_TIMEOUT,
    ) -> subprocess.CompletedProcess[str] | None:
        """
        Execute python -m <module_name> within tool_dir using the resolved virtualenv.
        Supports both standard capture and streaming logs via Popen with explicit timeout
        and UTF-8 replacement decoding.
        """
        if not self.is_configured() or not self.tool_dir:
            logger.error(f"{self.tool_name} directory not found or configured: {self.tool_dir}")
            return None

        python_exe = self.resolve_python()
        cmd = [str(python_exe), "-m", module_name, *subcommand_args]
        logger.debug(f"Attempting command via Python: {' '.join(cmd)}")

        env = dict(os.environ)
        src_dir = self.tool_dir / "src"
        if src_dir.is_dir():
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
        if env_overrides:
            env.update(env_overrides)

        if not stream_logs:
            try:
                return subprocess.run(
                    cmd,
                    input=stdin_payload,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=capture_output,
                    cwd=str(self.tool_dir),
                    env=env,
                    timeout=timeout,
                    **get_windows_no_window_kwargs(),
                )
            except subprocess.TimeoutExpired:
                logger.error(f"{self.tool_name} command timed out after {timeout}s")
                return None
            except Exception as e:
                logger.error(f"Failed to execute {self.tool_name} command: {e}")
                return None

        stdout_lines: list[str] = []
        proc: subprocess.Popen[str] | None = None
        watchdog: threading.Timer | None = None
        timed_out = threading.Event()

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if stdin_payload is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(self.tool_dir),
                env=env,
                **get_windows_no_window_kwargs(),
            )

            if timeout is not None and timeout > 0:
                watchdog = threading.Timer(timeout, lambda: (timed_out.set(), _reap_timed_out_process(proc)))
                watchdog.daemon = True
                watchdog.start()

            if stdin_payload is not None and proc.stdin:
                proc.stdin.write(stdin_payload)
                proc.stdin.close()

            if proc.stdout:
                try:
                    for line in proc.stdout:
                        if timed_out.is_set():
                            break
                        clean_line = line.rstrip("\r\n")
                        stdout_lines.append(line)
                        self._log_tool_line(clean_line)
                except (OSError, ValueError):
                    if not timed_out.is_set():
                        raise

            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd, float(timeout or 0))

            returncode = proc.wait(timeout=timeout)
            return subprocess.CompletedProcess(cmd, returncode, stdout="".join(stdout_lines), stderr="")
        except subprocess.TimeoutExpired:
            if proc is not None:
                _reap_timed_out_process(proc)
            logger.error(f"{self.tool_name} process timed out after {timeout}s")
            return None
        except Exception as e:
            if proc is not None:
                _reap_timed_out_process(proc)
            logger.error(f"Failed to run {self.tool_name} process: {e}")
            return None
        finally:
            if watchdog is not None:
                watchdog.cancel()

    @staticmethod
    def _log_tool_line(line: str) -> None:
        """Log a captured tool output line at a level matching its prefix."""
        upper = line.lstrip().upper()
        if upper.startswith(("ERROR", "CRITICAL", "FATAL")):
            logger.error(line)
        elif upper.startswith("WARNING"):
            logger.warning(line)
        else:
            logger.info(line)

    @staticmethod
    def is_process_running(process_names: list[str] | str, timeout: int = 5) -> bool:
        """Check if any of the specified processes are currently running."""
        names = [process_names] if isinstance(process_names, str) else process_names
        try:
            for name in names:
                result = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {name}"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    **get_windows_no_window_kwargs(),
                )
                if name.lower() in result.stdout.lower():
                    return True
            return False
        except Exception as e:
            logger.error(f"Error checking process status for {names}: {e}")
            return False
