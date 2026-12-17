import logging
from typing import Any

from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.modules.source_module import BaseSourceModule
from game_box.modules.backuphandler.cli import BackupHandlerCLI
from game_box.modules.backuphandler.config import BackupHandlerConfig
from game_box.modules.backuphandler.interface import BackupHandlerInterface
from game_box.modules.backuphandler.ui import BackupHandlerUI

logger = logging.getLogger(__name__)


class BackupHandlerModule(BaseSourceModule):
    """Module for managing game save backups and restorations via backup-handler."""

    def __init__(self, config: BaseConfig) -> None:
        super().__init__(config=config)
        self.backuphandler_config = BackupHandlerConfig.load()
        self.enabled = self.backuphandler_config.enabled
        self.interface: BackupHandlerInterface | None = None
        self.game_manager: BaseGameManager | None = None
        self._cli = BackupHandlerCLI(self)
        self._ui = BackupHandlerUI(self)

    def _init_interface(self, game_manager: BaseGameManager) -> None:
        """Lazily construct the backup-handler interface on first use."""
        if self.interface is None:
            self.game_manager = game_manager
            self.interface = BackupHandlerInterface(
                backup_handler_dir=self.backuphandler_config.backup_handler_dir,
                profiles=self.backuphandler_config.profiles,
                base_dir=self.backuphandler_config.base_dir,
            )

    def extend_game_manager(self, game_manager: BaseGameManager) -> BaseGameManager:
        """Attach backup-save hooks to the game manager instance."""
        self._init_interface(game_manager)

        game_manager.register_hook("post_sync_manifest", self._on_post_sync_manifest)
        game_manager.register_hook("post_update_manifest_game", self._on_post_update_manifest_game)

        return game_manager

    def extend_cli(self, cli: Any) -> Any:
        """Extend the host CLI with the backuphandler command."""
        self._init_interface(cli.game_manager)
        return self._cli.extend(cli)

    def extend_ui(self, ui: Any) -> Any:
        """Extend the host UI with backup/restore options."""
        self._init_interface(ui.game_manager)
        return self._ui.extend(ui)

    def _on_post_sync_manifest(self, game_manager: BaseGameManager) -> None:
        """Update backup-save additional apps in the manifest after a full sync."""
        logger.debug("BackupHandler: Updating Backup Saves additional apps in manifest post-sync...")
        if self.interface:
            self.interface.update_manifest_backup_apps(game_manager)

    def _on_post_update_manifest_game(
        self,
        game_id: str,
        game_data: dict[str, Any],
        game_dir: str | None,
        write_sidecars: bool,
    ) -> None:
        """Update the backup-save additional app for a single manifest game."""
        logger.debug(f"BackupHandler: Updating Backup Saves additional app for {game_data.get('game_name')}...")
        if self.interface and self.game_manager:
            self.interface.update_game_backup_app(self.game_manager, game_id)
