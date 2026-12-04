from typing import Any

from game_box.core.services.launcher_bridge import register_bridge_cli


class PlayniteUpdaterCLI:
    """CLI extension for Playnite — registers the 'playnite' subcommand."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, cli: Any) -> Any:
        """Register the playnite command on the host CLI."""
        return register_bridge_cli(cli, self.module, command_name="playnite", launcher_name="Playnite")
