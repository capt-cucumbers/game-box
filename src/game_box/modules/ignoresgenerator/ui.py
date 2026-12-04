import logging
from typing import Any

from game_box.core.services.ignore_service import IgnoreService

logger = logging.getLogger(__name__)


class IgnoresGeneratorUI:
    """Configures menu entries and actions for the main dashboard OptionList."""

    def __init__(self, module: Any) -> None:
        self.module = module

    def extend(self, ui: Any) -> Any:
        """Register duplicate ignores generation and clear options on the host UI under Duplicate Ignores Generator."""
        module = self.module

        def on_global_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
            opts.extend(
                [
                    {
                        "label": "Generate Duplicate Ignores (All)",
                        "id": "opt_ignores_generate_duplicates",
                        "group": "Duplicate Ignores Generator",
                    },
                    {
                        "label": "Clear Duplicate Ignores (All)",
                        "id": "opt_ignores_clear_duplicates",
                        "group": "Duplicate Ignores Generator",
                    },
                ]
            )

            def run_generate() -> None:
                module.interface.run(fuzzy=False, skip_duplicates=False, skip_includes=False)

            def run_clear() -> None:
                IgnoreService.clear_ignores(duplicates_only=True, base_dir=module.ignores_config.base_dir)

            ui_self._action_callbacks["opt_ignores_generate_duplicates"] = run_generate
            ui_self._action_callbacks["opt_ignores_clear_duplicates"] = run_clear

        def on_platform_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
            source_id = getattr(ui_self.game_manager, "source_id", None) or getattr(ui_self.config, "source_id", None)
            if not source_id:
                return
            gen_id = f"opt_ignores_generate_duplicates_{source_id}"
            clr_id = f"opt_ignores_clear_duplicates_{source_id}"
            opts.extend(
                [
                    {
                        "label": "Generate Duplicate Ignores",
                        "id": gen_id,
                        "group": "Duplicate Ignores Generator",
                    },
                    {
                        "label": "Clear Duplicate Ignores",
                        "id": clr_id,
                        "group": "Duplicate Ignores Generator",
                    },
                ]
            )

            def run_platform_generate() -> None:
                module.interface.run(target_source=source_id, fuzzy=False, skip_duplicates=False, skip_includes=False)

            def run_platform_clear() -> None:
                IgnoreService.clear_ignores(
                    source_id=source_id,
                    duplicates_only=True,
                    base_dir=module.ignores_config.base_dir,
                )

            ui_self._action_callbacks[gen_id] = run_platform_generate
            ui_self._action_callbacks[clr_id] = run_platform_clear

        ui.register_hook("global_options", on_global_options)
        ui.register_hook("platform_options", on_platform_options)
        return ui
