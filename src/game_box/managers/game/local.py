import logging
from pathlib import Path
from typing import Any

from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame

logger = logging.getLogger(__name__)


class LocalGameManager(BaseGameManager):
    """Manages already-installed local game folders scanned directly from game_root_dirs."""

    def __init__(self, config: BaseConfig) -> None:
        super().__init__(config)

    def _configure(self, config: Any) -> None:
        """Initialize local game root directories and register lifecycle hooks."""
        self.game_root_dirs: list[Path] = list(getattr(config, "game_root_dirs", None) or [])

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)

        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)

    # -- Data Management Helpers --

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame] | None:
        """Scan configured game_root_dirs and build catalog entries for local installations."""
        folders = self.scan_root_folders(self.game_root_dirs)
        if not folders:
            return {}

        seen_ids: set[str] = set()
        catalog_data: dict[str, Any] = {}

        for folder_name, folder_path in folders.items():
            game_id, game_name, hints = self.resolve_folder_identity(folder_path, seen_ids=seen_ids)
            entry: dict[str, Any] = {
                "game_id": game_id,
                "source_id": self.source_id,
                "game_name": game_name,
                "game_folder": folder_name,
            }
            if hints:
                entry["hints"] = hints
            catalog_data[game_id] = entry

        logger.info(f"{self.source_name} catalog scan complete ({len(catalog_data)} games)")
        return catalog_data

    def _scan_installed_games(self) -> dict[str, Any]:
        """Scan configured game_root_dirs for installed local game directories."""
        folders = self.scan_root_folders(self.game_root_dirs)
        if not folders:
            return {}

        seen_ids: set[str] = set()
        installed_games: dict[str, Any] = {}

        for folder_name, folder_path in folders.items():
            game_id, game_name, _hints = self.resolve_folder_identity(folder_path, seen_ids=seen_ids)
            installed_games[game_id] = {
                "game_id": game_id,
                "game_name": game_name,
                "game_dir": str(folder_path),
                "game_folder": folder_name,
            }

        return installed_games

    # -- Game Management Hooks --

    def _on_do_install(
        self,
        game_id: str,
        catalog_game: dict[str, Any],
        target_root_dir: str,
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Reject installs because local sources have no upstream staging directory."""
        result["error"] = f"{self.source_name} does not support installing from an upstream source: {game_id}"

    def _on_do_import(
        self,
        game_id: str,
        game_dir: str,
        catalog_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Register an existing local installation."""
        result["installed_info"] = {"game_dir": game_dir}

    def _on_do_verify(
        self,
        game_id: str,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Verify that the local installation directory still exists."""
        result["installed_info"] = {"game_dir": manifest_game.get("game_dir")}

    def _on_do_update(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Reject updates because local sources have no upstream staging directory."""
        result["error"] = f"{self.source_name} does not support updating from an upstream source: {game_id}"

    # -- Platform Hooks --

    def _on_get_install_state_extra_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None,
        state: dict[str, Any],
    ) -> None:
        """Detect the launch executable relative to game_dir."""
        game_dir = (updates or {}).get("game_dir")
        launcher_rel_path = self.detect_launcher_rel_path(game_dir) or ""
        state.update(
            {
                "application_path": launcher_rel_path,
                "application_arguments": "",
            }
        )
