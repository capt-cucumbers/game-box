import argparse
from typing import Any

from game_box.core.base.cli import BaseCLI
from game_box.managers.game.epic import EpicGameManager
from game_box.sources.epic.config import EpicConfig


class EpicCLI(BaseCLI):
    """CLI for Epic Games management."""

    def __init__(
        self,
        config: EpicConfig,
        game_manager: EpicGameManager | None = None,
        meta_orchestrator: Any = None,
    ) -> None:
        super().__init__(
            config=config,
            game_manager=game_manager or EpicGameManager(config),
            meta_orchestrator=meta_orchestrator,
            title="Epic Games Manager CLI",
        )

    def get_platform_commands(self) -> list[str]:
        """Include the 'legendary' command in the registered platform commands."""
        cmds = super().get_platform_commands()
        cmds.append("legendary")
        return cmds

    def add_legendary(self) -> None:
        """Add argument parser options for the Legendary command wrapper."""
        p = self.subparsers.add_parser("legendary", help="Run arbitrary Legendary commands")
        p.add_argument("extra_args", nargs="*", help="Arguments passed to Legendary")

    def handle_legendary(self, args: argparse.Namespace, game_mgr: EpicGameManager) -> None:
        """Pass arbitrary arguments to and execute the Legendary wrapper."""
        game_mgr.run_legendary_command(getattr(args, "extra_args", []))
