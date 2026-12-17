import logging
from typing import Any

from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.modules.source_module import BaseSourceModule
from game_box.core.services.launcher_bridge import BaseBridgeGlobalModule
from game_box.modules.playniteupdater.cli import PlayniteUpdaterCLI
from game_box.modules.playniteupdater.config import PlayniteUpdaterConfig
from game_box.modules.playniteupdater.interface import PlayniteUpdaterInterface
from game_box.modules.playniteupdater.ui import PlayniteUpdaterUI

logger = logging.getLogger(__name__)


class PlayniteUpdaterModule(BaseSourceModule):
    """Module for managing Playnite integration."""

    def __init__(self, config: BaseConfig) -> None:
        super().__init__(config=config)
        self.playnite_config = PlayniteUpdaterConfig.load()
        self.enabled = self.playnite_config.enabled
        self.interface: PlayniteUpdaterInterface | None = None
        self.game_manager: BaseGameManager | None = None
        self._cli = PlayniteUpdaterCLI(self)
        self._ui = PlayniteUpdaterUI(self)

    def _init_interface(self, game_manager: BaseGameManager) -> None:
        """Lazily construct the Playnite updater interface on first use."""
        if self.interface is None:
            self.game_manager = game_manager
            source_id = getattr(game_manager, "source_id", "") or getattr(game_manager.config, "source_id", "")
            self.interface = PlayniteUpdaterInterface(
                platform_id=getattr(game_manager, "platform_id", "windows"),
                platform_name=getattr(game_manager, "platform_name", "Windows"),
                source_id=source_id,
                check_playnite_running=self.playnite_config.check_playnite_running,
                bridge_url=self.playnite_config.bridge_url,
                bridge_token=self.playnite_config.bridge_token,
                executable_path=self.playnite_config.executable_path,
                auto_start=self.playnite_config.auto_start,
                auto_start_timeout=self.playnite_config.auto_start_timeout,
                manifest_path=getattr(game_manager, "manifest_path", None),
                source_name=getattr(game_manager, "source_name", None),
            )

    def extend_game_manager(self, game_manager: BaseGameManager) -> BaseGameManager:
        """Wire the Playnite updater interface to the game manager instance."""
        self._init_interface(game_manager)
        return game_manager

    def extend_cli(self, cli: Any) -> Any:
        """Extend the host CLI with the playnite command."""
        self._init_interface(cli.game_manager)
        return self._cli.extend(cli)

    def extend_ui(self, ui: Any) -> Any:
        """Extend the host UI with Playnite update options."""
        self._init_interface(ui.game_manager)
        return self._ui.extend(ui)


class PlayniteUpdaterGlobalModule(BaseBridgeGlobalModule):
    """Global module for synchronizing Playnite across eligible sources."""

    command_name = "playnite"
    action_prefix = "playnite"
    launcher_name = "Playnite"
    source_module_cls = PlayniteUpdaterModule
    interface_cls = PlayniteUpdaterInterface
    check_running_attr = "check_playnite_running"

    def __init__(self, registry: dict[str, Any]) -> None:
        self.playnite_config = PlayniteUpdaterConfig.load()
        super().__init__(registry, bridge_config=self.playnite_config)
