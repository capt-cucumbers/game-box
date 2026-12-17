from collections.abc import Callable
from typing import Any


class HookMixin:
    """Provides capability for base classes to accept listeners and dispatch events."""

    def _init_hooks(self) -> None:
        """Initialize the internal hook registry."""
        self._hooks: dict[str, list[Callable[..., Any]]] = {}

    def register_hook(self, event: str, fn: Callable[..., Any]) -> None:
        """Register a callback function for the named hook event."""
        self._hooks.setdefault(event, []).append(fn)

    def _fire_hooks(self, event: str, *args: Any, **kwargs: Any) -> None:
        """Invoke all registered callbacks for the named hook event."""
        for fn in self._hooks.get(event, []):
            fn(*args, **kwargs)
