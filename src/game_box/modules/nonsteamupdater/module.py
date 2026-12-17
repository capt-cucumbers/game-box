import argparse
import logging
from collections.abc import Callable
from typing import Any

from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.modules.global_module import (
    BaseGlobalModule,
    execute_global_source_batch,
    find_global_game_targets,
    resolve_global_sources,
)
from game_box.core.base.modules.source_module import BaseSourceModule
from game_box.modules.nonsteamupdater.cli import NonSteamUpdaterCLI
from game_box.modules.nonsteamupdater.config import NonSteamUpdaterConfig
from game_box.modules.nonsteamupdater.interface import NonSteamUpdaterInterface
from game_box.modules.nonsteamupdater.ui import NonSteamUpdaterUI

logger = logging.getLogger(__name__)


class NonSteamUpdaterModule(BaseSourceModule):
    """Module for managing Steam Non-Steam Game Shortcuts."""

    def __init__(self, config: BaseConfig) -> None:
        super().__init__(config=config)
        self.nonsteam_config = NonSteamUpdaterConfig.load()
        self.enabled = self.nonsteam_config.enabled
        self.interface: NonSteamUpdaterInterface | None = None
        self.game_manager: BaseGameManager | None = None
        self._cli = NonSteamUpdaterCLI(self)
        self._ui = NonSteamUpdaterUI(self)

    def _init_interface(self, game_manager: BaseGameManager) -> None:
        """Lazily construct the non-Steam updater interface on first use."""
        if self.interface is None:
            self.game_manager = game_manager
            self.interface = NonSteamUpdaterInterface(
                updater_dir=self.nonsteam_config.non_steam_updater_dir,
                steam3_id=self.nonsteam_config.steam3_id,
                check_steam_running=self.nonsteam_config.check_steam_running,
            )

    def extend_game_manager(self, game_manager: BaseGameManager) -> BaseGameManager:
        """Attach shortcut-sync hooks to the game manager instance."""
        self._init_interface(game_manager)

        game_manager.register_hook("post_sync_manifest", self._on_post_sync_manifest)
        game_manager.register_hook("post_update_manifest_game", self._on_post_update_manifest_game)

        return game_manager

    def extend_cli(self, cli: Any) -> Any:
        """Extend the host CLI with the nonsteam command."""
        self._init_interface(cli.game_manager)
        return self._cli.extend(cli)

    def extend_ui(self, ui: Any) -> Any:
        """Extend the host UI with non-Steam shortcut options."""
        self._init_interface(ui.game_manager)
        return self._ui.extend(ui)

    def _on_post_sync_manifest(self, game_manager: BaseGameManager) -> None:
        """Sync Steam shortcut state in the manifest after a full sync."""
        logger.debug("NonSteamUpdater: Updating Steam shortcut status in manifest post-sync...")
        if self.interface:
            self.interface.update_manifest_non_steam_shortcuts(game_manager)

    def _on_post_update_manifest_game(
        self,
        game_id: str,
        game_data: dict[str, Any],
        game_dir: str | None,
        write_sidecars: bool,
    ) -> None:
        """Sync the Steam shortcut state for a single manifest game."""
        logger.debug(f"NonSteamUpdater: Updating Steam shortcut status for {game_data.get('game_name')}...")
        if self.interface and self.game_manager:
            self.interface.update_game_non_steam_shortcut(self.game_manager, game_id)


