import argparse
from typing import Any

from game_box.core.base.cli import BaseCLI
from game_box.managers.game.amazon import AmazonGameManager
from game_box.sources.amazon.config import AmazonConfig


class AmazonCLI(BaseCLI):
    """CLI for Amazon Games management."""

    def __init__(
        self,
        config: AmazonConfig,
        game_manager: AmazonGameManager | None = None,
        meta_orchestrator: Any = None,
    ) -> None:
        super().__init__(
            config=config,
            game_manager=game_manager or AmazonGameManager(config),
            meta_orchestrator=meta_orchestrator,
            title="Amazon Games Manager CLI",
        )

    def get_platform_commands(self) -> list[str]:
        """Include the 'nile' command in the registered platform commands."""
        cmds = super().get_platform_commands()
        cmds.append("nile")
        return cmds

    def add_nile(self) -> None:
        """Add argument parser options for the Nile command wrapper."""
        p = self.subparsers.add_parser("nile", help="Run arbitrary Nile commands")
        p.add_argument("extra_args", nargs="*", help="Arguments passed to Nile")

    def handle_nile(self, args: argparse.Namespace, game_mgr: AmazonGameManager) -> None:
        """Pass arbitrary arguments to and execute the Nile wrapper."""
        game_mgr.run_nile_command(getattr(args, "extra_args", []))
