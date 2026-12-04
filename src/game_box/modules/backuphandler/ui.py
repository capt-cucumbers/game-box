import logging
from typing import Any

logger = logging.getLogger(__name__)


class BackupHandlerUI:
    """UI extension for BackupHandler — injects platform and game option list entries."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, ui: Any) -> Any:
        """Register backup/restore options on the host UI."""
        module = self.module

        def on_platform_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
            opts.extend(
                [
                    {
                        "label": "Backup Game Saves (Installed)",
                        "id": "opt_backuphandler_backup_all",
                        "group": "Backup Handler",
                    },
                    {
                        "label": "Restore Game Saves (Installed)",
                        "id": "opt_backuphandler_restore_all",
                        "group": "Backup Handler",
                    },
                ]
            )

            def handle_backup_all() -> None:
                logger.info("Triggering batch saves backup...")
                for game_id in module.game_manager.get_manifest_game_ids():
                    profile_key = module.interface._get_profile_key(module.game_manager, game_id)
                    if profile_key in module.interface.profiles:
                        module.interface.backup_game_saves(module.game_manager, game_id)

            def handle_restore_all() -> None:
                logger.info("Triggering batch saves restore...")
                for game_id in module.game_manager.get_manifest_game_ids():
                    profile_key = module.interface._get_profile_key(module.game_manager, game_id)
                    if profile_key in module.interface.profiles:
                        module.interface.restore_game_saves(module.game_manager, game_id)

            ui_self._action_callbacks["opt_backuphandler_backup_all"] = handle_backup_all
            ui_self._action_callbacks["opt_backuphandler_restore_all"] = handle_restore_all

        def on_game_options(opts: list[dict[str, Any]], game_data: dict[str, Any], ui_self: Any) -> None:
            if not game_data.get("is_installed", False):
                return

            game_id = game_data["game_id"]
            profile_key = module.interface._get_profile_key(module.game_manager, game_id)

            if profile_key in module.interface.profiles:
                opts.extend(
                    [
                        {"label": "Backup Game Saves", "id": "opt_backuphandler_backup", "group": "Backup Handler"},
                        {
                            "label": "Restore Game Saves",
                            "id": "opt_backuphandler_restore",
                            "group": "Backup Handler",
                        },
                    ]
                )
                ui_self._action_callbacks["opt_backuphandler_backup"] = lambda gid=game_id: (
                    module.interface.backup_game_saves(module.game_manager, gid)
                )
                ui_self._action_callbacks["opt_backuphandler_restore"] = lambda gid=game_id: (
                    module.interface.restore_game_saves(module.game_manager, gid)
                )

        ui.register_hook("platform_options", on_platform_options)
        ui.register_hook("game_options", on_game_options)
        return ui
