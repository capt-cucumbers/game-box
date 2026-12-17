import argparse
from typing import Any

from game_box.core.base.cli import BaseCLI
from game_box.managers.game.gog import GogGameManager
from game_box.sources.gog.config import GogConfig


class GogCLI(BaseCLI):
    """CLI for GOG.com game management."""

    def __init__(
        self,
        config: GogConfig,
        game_manager: GogGameManager | None = None,
        meta_orchestrator: Any = None,
    ) -> None:
        super().__init__(
            config=config,
            game_manager=game_manager or GogGameManager(config),
            meta_orchestrator=meta_orchestrator,
            title="GOG.com Manager CLI",
        )

    def get_platform_commands(self) -> list[str]:
        """Return the platform command names plus the GOGREPOC passthrough command."""
        cmds = super().get_platform_commands()
        cmds.append("gogrepoc")
        return cmds

    def add_gogrepoc(self) -> None:
        """Register the gogrepoc passthrough command."""
        p = self.subparsers.add_parser("gogrepoc", help="Run arbitrary GOGREPOC commands")
        p.add_argument("extra_args", nargs="*", help="Arguments passed to GOGREPOC")

    def handle_gogrepoc(self, args: argparse.Namespace, game_mgr: GogGameManager) -> None:
        """Forward the remaining CLI arguments to gogrepoc through the game manager."""
        game_mgr.run_gogrepoc_command(getattr(args, "extra_args", []))
