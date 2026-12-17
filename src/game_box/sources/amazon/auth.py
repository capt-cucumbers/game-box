import json
import logging
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from game_box.core.base.auth import BaseAuth
from game_box.core.utils import read_json, run_command, run_interactive_command

logger = logging.getLogger(__name__)


def _extract_amazon_auth_code(raw_input: str) -> str:
    """Extract the OAuth authorization code from an Amazon redirect URL or pasted code."""
    cleaned = str(raw_input or "").strip()
    if not cleaned:
        return ""
    if "?" in cleaned or cleaned.startswith("http"):
        query = parse_qs(urlparse(cleaned).query)
        for key in ("openid.oa2.authorization_code", "code"):
            values = query.get(key)
            if values and (code := str(values[0]).strip()):
                return code
        return ""
    return cleaned


class NileAuth(BaseAuth):
    """AuthProvider for Amazon Games using the nile CLI tool."""

    def __init__(
        self,
        nile_path: str | Path | None = None,
        nile_config_dir: str | Path | None = None,
    ) -> None:
        self.nile_path = nile_path
        self.nile_config_dir = nile_config_dir
        self.nile_user_data_path: Path | None = (
            Path(self.nile_config_dir) / "nile" / "user.json" if self.nile_config_dir else None
        )

        self.session = requests.Session()
        self.token_data: dict[str, Any] | None = None

    def _subprocess_env(self) -> dict[str, str] | None:
        """Return isolated per-process environment overrides for Nile CLI calls."""
        if self.nile_config_dir:
            return {"NILE_CONFIG_PATH": str(self.nile_config_dir)}
        return None

    def is_authorized(self) -> bool:
        """Return True if the Nile token is present and not near expiry."""
        if not self.nile_path or not Path(self.nile_path).exists():
            return False
        self.token_data = self._load_token()
        if not self.token_data:
            return False

        token_obtain_time = self.token_data.get("NILE", {}).get("token_obtain_time", 0)
        expires_in = self.token_data.get("tokens", {}).get("bearer", {}).get("expires_in", 0)
        expiry_time = token_obtain_time + float(expires_in)

        # Fast unexpired check (10 minute buffer)
        return time.time() < (expiry_time - 600)

    def refresh(self) -> bool:
        """Attempt a proactive token refresh and return True on success."""
        if not self.nile_path or not Path(self.nile_path).exists():
            return False
        self.token_data = self._load_token()
        if not self.token_data:
            return False

        logger.info("Nile token near expiry or check. Attempting proactive refresh...")
        if self._refresh_token():
            self.token_data = self._load_token()
            return self.token_data is not None

        logger.warning("Token refresh failed.")
        return False

    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Run the nile login flow via terminal interaction or non-interactive prompt callback."""
        if not self.nile_path or not Path(self.nile_path).exists():
            logger.error(f"Nile executable not found at: {self.nile_path}")
            return False
        logger.info("Amazon authentication requested. Running nile auth...")
        nile_cwd = str(Path(self.nile_path).parent)
        sub_env = self._subprocess_env()

        if prompt_func is input and sys.stdin is not None and sys.stdin.isatty():
            command = [str(self.nile_path), "auth", "--login"]
            if run_interactive_command(command, cwd=nile_cwd, env=sub_env, timeout=300):
                self.token_data = self._load_token()
                return self.token_data is not None
            return False

        init_cmd = [str(self.nile_path), "auth", "--login", "--non-interactive"]
        init_res = run_command(init_cmd, cwd=nile_cwd, env=sub_env, timeout=30)
        if not init_res.get("success"):
            logger.error("Failed to initialize non-interactive Amazon login flow.")
            return False

        try:
            payload = json.loads(init_res.get("stdout") or "{}")
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse Nile login parameters: {e}")
            return False

        login_url = str(payload.get("url") or "").strip()
        client_id = str(payload.get("client_id") or "").strip()
        code_verifier = str(payload.get("code_verifier") or "").strip()
        serial = str(payload.get("serial") or "").strip()
        if not all((login_url, client_id, code_verifier, serial)):
            logger.error("Incomplete login payload returned by nile auth --non-interactive.")
            return False

        raw_redirect = prompt_func(
            f"Open Amazon login URL in your browser and paste the redirected URL (or code):\n{login_url}"
        )
        auth_code = _extract_amazon_auth_code(raw_redirect)
        if not auth_code:
            logger.warning("Amazon login aborted or no valid authorization code provided.")
            return False

        reg_cmd = [
            str(self.nile_path),
            "register",
            "--code",
            auth_code,
            "--client-id",
            client_id,
            "--code-verifier",
            code_verifier,
            "--serial",
            serial,
        ]
        reg_res = run_command(
            reg_cmd,
            cwd=nile_cwd,
            env=sub_env,
            redact_indices=[3],
            redact_values=[auth_code],
            timeout=60,
        )
        if reg_res.get("success"):
            self.token_data = self._load_token()
            return self.token_data is not None
        return False

    def get_session(self) -> requests.Session:
        """Return the active session, refreshing the token first if needed."""
        if not self.is_authorized():
            self.refresh()
        return self.session

    # -- Private helpers --

    def _load_token(self) -> dict[str, Any] | None:
        if not self.nile_user_data_path or not Path(self.nile_user_data_path).exists():
            return None
        return read_json(self.nile_user_data_path)

    def _refresh_token(self) -> bool:
        if not self.nile_path:
            return False
        try:
            command = [str(self.nile_path), "library", "sync"]
            result = run_command(
                command,
                cwd=str(Path(self.nile_path).parent),
                env=self._subprocess_env(),
            )
            return bool(result.get("success"))
        except Exception as e:
            logger.error(f"Failed to refresh Nile session: {e}")
            return False
