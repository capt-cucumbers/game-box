import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from game_box.core.base.auth import BaseAuth
from game_box.core.utils import read_json, run_command

logger = logging.getLogger(__name__)


class LegendaryAuth(BaseAuth):
    """AuthProvider for Epic Games using the legendary CLI tool."""

    def __init__(
        self,
        legendary_path: str | Path | None = None,
        legendary_config_dir: str | Path | None = None,
    ) -> None:
        self.legendary_path = legendary_path
        self.legendary_config_dir = legendary_config_dir
        self.legendary_user_data_path: Path | None = (
            Path(self.legendary_config_dir) / "user.json" if self.legendary_config_dir else None
        )

        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": "UELauncher/11.0.1-14907503+++Portal+Release-Live Windows/10.0.19041.1.256.64bit"}
        )
        self.token_data: dict[str, Any] | None = None

    def _subprocess_env(self) -> dict[str, str] | None:
        """Return isolated per-process environment overrides for Legendary CLI calls."""
        if self.legendary_config_dir:
            return {"LEGENDARY_CONFIG_PATH": str(self.legendary_config_dir)}
        return None

    def is_authorized(self) -> bool:
        """Return True if the Legendary token is present and not near expiry."""
        if not self.legendary_path or not Path(self.legendary_path).exists():
            return False
        self.token_data = self._load_token()
        if not self.token_data:
            return False

        if expires_at := self.token_data.get("expires_at"):
            try:
                expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                # Fast unexpired check (10 minute buffer)
                return datetime.now(expiry.tzinfo) < (expiry - timedelta(minutes=10))
            except Exception as e:
                logger.warning(f"Failed to parse Legendary expiry: {e}")
                return False
        return False

    def refresh(self) -> bool:
        """Attempt a proactive token refresh and return True on success."""
        if not self.legendary_path or not Path(self.legendary_path).exists():
            return False
        self.token_data = self._load_token()
        if not self.token_data:
            return False

        logger.info("Legendary token near expiry or check. Attempting proactive refresh...")
        if self._refresh_token():
            self.token_data = self._load_token()
            return self.token_data is not None

        logger.warning("Legendary token refresh failed.")
        return False

    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Run the legendary auth flow and reload the token on success."""
        if not self.legendary_path or not Path(self.legendary_path).exists():
            logger.error(f"Legendary executable not found at: {self.legendary_path}")
            return False
        logger.info("Epic authentication requested. Running legendary auth...")
        command = [str(self.legendary_path), "auth"]
        result = run_command(
            command,
            cwd=str(Path(self.legendary_path).parent),
            env=self._subprocess_env(),
            stream_output=True,
        )
        if result["success"]:
            self.token_data = self._load_token()
            return self.token_data is not None
        return False

    def get_session(self) -> requests.Session:
        """Return the active session, refreshing the token first if needed."""
        if not self.is_authorized():
            self.refresh()
        if self.token_data and "access_token" in self.token_data:
            token = self.token_data["access_token"]
            self.session.headers.update({"Authorization": f"Bearer {token}"})
        return self.session

    # -- Private helpers --

    def _load_token(self) -> dict[str, Any] | None:
        if not self.legendary_user_data_path or not Path(self.legendary_user_data_path).exists():
            return None
        return read_json(self.legendary_user_data_path)

    def _refresh_token(self) -> bool:
        if not self.legendary_path:
            return False
        try:
            command = [str(self.legendary_path), "list"]
            result = run_command(
                command,
                cwd=str(Path(self.legendary_path).parent),
                env=self._subprocess_env(),
            )
            return bool(result.get("success"))
        except Exception as e:
            logger.debug(f"Failed to refresh Legendary token: {e}")
            return False
