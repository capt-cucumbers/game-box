import ast
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from game_box.core.base.auth import BaseAuth
from game_box.core.utils import redact_text, run_command

logger = logging.getLogger(__name__)


class GOGRepocAuth(BaseAuth):
    """AuthProvider for GOG.com using the gogrepoc CLI tool."""

    def __init__(
        self,
        gogrepoc_dir: str | Path | None = None,
        gogrepoc_venv_py: str | Path | None = None,
        gogrepoc_path: str | Path | None = None,
        gog_email: str = "",
        gog_password: str = "",
        gog_pass_path: str | Path | None = None,
    ) -> None:
        self.gogrepoc_venv_py = gogrepoc_venv_py
        self.gogrepoc_path = gogrepoc_path
        self.gogrepoc_dir = gogrepoc_dir
        self.gogrepoc_token_path = Path(self.gogrepoc_dir) / "gog-token.dat" if self.gogrepoc_dir else None

        self.email = gog_email or os.getenv("GOG_EMAIL")
        self.password = gog_password
        self.pass_path = gog_pass_path
        if not self.pass_path and self.gogrepoc_dir:
            self.pass_path = Path(self.gogrepoc_dir) / "gog-pass"

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
                )
            }
        )
        self.token_data: dict[str, Any] | None = None

        self._load_password()

    def is_authorized(self) -> bool:
        """Return True if a locally stored GOG token is still valid."""
        if not self.gogrepoc_path or not Path(self.gogrepoc_path).exists():
            return False
        self.token_data = self._load_token()
        if not self.token_data:
            return False
        expiry = self.token_data.get("expiry", 0)
        # Check if local token is still valid (using 10 minute safety buffer)
        return time.time() < (expiry - 600)

    def refresh(self) -> bool:
        """Attempt a proactive gogrepoc token refresh and report success."""
        if not self.gogrepoc_path or not Path(self.gogrepoc_path).exists():
            return False
        self.token_data = self._load_token()
        if not self.token_data:
            return False

        logger.info("GOG session near expiry or checking. Attempting proactive refresh...")
        if self._refresh_token():
            self.token_data = self._load_token()
            return self.token_data is not None

        logger.warning("GOG token refresh failed.")
        return False

    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Perform a gogrepoc login using provided credentials or prompt callbacks."""
        if not self._has_valid_gogrepoc_paths():
            return False
        email = self.email or prompt_func("Enter GOG Email:")
        password = self.password or prompt_func("Enter GOG Password:")
        if self._login(email, password):
            self.token_data = self._load_token()
            return self.token_data is not None
        return False

    def get_session(self) -> requests.Session:
        """Return the authenticated session, refreshing the token if needed."""
        if not self.is_authorized():
            self.refresh()
        if self.token_data and "access_token" in self.token_data:
            token = self.token_data["access_token"]
            self.session.headers.update({"Authorization": f"Bearer {token}"})
        return self.session

    # -- Private helpers --

    def _has_valid_gogrepoc_paths(self) -> bool:
        """Verify gogrepoc script and interpreter configuration before spawning commands."""
        if not self.gogrepoc_path or not Path(self.gogrepoc_path).exists():
            logger.error(f"GOG gogrepoc script path is missing or does not exist: {self.gogrepoc_path}")
            return False
        if not self.gogrepoc_venv_py:
            logger.error("GOG gogrepoc Python executable path is not configured.")
            return False
        return True

    def _login(self, email: str, password: str) -> bool:
        """Submit a gogrepoc login command with password redaction in logs and telemetry."""
        if not self._has_valid_gogrepoc_paths():
            return False

        gogrepoc_script = Path(self.gogrepoc_path)  # type: ignore[arg-type]
        logger.info("Submitting GOG login request...")
        # gogrepoc login uses getpass.getpass() when password is omitted (reads TTY on Windows, not piped stdin)
        # and does not support cookie-file login, so credentials must be passed positionally and redacted.
        command = [
            str(self.gogrepoc_venv_py),
            str(gogrepoc_script),
            "login",
        ]
        redact_indices: list[int] = []
        redact_values: list[str] = []
        if email:
            command.append(email)
            if password:
                command.append(password)
                redact_indices.append(len(command) - 1)
                redact_values.append(password)

        try:
            result = run_command(
                command,
                cwd=str(gogrepoc_script.parent),
                stream_output=True,
                timeout=120,
                redact_indices=redact_indices,
                redact_values=redact_values,
            )
            return bool(result.get("success", False))
        except Exception as e:
            safe_err = redact_text(str(e), redact_values)
            logger.error(f"GOG login command failed: {safe_err}")
            return False

    def _load_password(self) -> None:
        """Load the GOG password from the pass file into self.password."""
        if self.pass_path and Path(self.pass_path).exists():
            try:
                with Path(self.pass_path).open(encoding="utf-8") as f:
                    self.password = f.read().strip()
            except OSError as e:
                logger.error(f"Failed to read GOG password from {self.pass_path}: {e}")

    def _load_token(self) -> dict[str, Any] | None:
        """Load the gogrepoc token store, or None when absent or unreadable."""
        if not self.gogrepoc_token_path or not Path(self.gogrepoc_token_path).exists():
            return None

        try:
            with Path(self.gogrepoc_token_path).open(encoding="utf-8") as f:
                return ast.literal_eval(f.read())
        except Exception as e:
            logger.error(f"Failed to interpret GOG token store: {e}")

        return None

    def _refresh_token(self) -> bool:
        """Run the gogrepoc update command to refresh the token in place."""
        if not self._has_valid_gogrepoc_paths():
            return False
        gogrepoc_script = Path(self.gogrepoc_path)  # type: ignore[arg-type]
        try:
            command = [
                str(self.gogrepoc_venv_py),
                str(gogrepoc_script),
                "update",
            ]
            result = run_command(command, cwd=str(gogrepoc_script.parent), timeout=120)
            return bool(result.get("success", False))
        except Exception as e:
            logger.debug(f"GOG refresh command failed: {e}")
            return False
