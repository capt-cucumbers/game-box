import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame, _as_opt_nonneg_int
from game_box.core.utils import get_windows_no_window_kwargs, read_json, run_command, sanitize_filename, split_cli_args
from game_box.sources.amazon.auth import NileAuth
from game_box.sources.amazon.config import AmazonConfig
from game_box.sources.amazon.helpers import get_launcher_rel_path

logger = logging.getLogger(__name__)


class AmazonGameManager(BaseGameManager):
    """Manages Amazon Games library and installations using nile."""

    def __init__(self, config: AmazonConfig) -> None:
        super().__init__(config)

    def _configure(self, config: Any) -> None:
        """Initialize Nile paths, authentication, and manager hooks."""
        self.nile_path = getattr(config, "nile_path", None)
        nile_config_dir = getattr(config, "nile_config_dir", None)
        self.nile_config_dir: Path | str | None = nile_config_dir
        self.nile_assets_path: Path | None = (
            Path(nile_config_dir) / "nile" / "library.json" if nile_config_dir else None
        )
        self.nile_installed_path: Path | None = (
            Path(nile_config_dir) / "nile" / "installed.json" if nile_config_dir else None
        )

        self.auth = NileAuth(
            nile_path=self.nile_path,
            nile_config_dir=nile_config_dir,
        )

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)
        self.register_hook("do_move", self._on_do_move)
        self.register_hook("do_remove", self._on_do_remove)

        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)

    # -- Data Management Helpers --

    def _nile_env(self) -> dict[str, str] | None:
        """Return isolated environment overrides for Nile CLI subprocesses."""
        if getattr(self, "nile_config_dir", None):
            return {"NILE_CONFIG_PATH": str(self.nile_config_dir)}
        return None

    def _ensure_authorized(self) -> bool:
        """Return True if authorized, or attempt a token refresh first."""
        return bool(self.auth.is_authorized() or self.auth.refresh())

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame]:
        """Sync the Nile library and parse assets into canonical catalog entries."""
        if not self._ensure_authorized():
            logger.warning("Auth failure; skipping catalog build.")
            return {}

        logger.info("Building Amazon Games catalog...")

        raw_assets = self._fetch_raw_library_data()
        if not raw_assets:
            return {}

        return self._parse_library_data(raw_assets)  # type: ignore[return-value]

    def _fetch_raw_library_data(self) -> list[Any]:
        """Sync and read raw asset list from Nile."""
        try:
            if not self.nile_path:
                logger.error("nile_path is not configured.")
                return []
            command = [str(self.nile_path), "library", "sync"]
            cmd_result = run_command(
                command,
                cwd=str(Path(self.nile_path).parent),
                env=self._nile_env(),
                timeout=120,
            )
            if not cmd_result.get("success"):
                logger.error(f"Nile library sync failed (exit {cmd_result.get('returncode', -1)}).")
                return []

            if not self.nile_assets_path or not Path(self.nile_assets_path).exists():
                logger.error(f"Nile assets file not found: {self.nile_assets_path}")
                return []

            return read_json(self.nile_assets_path, default=[])
        except Exception as e:
            logger.error(f"Failed to fetch Nile asset data: {e}")
            return []

    def _parse_library_data(self, assets: list[Any]) -> dict[str, Any]:
        """Parse raw Nile assets into canonical CatalogGame entries."""
        catalog_data: dict[str, Any] = {}
        for game in assets:
            product = game.get("product", {})
            game_id = str(product.get("id", ""))
            if not game_id:
                continue

            title = product.get("title") or "Unknown"
            folder_name = sanitize_filename(title)

            catalog_data[game_id] = {
                "game_id": game_id,
                "source_id": self.source_id,
                "game_name": title,
                "game_folder": folder_name,
                "hints": {"amazon": game_id},
            }

        return catalog_data

    def _scan_installed_games(self) -> dict[str, Any]:
        """Read installed game info from Nile's installed.json file."""
        logger.info("Scanning for installed Amazon Games...")

        if not self.nile_installed_path or not Path(self.nile_installed_path).exists():
            return {}

        nile_installed = read_json(self.nile_installed_path) or []
        installed_data: dict[str, Any] = {}

        for game in nile_installed:
            game_id = str(game.get("id", ""))
            if not game_id:
                continue

            path = game.get("path", "")
            info: dict[str, Any] = {
                "game_id": game_id,
                "game_version": game.get("version") or "",
                "game_dir": path,
                "game_folder": Path(path).name if path else "",
            }
            install_size = _as_opt_nonneg_int(game.get("size") or game.get("install_size"))
            if install_size is not None:
                info["install_size_bytes"] = install_size
            installed_data[game_id] = info

        return installed_data

    # -- Game Management Methods --

    def launch_game(self, game_id: str, **kwargs: Any) -> bool:
        """Launch the game using Nile CLI."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        if not self.nile_path:
            logger.error("Nile CLI path is not configured.")
            return False

        display_name = self._get_display_name(game_id)
        logger.info(f"Launching {display_name} via Nile...")

        try:
            nile_bin = Path(self.nile_path)
            command = [str(nile_bin), "launch", str(game_id)]
            nile_env = self._nile_env()
            proc_env = {**os.environ, **nile_env} if nile_env else None
            subprocess.Popen(command, cwd=str(nile_bin.parent), env=proc_env, **get_windows_no_window_kwargs())
            return True
        except Exception as e:
            logger.error(f"Failed to launch {display_name} via Nile: {e}")
            return False

    def run_nile_command(self, extra_args: list[str] | None = None) -> bool:
        """Run an arbitrary Nile CLI command, ensuring authorization."""
        if not self._ensure_authorized():
            return False

        if not self.nile_path:
            logger.error("Nile CLI path is not configured.")
            return False

        logger.info("Running Nile command...")
        nile_bin = Path(self.nile_path)
        command = [str(nile_bin)]
        for arg in extra_args or []:
            command.extend(split_cli_args(arg))

        result = run_command(command, cwd=str(nile_bin.parent), env=self._nile_env(), stream_output=True)
        return bool(result["success"])

    # -- Game Management Hooks --

    def _run_nile_cli(
        self,
        args: list[str],
        extra_args: list[str] | None,
        result: dict[str, Any],
        error_msg: str,
    ) -> bool:
        """Validate nile_path, execute a Nile CLI command, and set result['error'] on failure."""
        if not self.nile_path:
            result["error"] = "Nile CLI path is not configured."
            return False

        nile_bin = Path(self.nile_path)
        command = [str(nile_bin), *args]
        if extra_args:
            command.extend(extra_args)

        cmd_result = run_command(command, cwd=str(nile_bin.parent), env=self._nile_env(), stream_output=True)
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
        """Install a game via Nile CLI."""
        if not self._run_nile_cli(
            ["install", str(game_id), "--base-path", str(target_root_dir)],
            extra_args,
            result,
            f"Nile install failed: {game_id}",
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
        """Register an existing local Amazon installation via Nile import."""
        if not self._run_nile_cli(
            ["import", str(game_id), str(game_dir)],
            extra_args,
            result,
            f"Nile import failed: {game_id}",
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
        """Verify an Amazon installation via Nile CLI."""
        if not self._run_nile_cli(
            ["verify", str(game_id)],
            extra_args,
            result,
            f"Nile verification failed: {game_id}",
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
        """Update an Amazon game via Nile CLI."""
        if not self._run_nile_cli(
            ["update", str(game_id)],
            extra_args,
            result,
            f"Nile update failed: {game_id}",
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
        """Notify Nile of an Amazon game move without performing the file move."""
        self._run_nile_cli(
            ["move", str(game_id), target_root_dir, "--skip-move"],
            extra_args,
            result,
            f"Nile move notification failed: {game_id}",
        )

    def _on_do_remove(
        self,
        game_id: str,
        game_dir: str,
        delete_files: bool,
        result: dict[str, Any],
    ) -> None:
        """Uninstall an Amazon game via Nile CLI."""
        if not self._run_nile_cli(
            ["uninstall", str(game_id)],
            None,
            result,
            f"Nile uninstall failed: {game_id}",
        ):
            return

        result["files_handled"] = True

    # -- Platform Hooks --

    def _on_get_install_state_extra_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None,
        state: dict[str, Any],
    ) -> None:
        """Resolve the launcher executable path from fuel.json or fallback scan on install."""
        game_dir = (updates or {}).get("game_dir")
        launcher_rel_path = get_launcher_rel_path(game_dir) or self.detect_launcher_rel_path(game_dir) or ""
        state.update({"application_path": launcher_rel_path, "application_arguments": ""})
