from collections.abc import Callable

from game_box.core.protocols import IAuthProvider


class BaseAuth(IAuthProvider):
    """Base class for all AuthProviders, implementing the common authenticate orchestrator."""

    def authenticate(self, prompt_func: Callable[[str], str] = input) -> bool:
        """
        Orchestrate the authentication sequence.
        Returns:
            True if authorized (via any stage), False otherwise.
        """
        if self.is_authorized():
            return True
        if self.refresh():
            return True
        return self.login(prompt_func)
