import logging
import time
from collections.abc import Callable

import requests

from game_box.core.base.auth import BaseAuth

logger = logging.getLogger(__name__)


class IGDBAuth(BaseAuth):
    """Handles Twitch/IGDB API authentication."""

    TWITCH_AUTH_URL: str = "https://id.twitch.tv/oauth2/token"
    IGDB_API_ENDPOINT: str = "https://api.igdb.com/v4"
    API_REQUEST_DELAY: float = 1.0
    PUBLIC_USER_AGENT: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/121.0.0.0 Safari/537.36"
    )

    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": self.PUBLIC_USER_AGENT})

        self._access_token: str | None = None
        self._token_expires_at: float = 0

    def is_authorized(self) -> bool:
        """Return True if credentials are configured and the cached token has not expired."""
        if not self.client_id or not self.client_secret:
            return False
        # Cached token must be present and not expired
        return bool(self._access_token and time.time() < self._token_expires_at)

    def refresh(self) -> bool:
        """Obtain or refresh the IGDB access token."""
        return bool(self._get_access_token())

    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Alias for refresh; IGDB uses client credentials and requires no user login."""
        return self.refresh()

    def get_session(self) -> requests.Session:
        """Return the requests session, refreshing the token first if it has expired."""
        # We ensure authorization has been performed (like refresh if expired)
        if not self.is_authorized():
            self.refresh()
        return self.session

    # -- Private helpers --

    def _get_access_token(self) -> str | None:
        """Retrieve or refresh a Twitch OAuth2 access token for IGDB, cached with a 60-second buffer."""
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token

        if not self.client_id or not self.client_secret:
            logger.error("  IGDB credentials not provided")
            return None

        logger.info("  Requesting Twitch/IGDB access token...")
        try:
            params = {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "client_credentials",
            }
            res = requests.post(self.TWITCH_AUTH_URL, data=params, timeout=15)
            if res.status_code == 200:
                data = res.json()
                self._access_token = data["access_token"]
                self._token_expires_at = time.time() + data["expires_in"] - 60
                logger.info("  Successfully acquired IGDB access token")
                return self._access_token
            else:
                logger.error(f"  Failed to get IGDB token: {res.status_code} {res.text}")
        except Exception as e:
            logger.error(f"  Error fetching IGDB token: {e}")

        return None
