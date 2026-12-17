import argparse
import logging
from typing import Any

logger = logging.getLogger(__name__)


class NonSteamUpdaterCLI:
    """CLI extension for Non-Steam Shortcuts — registers the 'nonsteam' subcommand."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, cli: Any) -> Any:
        """Register the nonsteam command on the host CLI."""
        module = self.module

        def on_commands(subparsers: Any, cli_self: Any) -> None:
            p = subparsers.add_parser("nonsteam", help="Steam non-Steam game shortcut management")
            p.add_argument("-g", "--game-id", help="Target game ID")
            p.add_argument("--all", action="store_true", help="Process all manifest games")
            p.add_argument("--update-shortcut", action="store_true", help="Update Steam shortcut and download artwork")

            def handle_nonsteam(args: argparse.Namespace, game_mgr: Any, **kwargs: Any) -> None:
                if args.all and args.update_shortcut:
                    logger.info("Updating all Non-Steam shortcuts in Steam...")
                    module.interface.handle_batch_update(game_mgr)
                    return

                if not args.game_id:
                    logger.error("Error: --game-id is required unless using --all --update-shortcut.")
                    return

                if not args.update_shortcut:
                    logger.warning("No action specified. Use --update-shortcut.")
                    return

                # Resolve game data
                game_data = game_mgr.get_manifest_game(args.game_id)
                if not game_data:
                    catalog_game = game_mgr.get_catalog_game(args.game_id) or {}
                    game_data = {
                        "game_id": args.game_id,
                        "platform_id": getattr(game_mgr, "platform_id", "windows"),
                        "platform_name": getattr(game_mgr, "platform_name", "Windows"),
                        "source_id": getattr(game_mgr, "source_id", ""),
                        "source_name": getattr(game_mgr, "source_name", ""),
                        "game_name": catalog_game.get("game_name", args.game_id),
                    }

                logger.info(f"Updating Steam shortcut details/artwork for game {args.game_id}...")
                if module.interface.handle_game_update(game_mgr, game_data):
                    logger.info("Successfully updated Steam shortcut details/artwork.")
                else:
                    logger.error("Failed to update Steam shortcut details/artwork.")

            p.set_defaults(handler=handle_nonsteam)

        cli.register_hook("commands", on_commands)
        return cli
