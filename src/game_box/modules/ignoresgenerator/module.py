import argparse
import logging
from collections.abc import Callable
from typing import Any

from game_box.core.base.modules.global_module import BaseGlobalModule
from game_box.core.plugin import SourcePlugin
from game_box.modules.ignoresgenerator.cli import IgnoresGeneratorCLI
from game_box.modules.ignoresgenerator.config import IgnoresGeneratorConfig
from game_box.modules.ignoresgenerator.interface import IgnoresGeneratorInterface
from game_box.modules.ignoresgenerator.ui import IgnoresGeneratorUI

logger = logging.getLogger(__name__)


class IgnoresGeneratorModule(BaseGlobalModule):
    """Global module for identifying duplicates across platform libraries and compiling ignores."""

    def __init__(self, registry: dict[str, SourcePlugin]) -> None:
        super().__init__(registry=registry)
        self.ignores_config = IgnoresGeneratorConfig.load()
        self.enabled = self.ignores_config.enabled
        self.interface = IgnoresGeneratorInterface(registry, self.ignores_config)
        self._cli = IgnoresGeneratorCLI(self)
        self._ui = IgnoresGeneratorUI(self)

    def extend_cli(self, parser: argparse.ArgumentParser, bulk_commands: set[str]) -> argparse.ArgumentParser:
        """Register the global 'ignores' command and parsing options."""
        return self._cli.extend(parser, bulk_commands)

    def extend_ui(self, ui: Any) -> Any:
        """Add options and action handlers to the main Dashboard list."""
        return self._ui.extend(ui)

    def run_cli_command(self, command_name: str, args: Any, get_managers_cb: Callable[..., Any]) -> bool:
        """Execute the command line parser handlers."""
        return self._cli.run_cli_command(command_name, args, get_managers_cb)
