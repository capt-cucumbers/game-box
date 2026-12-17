import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame, _as_opt_nonneg_int
from game_box.core.utils import (
    get_abs_path,
    get_windows_no_window_kwargs,
    run_command,
    sanitize_filename,
    split_cli_args,
)
from game_box.sources.epic.auth import LegendaryAuth
from game_box.sources.epic.config import EpicConfig

logger = logging.getLogger(__name__)


class EpicGameManager(BaseGameManager):
    """Manages Epic Games library and installations using legendary."""

    def __init__(self, config: EpicConfig) -> None:
        super().__init__(config)

    def _configure(self, config: Any) -> None:
        """Initialize Legendary executable path, authentication, and hooks."""
        self.legendary_path = getattr(config, "legendary_path", None)
        self.legendary_config_dir: Path | str | None = getattr(config, "legendary_config_dir", None)

        self.auth = LegendaryAuth(
            legendary_path=self.legendary_path,
            legendary_config_dir=self.legendary_config_dir,
        )

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)
        self.register_hook("do_move", self._on_do_move)
        self.register_hook("do_remove", self._on_do_remove)

        self.register_hook("get_manifest_game_extra_fields", self._on_get_manifest_game_extra_fields)
        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)

    # -- Data Management Helpers --

    def _legendary_env(self) -> dict[str, str] | None:
        """Return isolated environment overrides for Legendary CLI subprocesses."""
        if getattr(self, "legendary_config_dir", None):
            return {"LEGENDARY_CONFIG_PATH": str(self.legendary_config_dir)}
        return None

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame]:
        """Scan Epic library via Legendary and build canonical catalog entries."""
        if not self._ensure_authorized():
            logger.warning("Auth failure; skipping catalog build.")
            return {}

        logger.info("Building Epic Games catalog...")
        raw_assets = self._fetch_raw_library_data()
        if not raw_assets:
            return {}

        return self._parse_library_data(raw_assets)  # type: ignore[return-value]

    def _fetch_raw_library_data(self) -> list[Any]:
        """Fetch raw game list from Legendary CLI."""
        try:
            if not self.legendary_path:
                logger.error("legendary_path is not configured.")
                return []
            command = [str(self.legendary_path), "list", "--json"]
            result = run_command(command, env=self._legendary_env())
            stdout = result["stdout"]
            if not stdout:
                return []
            return json.loads(stdout)
        except Exception as e:
            logger.error(f"Failed to fetch Legendary asset data: {e}")
            return []

    def _parse_library_data(self, raw_assets: list[Any]) -> dict[str, Any]:
        """Normalize raw Legendary assets into canonical CatalogGame records."""
        catalog_data: dict[str, Any] = {}
        for game in raw_assets:
            app_name = game.get("app_name")
            if not app_name:
                continue

            title = game.get("app_title") or "Unknown"
            folder_name = self._resolve_folder_name(game, title)
            asset_info = game.get("asset_infos", {}).get("Windows", {})

            namespace = game.get("metadata", {}).get("namespace")
            if not namespace:
                for asset in game.get("asset_infos", {}).values():
                    if val := asset.get("namespace"):
                        namespace = val
                        break

            catalog_item_id = asset_info.get("catalog_item_id") or game.get("metadata", {}).get("id")
            if not catalog_item_id:
                for asset in game.get("asset_infos", {}).values():
                    if val := asset.get("catalog_item_id"):
                        catalog_item_id = val
                        break

            catalog_data[app_name] = {
                "game_id": app_name,
                "source_id": self.source_id,
                "game_name": title,
                "game_folder": folder_name,
                "game_version": asset_info.get("build_version", ""),
                "hints": {"epic": app_name},
                "extras": {
                    "app_name": app_name,
                    "namespace": namespace or "",
                    "catalog_item_id": catalog_item_id or "",
                },
            }

        return catalog_data

    def _resolve_folder_name(self, game_data: dict[str, Any], title: str) -> str:
        """Resolve the preferred folder name from Legendary metadata or game title."""
        folder_name = None
        if (
            (metadata := game_data.get("metadata", {}))
            and (custom_attrs := metadata.get("customAttributes", {}))
            and (folder_attr := custom_attrs.get("FolderName", {}))
        ):
            folder_name = folder_attr.get("value")

        return folder_name or sanitize_filename(title)

    def _scan_installed_games(self) -> dict[str, Any]:
        """Scan Legendary for currently installed Epic games."""
        logger.info("Scanning for installed Epic Games...")
        if not self.legendary_path:
            return {}

        command = [str(self.legendary_path), "list-installed", "--json"]
        result = run_command(command, env=self._legendary_env())
        stdout = result["stdout"]
        if not stdout:
            return {}

        try:
            raw_installed = json.loads(stdout)
            return self._parse_installed_data(raw_installed)
        except Exception as e:
            logger.error(f"Failed to decode JSON from legendary 'list-installed' output: {e}")
            return {}

    def _parse_installed_data(self, raw_installed: list[Any]) -> dict[str, Any]:
        """Standardize raw Legendary installation entries."""
        installed_data: dict[str, Any] = {}
        for game in raw_installed:
            app_name = game.get("app_name")
            if not app_name:
                continue

            game_dir = game.get("install_path", "")
            executable = game.get("executable", "")
            app_path = get_abs_path(executable, game_dir) if executable and "://" not in executable else executable

            info: dict[str, Any] = {
                "game_id": app_name,
                "game_name": game.get("title"),
                "game_dir": game_dir,
                "game_folder": Path(game_dir).name if game_dir else "",
                "game_version": game.get("version", ""),
                "application_path": app_path,
            }
            install_size = _as_opt_nonneg_int(game.get("install_size"))
            if install_size is not None:
                info["install_size_bytes"] = install_size
            installed_data[app_name] = info
        return installed_data

    # -- Game Management Methods --

    def launch_game(self, game_id: str, **kwargs: Any) -> bool:
        """Launch the game using Legendary CLI."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        if not self.legendary_path:
            logger.error("Legendary CLI path is not configured.")
            return False

        display_name = self._get_display_name(game_id)
        logger.info(f"Launching {display_name} via Legendary...")

        try:
            legendary_bin = Path(self.legendary_path)
            command = [str(legendary_bin), "launch", str(game_id)]
            leg_env = self._legendary_env()
            proc_env = {**os.environ, **leg_env} if leg_env else None
            subprocess.Popen(command, cwd=str(legendary_bin.parent), env=proc_env, **get_windows_no_window_kwargs())
            return True
        except Exception as e:
            logger.error(f"Failed to launch {display_name} via Legendary: {e}")
            return False

    def run_legendary_command(self, extra_args: list[str] | None = None) -> bool:
        """Run an arbitrary Legendary CLI command, ensuring authorization."""
        if not self._ensure_authorized():
            return False

        if not self.legendary_path:
            logger.error("Legendary CLI path is not configured.")
            return False

        logger.info("Running Legendary command...")
        legendary_bin = Path(self.legendary_path)
        command = [str(legendary_bin)]
        for arg in extra_args or []:
            command.extend(split_cli_args(arg))

        result = run_command(command, cwd=str(legendary_bin.parent), env=self._legendary_env(), stream_output=True)
        return bool(result["success"])

    def sync_egl(self, extra_args: list[str] | None = None) -> bool:
        """Run legendary egl-sync to import Epic Games Launcher manifests."""
        logger.info("Running EGL Sync...")
        command = ["egl-sync"]
        if extra_args:
            command.extend(extra_args)

        return self.run_legendary_command(command)

    # -- Game Management Hooks --

    def _run_legendary_cli(
        self,
        args: list[str],
        extra_args: list[str] | None,
        result: dict[str, Any],
        error_msg: str,
    ) -> bool:
        """Validate legendary_path, execute a Legendary CLI command, and set result['error'] on failure."""
        if not self.legendary_path:
            result["error"] = "Legendary CLI path is not configured."
            return False

        legendary_bin = Path(self.legendary_path)
        command = [str(legendary_bin), *args]
        if extra_args:
            command.extend(extra_args)

        cmd_result = run_command(command, cwd=str(legendary_bin.parent), env=self._legendary_env(), stream_output=True)
        if not cmd_result["success"]:
            result["error"] = error_msg
            return False
        return True

    def _on_do_install(
        self,
        game_id: str,
        catalog_game: dict[str, Any],
        target_root_dir: str,
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Install a game via Legendary CLI."""
        if not self._run_legendary_cli(
            ["install", str(game_id), "--base-path", str(target_root_dir), "--yes"],
            extra_args,
            result,
            f"Legendary install failed: {game_id}",
        ):
            return

        result["installed_info"] = self._scan_installed_games().get(str(game_id)) or {}

    def _on_do_import(
        self,
        game_id: str,
        game_dir: str,
        catalog_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Register an existing local Epic installation via Legendary import."""
        if not self._run_legendary_cli(
            ["import", str(game_id), str(game_dir), "--yes"],
            extra_args,
            result,
            f"Legendary import failed: {game_id}",
        ):
            return

        result["installed_info"] = self._scan_installed_games().get(str(game_id)) or {}

    def _on_do_verify(
        self,
        game_id: str,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Verify an Epic installation via Legendary CLI."""
        if not self._run_legendary_cli(
            ["verify", str(game_id), "--yes"],
            extra_args,
            result,
            f"Legendary verification failed: {game_id}",
        ):
            return

        result["installed_info"] = self._scan_installed_games().get(str(game_id)) or {}

    def _on_do_update(
        self,
        game_id: str,
        catalog_game: dict[str, Any],
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Update an Epic game via Legendary CLI."""
        if not self._run_legendary_cli(
            ["update", str(game_id), "--yes", "--skip-sdl"],
            extra_args,
            result,
            f"Legendary update failed: {game_id}",
        ):
            return

        result["installed_info"] = self._scan_installed_games().get(str(game_id)) or {}

    def _on_do_move(
        self,
        game_id: str,
        target_root_dir: str,
        target_game_dir: str,
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Notify Legendary of an Epic game move without performing the file move."""
        self._run_legendary_cli(
            ["move", str(game_id), str(target_root_dir), "--yes", "--skip-move"],
            extra_args,
            result,
            f"Legendary move failed: {game_id}",
        )

    def _on_do_remove(
        self,
        game_id: str,
        game_dir: str,
        delete_files: bool,
        result: dict[str, Any],
    ) -> None:
        """Uninstall an Epic game via Legendary, respecting delete_files."""
        args = ["uninstall", str(game_id), "--yes"]
        if not delete_files:
            args.append("--keep-files")
        if not self._run_legendary_cli(args, None, result, f"Legendary uninstall failed: {game_id}"):
            return

        result["files_handled"] = True

    def _get_launcher_uri(self, app_name: str) -> str:
        """Return the Epic launcher URI for launching an app by name."""
        return f"com.epicgames.launcher://apps/{app_name}?action=launch&silent=true"

    # -- Platform Hooks --

    def _on_get_manifest_game_extra_fields(
        self,
        game_id: str,
        overrides: dict[str, Any],
        manifest_game: dict[str, Any],
    ) -> None:
        """Store Epic identifiers in manifest extras."""
        cat_extras = (self.get_catalog_game(game_id) or {}).get("extras") or {}
        extras = dict(manifest_game.get("extras") or {})
        extras.setdefault("app_name", cat_extras.get("app_name", str(game_id)))
        extras.setdefault("namespace", cat_extras.get("namespace", ""))
        extras.setdefault("catalog_item_id", cat_extras.get("catalog_item_id", ""))
        manifest_game["extras"] = extras

    def _on_get_install_state_extra_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None,
        state: dict[str, Any],
    ) -> None:
        """Set application_path to the Epic launcher URI on install."""
        state.update(
            {
                "application_path": self._get_launcher_uri(game_id) if game_id else "",
                "application_arguments": "",
            }
        )