class NonSteamUpdaterGlobalModule(BaseGlobalModule):
    """Global module for synchronizing Steam non-Steam shortcuts across eligible sources."""

    def __init__(self, registry: dict[str, Any]) -> None:
        super().__init__(registry=registry)
        self.nonsteam_config = NonSteamUpdaterConfig.load()
        self.enabled = self.nonsteam_config.enabled
        self._interface: NonSteamUpdaterInterface | None = None

    @property
    def interface(self) -> NonSteamUpdaterInterface:
        """Lazily construct the NonSteamUpdaterInterface when actually invoked."""
        if self._interface is None:
            self._interface = NonSteamUpdaterInterface(
                updater_dir=self.nonsteam_config.non_steam_updater_dir,
                steam3_id=self.nonsteam_config.steam3_id,
                check_steam_running=self.nonsteam_config.check_steam_running,
            )
        return self._interface

    @interface.setter
    def interface(self, value: NonSteamUpdaterInterface | None) -> None:
        self._interface = value

    def eligible_sources(self, *, target_source: str | None = None) -> list[str]:
        """Return enabled registry source IDs permitted for Non-Steam shortcut updates."""
        return resolve_global_sources(
            self.registry,
            source_module_cls=NonSteamUpdaterModule,
            include_sources=self.nonsteam_config.global_sources,
            exclude_sources=self.nonsteam_config.global_exclude_sources,
            target_source=target_source,
        )

    def _check_steam_preflight(self) -> str | None:
        """Fail fast once before looping over sources if Steam is currently running."""
        if self.interface.is_steam_running():
            msg = "Steam is currently running. Please close Steam before performing update modifications."
            logger.warning(msg)
            return msg
        return None

    def run_batch_across_sources(
        self,
        *,
        get_managers_cb: Callable[..., Any] | None = None,
        target_source: str | None = None,
    ) -> dict[str, Any]:
        """Reconcile removals and update Steam shortcuts for all globally eligible sources."""
        return execute_global_source_batch(
            self.registry,
            action_label="Non-Steam shortcuts global update",
            source_module_cls=NonSteamUpdaterModule,
            include_sources=self.nonsteam_config.global_sources,
            exclude_sources=self.nonsteam_config.global_exclude_sources,
            target_source=target_source,
            get_managers_cb=get_managers_cb,
            preflight=self._check_steam_preflight,
            run_source=lambda _src, _plugin, gm: self.interface.handle_batch_update(gm),
        )

    def extend_cli(self, parser: argparse.ArgumentParser, bulk_commands: set[str]) -> argparse.ArgumentParser:
        """Register the global 'nonsteam' command on the host bulk command set."""
        bulk_commands.add("nonsteam")
        return parser

    def extend_ui(self, ui: Any) -> Any:
        """Register cross-source Non-Steam shortcut update option under global dashboard options."""

        def on_global_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
            if not self.eligible_sources():
                return
            opts.append(
                {
                    "label": "Update Non-Steam Shortcuts (All Sources)",
                    "id": "opt_nonsteam_update_all",
                    "group": "Non-Steam Updater",
                }
            )
            ui_self._action_callbacks["opt_nonsteam_update_all"] = lambda: self.run_batch_across_sources(
                get_managers_cb=getattr(ui_self, "_manager_getter", None)
            )

        ui.register_hook("global_options", on_global_options)
        return ui

    def run_cli_command(self, command_name: str, args: Any, get_managers_cb: Callable[..., Any]) -> bool:
        """Execute global CLI invocations for Non-Steam shortcuts across eligible sources."""
        if command_name != "nonsteam":
            return False

        parser = argparse.ArgumentParser(description="Steam non-Steam game shortcut global orchestration.")
        parser.add_argument("-s", "--source-id", help="Restrict update to a specific eligible source ID.")
        parser.add_argument("-g", "--game-id", help="Target game ID.")
        parser.add_argument("--all", action="store_true", help="Process all eligible sources.")
        parser.add_argument("--update-shortcut", action="store_true", help="Update Steam shortcut and artwork.")
        parsed = parser.parse_args(args)

        if parsed.game_id:
            if self._check_steam_preflight() is not None:
                return True
            matches = find_global_game_targets(
                self.registry,
                game_id=parsed.game_id,
                source_module_cls=NonSteamUpdaterModule,
                include_sources=self.nonsteam_config.global_sources,
                exclude_sources=self.nonsteam_config.global_exclude_sources,
                target_source=parsed.source_id,
                get_managers_cb=get_managers_cb,
            )
            if not matches:
                logger.info(f"No eligible game found for Non-Steam shortcut update: {parsed.game_id}")
                return True
            for source_id, _plugin, game_mgr, game_data in matches:
                if self.interface.handle_game_update(game_mgr, game_data):
                    logger.info(f"  Updated Non-Steam shortcut for {source_id}:{parsed.game_id}")
                else:
                    logger.error(f"  Failed Non-Steam shortcut update for {source_id}:{parsed.game_id}")
            return True

        self.run_batch_across_sources(
            get_managers_cb=get_managers_cb,
            target_source=parsed.source_id,
        )
        return True
