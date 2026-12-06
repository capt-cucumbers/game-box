import logging
from typing import Any

from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.modules.source_module import BaseSourceModule
from game_box.core.services.launcher_bridge import BaseBridgeGlobalModule
from game_box.modules.launchboxupdater.cli import LaunchBoxUpdaterCLI
from game_box.modules.launchboxupdater.config import LaunchBoxUpdaterConfig
from game_box.modules.launchboxupdater.interface import LaunchBoxUpdaterInterface
from game_box.modules.launchboxupdater.ui import LaunchBoxUpdaterUI

logger = logging.getLogger(__name__)


class LaunchBoxUpdaterModule(BaseSourceModule):
    """Module for managing LaunchBox integration."""

    def __init__(self, config: BaseConfig) -> None:
        super().__init__(config=config)
        self.launchbox_config = LaunchBoxUpdaterConfig.load()
        self.enabled = self.launchbox_config.enabled
        self.interface: LaunchBoxUpdaterInterface | None = None
        self.game_manager: BaseGameManager | None = None
        self._cli = LaunchBoxUpdaterCLI(self)
        self._ui = LaunchBoxUpdaterUI(self)

    def _init_interface(self, game_manager: BaseGameManager) -> None:
        """Lazily construct the LaunchBox updater interface on first use."""
        if self.interface is None:
            self.game_manager = game_manager
            source_id = getattr(game_manager, "source_id", "") or getattr(game_manager.config, "source_id", "")
            self.interface = LaunchBoxUpdaterInterface(
                platform_id=getattr(game_manager, "platform_id", "windows"),
                platform_name=getattr(game_manager, "platform_name", "Windows"),
                source_id=source_id,
                check_launchbox_running=self.launchbox_config.check_launchbox_running,
                bridge_url=self.launchbox_config.bridge_url,
                bridge_token=self.launchbox_config.bridge_token,
                executable_path=self.launchbox_config.executable_path,
                auto_start=self.launchbox_config.auto_start,
                auto_start_timeout=self.launchbox_config.auto_start_timeout,
                manifest_path=getattr(game_manager, "manifest_path", None),
                source_name=getattr(game_manager, "source_name", None),
            )

    def extend_game_manager(self, game_manager: BaseGameManager) -> BaseGameManager:
        """Wire the LaunchBox updater interface to the game manager instance."""
        self._init_interface(game_manager)
        return game_manager

    def extend_cli(self, cli: Any) -> Any:
        """Extend the host CLI with the launchbox command."""
        self._init_interface(cli.game_manager)
        return self._cli.extend(cli)

    def extend_ui(self, ui: Any) -> Any:
        """Extend the host UI with LaunchBox update options."""
        self._init_interface(ui.game_manager)
        return self._ui.extend(ui)


class LaunchBoxUpdaterGlobalModule(BaseBridgeGlobalModule):
    """Global module for synchronizing LaunchBox across eligible sources."""

    command_name = "launchbox"
    action_prefix = "launchbox"
    launcher_name = "LaunchBox"
    source_module_cls = LaunchBoxUpdaterModule
    interface_cls = LaunchBoxUpdaterInterface
    check_running_attr = "check_launchbox_running"

    def __init__(self, registry: dict[str, Any]) -> None:
        self.launchbox_config = LaunchBoxUpdaterConfig.load()
        super().__init__(registry, bridge_config=self.launchbox_config)
