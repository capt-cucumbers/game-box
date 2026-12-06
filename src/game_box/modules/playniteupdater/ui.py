from typing import Any

from game_box.core.services.launcher_bridge import register_bridge_ui


class PlayniteUpdaterUI:
    """UI extension for Playnite — injects platform and game option list entries."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, ui: Any) -> Any:
        """Register Playnite update options on the host UI."""
        return register_bridge_ui(ui, self.module, launcher_name="Playnite", action_prefix="playnite")
