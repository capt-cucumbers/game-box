import logging
import os
from pathlib import Path
from typing import Any

import requests

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame, _as_opt_nonneg_int
from game_box.sources.steam.auth import ApiKeyAuth
from game_box.sources.steam.config import SteamConfig
from game_box.sources.steam.helpers import parse_vdf

logger = logging.getLogger(__name__)


class SteamGameManager(BaseGameManager):
    """Manages the local Steam library and installations."""

    def __init__(self, config: SteamConfig) -> None:
        super().__init__(config)

    def _configure(self, config: Any) -> None:
        """Initialize Steam paths, API credentials, authentication, and hooks."""
        self.library_vdf_path = getattr(config, "steam_libraryfolders_vdf_path", None)
        self.steam_install_dir = getattr(config, "steam_install_dir", None)
        self.steam_api_key = getattr(config, "steam_api_key", "")
        self.steam_user_id = getattr(config, "steam_id", "")

        self.auth = ApiKeyAuth(self.steam_api_key, self.steam_user_id)

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)
        self.register_hook("do_remove", self._on_do_remove)

        self.register_hook("get_manifest_game_extra_fields", self._on_get_manifest_game_extra_fields)
        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)

    # -- Game Management Hooks --

    def _on_do_install(
        self,
        game_id: str,
        catalog_game: dict[str, Any],
        target_root_dir: str,
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Trigger a Steam install via URI and wait for user confirmation."""
        display_name = self._get_display_name(game_id)
        logger.info(f"Triggering Steam installation for {display_name}...")

        os.startfile(f"steam://install/{game_id}")  # type: ignore[attr-defined]

        logger.info(f"[USER ACTION REQUIRED] Steam has been triggered to install {display_name}.")
        logger.info("Please complete the installation dialog in the Steam client.")
        if not self._confirm_action("Confirm once the download has STARTED or COMPLETED in Steam to sync..."):
            result["error"] = f"Steam install cancelled or timed out waiting for confirmation for {display_name}."
            return

        installed_info = self._scan_installed_games().get(str(game_id))
        if not installed_info or not Path(installed_info.get("game_dir", "")).exists():
            result["error"] = f"Failed to verify installation in Steam library for {display_name}"
            return

        result["installed_info"] = installed_info

    def _on_do_import(
        self,
        game_id: str,
        game_dir: str,
        catalog_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Verify a Steam ACF manifest exists and register the local installation."""
        display_name = self._get_display_name(game_id)
        installed_info = self._scan_installed_games().get(str(game_id))
        if not installed_info:
            result["error"] = f"No Steam ACF manifest found for {display_name}. Recognition failed."
            return

        result["installed_info"] = {"game_dir": game_dir}

    def _on_do_verify(
        self,
        game_id: str,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Trigger Steam file verification via URI and wait for user confirmation."""
        display_name = self._get_display_name(game_id)
        logger.info(f"Triggering Steam verification for {display_name}...")

        os.startfile(f"steam://validate/{game_id}")  # type: ignore[attr-defined]

        logger.info(f"[USER ACTION REQUIRED] Steam has been triggered to verify {display_name}.")
        if not self._confirm_action("Confirm once the verification is COMPLETE in Steam to sync..."):
            result["error"] = f"Steam verify cancelled or timed out waiting for confirmation for {display_name}."
            return

        installed_info = self._scan_installed_games().get(str(game_id))
        if not installed_info:
            result["error"] = f"Failed to verify installation state for {display_name}"
            return

        result["installed_info"] = installed_info

    def _on_do_update(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Trigger a Steam update via URI and wait for user confirmation."""
        display_name = self._get_display_name(game_id)
        logger.info(f"Triggering Steam update for {display_name}...")

        os.startfile(f"steam://install/{game_id}")  # type: ignore[attr-defined]

        logger.info(f"[USER ACTION REQUIRED] Steam has been triggered to check for updates: {display_name}.")
        if not self._confirm_action("Confirm once the update is COMPLETE in Steam to sync..."):
            result["error"] = f"Steam update cancelled or timed out waiting for confirmation for {display_name}."
            return

        installed_info = self._scan_installed_games().get(str(game_id))
        if not installed_info:
            result["error"] = f"Failed to verify installation state for {display_name}"
            return

        result["installed_info"] = installed_info

    def _on_do_remove(self, game_id: str, game_dir: str, delete_files: bool, result: dict[str, Any]) -> None:
        """Trigger a Steam uninstall via URI and wait for user confirmation."""
        display_name = self._get_display_name(game_id)
        logger.info(f"Triggering Steam uninstallation for {display_name}...")

        os.startfile(f"steam://uninstall/{game_id}")  # type: ignore[attr-defined]

        logger.info(f"[USER ACTION REQUIRED] Steam has been triggered to uninstall {display_name}.")
        if not self._confirm_action("Confirm once the uninstallation is COMPLETE in Steam to sync..."):
            result["error"] = f"Steam uninstall cancelled or timed out waiting for confirmation for {display_name}."
            return

        result["files_handled"] = True

    # -- Game Management Methods --

    def launch_game(self, game_id: str, **kwargs: Any) -> bool:
        """Launch the game via Steam URI."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        display_name = self._get_display_name(game_id)
        logger.info(f"Launching {display_name} via Steam...")

        try:
            os.startfile(f"steam://rungameid/{game_id}")  # type: ignore[attr-defined]
            return True
        except Exception as e:
            logger.error(f"Failed to launch {display_name} via Steam: {e}")
            return False

    def move_game(
        self,
        game_id: str,
        target_root_dir: str | Path | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> bool:
        """Recognize installation relocation after manual Steam move and update manifest."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        current_dir = manifest_game.get("game_dir") or ""
        display_name = self._get_display_name(game_id)

        logger.info(f"[USER ACTION REQUIRED] Please move {display_name} via Steam Client.")
        logger.info("Path: Right-click > Properties > Installed Files > Move install folder...")
        if not self._confirm_action("Confirm once the move is COMPLETE in Steam to sync..."):
            logger.warning(f"Steam move cancelled or timed out waiting for confirmation for {display_name}.")
            return False

        installed_info = self._scan_installed_games().get(str(game_id))
        if not installed_info:
            logger.error(f"Failed to locate {display_name} in Steam libraries after move.")
            return False

        new_game_dir = installed_info.get("game_dir") or ""
        if not new_game_dir or Path(new_game_dir) == Path(current_dir):
            logger.error("Game directory has not changed after Steam move.")
            return False

        if not self._update_manifest_game(manifest_game, updates={"game_dir": new_game_dir}):
            logger.error(f"Failed to update manifest entry for {display_name}")
            return False

        logger.info(f"Successfully moved {display_name} to {new_game_dir}")
        return True

    # -- Data Management Helpers --

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame] | None:
        """Query the Steam Web API to build the owned games catalog."""
        if not self.steam_api_key or not self.steam_user_id:
            logger.error("Steam API key or ID missing. Skipping catalog build.")
            return {}

        params = {
            "key": self.steam_api_key,
            "steamid": self.steam_user_id,
            "format": "json",
            "include_appinfo": "1",
            "include_played_free_games": "1",
        }

        try:
            url = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v0001/"
            response = requests.get(url, params=params, timeout=15)
            if response.status_code != 200:
                logger.error(f"Steam API returned error status: {response.status_code}")
                return {}

            raw_games = response.json().get("response", {}).get("games", [])
        except Exception as e:
            logger.error(f"Failed to fetch Steam API library data: {e}")
            return {}

        catalog_data: dict[str, Any] = {}
        for game in raw_games:
            app_id = str(game.get("appid", ""))
            if app_id:
                catalog_data[app_id] = {
                    "game_id": app_id,
                    "source_id": self.source_id,
                    "game_name": game.get("name", "Unknown"),
                    "hints": {"steam": app_id},
                }

        return catalog_data

    def _scan_installed_game(self, game_id: str) -> dict[str, Any] | None:
        """Scan configured Steam library folders for a single app manifest."""
        app_id = str(game_id)
        for lib_path in self._resolve_library_folders():
            apps_path = Path(lib_path) / "steamapps"
            acf_path = apps_path / f"appmanifest_{app_id}.acf"
            if acf_path.exists() and (parsed := self._parse_acf_manifest(acf_path, apps_path)):
                return parsed
        return None

    def _scan_installed_games(self) -> dict[str, Any]:
        """Scan all configured Steam library folders for active .acf manifests."""
        installed_data: dict[str, Any] = {}
        for lib_path in self._resolve_library_folders():
            apps_path = Path(lib_path) / "steamapps"
            if not apps_path.exists():
                continue

            for acf_path in apps_path.glob("appmanifest_*.acf"):
                if parsed := self._parse_acf_manifest(acf_path, apps_path):
                    installed_data[parsed["game_id"]] = parsed

        return installed_data

    def _get_launcher_uri(self, app_id: str) -> str:
        """Return the steam:// URI for launching an app by ID."""
        return f"steam://rungameid/{app_id}"

    def _resolve_library_folders(self) -> list[str]:
        """Identify all configured Steam libraries by parsing libraryfolders.vdf."""
        libraries: list[str] = []

        if self.library_vdf_path and Path(self.library_vdf_path).exists():
            try:
                vdf_data = parse_vdf(self.library_vdf_path)
                root = vdf_data.get("libraryfolders") or vdf_data.get("LibraryFolders") or vdf_data

                for key, val in root.items():
                    if isinstance(val, dict) and "path" in val:
                        libraries.append(val["path"])
                    elif key.isdigit() and isinstance(val, str):
                        libraries.append(val)
            except Exception as e:
                logger.warning(f"Error parsing Steam libraryfolders.vdf: {e}")

        if not libraries and self.steam_install_dir and Path(self.steam_install_dir).exists():
            libraries.append(str(self.steam_install_dir))

        return sorted({str(Path(p).resolve()) for p in libraries if p and Path(p).exists()})

    def _parse_acf_manifest(self, acf_path: str | Path, apps_path: str | Path) -> dict[str, Any] | None:
        """Extract detailed installation metadata from a Steam ACF file."""
        try:
            data = parse_vdf(acf_path)
            app_state = data.get("AppState") or data.get("appstate") or data

            app_id = str(app_state.get("appid", ""))
            install_dir_name = app_state.get("installdir")
            if not app_id or not install_dir_name:
                return None

            info: dict[str, Any] = {
                "game_id": app_id,
                "game_name": app_state.get("name", "Unknown"),
                "game_folder": install_dir_name,
                "game_dir": str(Path(apps_path) / "common" / install_dir_name),
                "game_version": str(app_state.get("buildid", "")),
                "application_path": self._get_launcher_uri(app_id),
            }
            size_bytes = _as_opt_nonneg_int(app_state.get("SizeOnDisk") or app_state.get("sizeondisk"))
            if size_bytes is not None:
                info["install_size_bytes"] = size_bytes
            return info
        except Exception as e:
            logger.warning(f"Could not parse Steam manifest '{acf_path}': {e}")
            return None

    # -- Platform Hooks --

    def _on_get_manifest_game_extra_fields(
        self,
        game_id: str,
        overrides: dict[str, Any],
        manifest_game: dict[str, Any],
    ) -> None:
        """Set default Steam launch URI on new manifest entries."""
        manifest_game["application_path"] = self._get_launcher_uri(game_id)

    def _on_get_install_state_extra_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None,
        state: dict[str, Any],
    ) -> None:
        """Set application_path to the Steam launch URI on install."""
        state.update(
            {
                "application_path": self._get_launcher_uri(game_id),
                "application_arguments": "",
            }
        )
