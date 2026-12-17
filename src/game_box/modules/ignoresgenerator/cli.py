import argparse
import logging
from collections.abc import Callable
from typing import Any

from game_box.core.services.ignore_service import IgnoreService

logger = logging.getLogger(__name__)


class IgnoresGeneratorCLI:
    """Configures command line flags and handles CLI command dispatching."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, parser: argparse.ArgumentParser, bulk_commands: set[str]) -> argparse.ArgumentParser:
        """Adds 'ignores' to bulk command registry."""
        bulk_commands.add("ignores")
        return parser

    def run_cli_command(self, command_name: str, args: Any, get_managers_cb: Callable[..., Any]) -> bool:
        """Processes arguments and dispatches command requests to interface."""
        if command_name != "ignores":
            return False

        # Parse local options
        parser = argparse.ArgumentParser(description="Generate/compile platform library ignore files.")
        parser.add_argument(
            "--source-id",
            "-s",
            help="Generate ignores for a specific source ID only.",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Clear generated duplicate ignores.",
        )
        parser.add_argument(
            "--fuzzy",
            action="store_true",
            help="Enable fuzzy matching for duplicate detection.",
        )
        parser.add_argument(
            "--skip-duplicates",
            action="store_true",
            help="Skip automatic duplicate identification (useful when refreshing the report from includes only).",
        )
        parser.add_argument(
            "--skip-includes",
            action="store_true",
            help="Skip reporting manual ignore include files.",
        )

        parsed_args = parser.parse_args(args)

        if parsed_args.clear:
            count = IgnoreService.clear_ignores(
                source_id=parsed_args.source_id,
                duplicates_only=True,
                base_dir=self.module.ignores_config.base_dir,
            )
            logger.info(f"Cleared {count} generated duplicate ignore file(s).")
            return True

        self.module.interface.run(
            fuzzy=parsed_args.fuzzy,
            skip_duplicates=parsed_args.skip_duplicates,
            skip_includes=parsed_args.skip_includes,
            target_source=parsed_args.source_id,
        )
        return True
