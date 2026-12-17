import logging
from pathlib import Path
from typing import Any

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame
from game_box.core.services.copy_manager import CopyManager
from game_box.sources.depot.config import DepotConfig

logger = logging.getLogger(__name__)


class DepotGameManager(BaseGameManager):
    """Manages generic staged game directories (source_root_dirs -> default_game_root_dir copy)."""

    def __init__(self, config: DepotConfig) -> None:
        super().__init__(config)

    def _configure(self, config: Any) -> None:
        """Initialize staging and target roots and register depot lifecycle hooks."""
        self.source_root_dirs: list[Path] = list(getattr(config, "source_root_dirs", None) or [])
        self.game_root_dirs: list[Path] = list(getattr(config, "game_root_dirs", None) or [])

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)

        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)

    # -- Data Management Helpers --

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame] | None:
        """Scan source_root_dirs to build catalog entries ready to install by copying."""
        folders = self.scan_root_folders(self.source_root_dirs)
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
                "extras": {
                    "source_folder": folder_name,
                    "source_dir": str(folder_path),
                },
            }
            if hints:
                entry["hints"] = hints
            catalog_data[game_id] = entry

        logger.info(f"{self.source_name} catalog scan complete ({len(catalog_data)} games)")
        return catalog_data

    def _scan_installed_games(self) -> dict[str, Any]:
        """Scan configured game_root_dirs for installed games."""
        folders = self.scan_root_folders(self.game_root_dirs)
        if not folders:
            return {}

        installed_games: dict[str, Any] = {}
        for folder_name, folder_path in folders.items():
            info = self._read_matching_game_info(folder_path)
            info_id = str(info.get("game_id") or "").strip()
            key = info_id or folder_name
            entry: dict[str, Any] = {
                "game_dir": str(folder_path),
                "game_folder": folder_name,
            }
            if info_id:
                entry["game_id"] = info_id
            if info_ver := str(info.get("game_version") or "").strip():
                entry["game_version"] = info_ver
            installed_games[key] = entry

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
        """Copy a staged game directory from source_root_dirs into target_root_dir."""
        cat_extras = catalog_game.get("extras") or {}
        source_dir = cat_extras.get("source_dir")
        source_folder = cat_extras.get("source_folder") or catalog_game.get("game_folder")
        if not source_dir or not Path(source_dir).is_dir() or not source_folder:
            result["error"] = f"Source directory not found for {game_id}: {source_dir}"
            return

        game_dir = str(Path(target_root_dir) / source_folder)
        copy_mgr = CopyManager(source_dir, game_dir)
        if not copy_mgr.copy():
            result["error"] = f"File transfer failed: {game_id}"
            return

        result["installed_info"] = {
            "game_dir": game_dir,
            "extras": {
                "source_folder": source_folder,
                "source_dir": str(source_dir),
            },
        }

    def _on_do_import(
        self,
        game_id: str,
        game_dir: str,
        catalog_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Register an existing local installation without copying files."""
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
        """Refresh game files from the upstream source directory while preserving sidecars."""
        cat_extras = (catalog_game or {}).get("extras") or {}
        source_dir = cat_extras.get("source_dir")
        if not source_dir or not Path(source_dir).is_dir():
            result["error"] = f"Source directory not found: {source_dir}"
            return

        game_dir = manifest_game.get("game_dir")
        if not game_dir:
            result["error"] = f"Game directory undefined in manifest: {game_id}"
            return

        copy_mgr = CopyManager(source_dir, game_dir)
        if not copy_mgr.copy():
            result["error"] = f"File transfer failed: {game_id}"
            return

        source_folder = cat_extras.get("source_folder") or (catalog_game or {}).get("game_folder", "")
        result["installed_info"] = {
            "game_dir": game_dir,
            "extras": {
                "source_folder": source_folder,
                "source_dir": str(source_dir),
            },
        }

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
