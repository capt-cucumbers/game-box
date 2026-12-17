import logging
from typing import Any

logger = logging.getLogger(__name__)


class NonSteamUpdaterUI:
    """UI extension for Non-Steam Shortcuts — injects options to add/remove Steam shortcuts."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, ui: Any) -> Any:
        """Register non-Steam shortcut options on the host UI."""
        module = self.module

        def on_platform_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
            opts.extend(
                [
                    {
                        "label": "Update Non-Steam Shortcuts (Installed)",
                        "id": "opt_nonsteam_update_all",
                        "group": "Non-Steam Updater",
                    },
                ]
            )
            ui_self._action_callbacks["opt_nonsteam_update_all"] = lambda: module.interface.handle_batch_update(
                module.game_manager
            )

        def on_game_options(opts: list[dict[str, Any]], game_data: dict[str, Any], ui_self: Any) -> None:
            if not game_data.get("is_installed", False):
                return

            game_id = game_data["game_id"]

            manifest_game = module.game_manager.get_manifest_game(game_id) or {}
            addl_apps = manifest_game.get("addl_apps", [])
            has_shortcut = any(app.get("app_name") == "Play on Steam" for app in addl_apps)

            if has_shortcut:
                opts.extend(
                    [
                        {
                            "label": "Update Non-Steam Shortcut",
                            "id": "opt_nonsteam_update",
                            "group": "Non-Steam Updater",
                        },
                    ]
                )
                ui_self._action_callbacks["opt_nonsteam_update"] = lambda gid=game_id: (
                    module.interface.handle_game_update(
                        module.game_manager, module.game_manager.get_manifest_game(gid) or game_data
                    )
                )

        ui.register_hook("platform_options", on_platform_options)
        ui.register_hook("game_options", on_game_options)
        return ui
