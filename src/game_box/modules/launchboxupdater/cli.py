from typing import Any

from game_box.core.services.launcher_bridge import register_bridge_cli


class LaunchBoxUpdaterCLI:
    """CLI extension for LaunchBox — registers the 'launchbox' subcommand."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, cli: Any) -> Any:
        """Register the launchbox command on the host CLI."""
        return register_bridge_cli(cli, self.module, command_name="launchbox", launcher_name="LaunchBox")
