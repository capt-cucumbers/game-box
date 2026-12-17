from collections.abc import Callable

import requests

from game_box.core.base.auth import BaseAuth


class ApiKeyAuth(BaseAuth):
    """Simple API Key / Auth Provider interface wrapper."""

    def __init__(self, api_key: str | None = None, user_id: str | None = None) -> None:
        self.api_key = api_key
        self.user_id = user_id
        self.session = requests.Session()

    def is_authorized(self) -> bool:
        """Return True if a Steam Web API key is configured."""
        return bool(self.api_key)

    def refresh(self) -> bool:
        """Return the current authorization state without any refresh attempt."""
        return self.is_authorized()

    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Return the current authorization state; no interactive login exists."""
        return self.is_authorized()

    def get_session(self) -> requests.Session:
        """Return the shared requests session used for Steam API calls."""
        return self.session
