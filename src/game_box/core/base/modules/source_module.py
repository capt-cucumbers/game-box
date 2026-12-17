from typing import TYPE_CHECKING

from game_box.core.base.config import BaseConfig
from game_box.core.protocols import ISourceModule

if TYPE_CHECKING:
    from game_box.core.base.cli import BaseCLI
    from game_box.core.base.managers.game_manager import BaseGameManager
    from game_box.core.base.ui import BaseUI


class BaseSourceModule(ISourceModule):
    """Base class for platform/source module extensions."""

    def __init__(self, config: BaseConfig) -> None:
        self.config = config
        self.enabled: bool = True

    def extend_game_manager(self, game_manager: "BaseGameManager") -> "BaseGameManager":
        """Optionally decorate or patch the GameManager instance."""
        return game_manager

    def extend_cli(self, cli: "BaseCLI") -> "BaseCLI":
        """Optionally decorate or patch the CLI instance."""
        return cli

    def extend_ui(self, ui: "BaseUI") -> "BaseUI":
        """Optionally decorate or patch the UI instance."""
        return ui
