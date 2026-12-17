import argparse
import logging
from typing import Any

logger = logging.getLogger(__name__)


class BackupHandlerCLI:
    """CLI extension for BackupHandler — registers the 'backuphandler' subcommand."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, cli: Any) -> Any:
        """Register the backuphandler command on the host CLI."""
        module = self.module

        def on_commands(subparsers: Any, cli_self: Any) -> None:
            p = subparsers.add_parser("backuphandler", help="Backup and restore game save files")
            p.add_argument("-g", "--game-id", help="Target game ID")
            p.add_argument("--all", action="store_true", help="Process all manifest games")
            mode_group = p.add_mutually_exclusive_group()
            mode_group.add_argument("--backup", action="store_true", help="Execute save file backup (Default)")
            mode_group.add_argument("--restore", action="store_true", help="Execute save file restoration")

            def handle_backuphandler(args: argparse.Namespace, game_mgr: Any, **kwargs: Any) -> None:
                targets = []
                if args.game_id:
                    targets = [args.game_id]
                elif args.all:
                    targets = game_mgr.get_manifest_game_ids()

                if not targets:
                    logger.info("No games found for BackupHandler operation")
                    return

                # Default to backup mode
                mode = "restore" if args.restore else "backup"

                logger.info(f"Processing {len(targets)} items for BackupHandler ({mode})...")
                for target in targets:
                    game_id = target.get("game_id") if isinstance(target, dict) else target
                    if mode == "backup":
                        if module.interface.backup_game_saves(game_mgr, game_id):
                            logger.info(f"  Backup successful for {game_id}")
                        else:
                            logger.error(f"  Backup failed or skipped for {game_id}")
                    else:
                        if module.interface.restore_game_saves(game_mgr, game_id):
                            logger.info(f"  Restore successful for {game_id}")
                        else:
                            logger.error(f"  Restore failed or skipped for {game_id}")

            p.set_defaults(handler=handle_backuphandler)

        cli.register_hook("commands", on_commands)
        return cli
