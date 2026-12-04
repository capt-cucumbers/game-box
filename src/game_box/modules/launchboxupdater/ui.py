from typing import Any

from game_box.core.services.launcher_bridge import register_bridge_ui


class LaunchBoxUpdaterUI:
    """UI extension for LaunchBox — injects platform and game option list entries."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, ui: Any) -> Any:
        """Register LaunchBox update options on the host UI."""
        return register_bridge_ui(ui, self.module, launcher_name="LaunchBox", action_prefix="launchbox")
