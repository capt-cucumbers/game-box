import json
import logging
import ntpath
import re
import subprocess
import sys
import tomllib
import zlib
from pathlib import Path
from typing import Any

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.services.tool_runner import ToolRunner

logger = logging.getLogger(__name__)


class NonSteamUpdaterInterface:
    """Orchestrates non-Steam shortcut exports using the steam/non-steam-updater project."""

    def __init__(
        self,
        updater_dir: str | Path | None,
        steam3_id: str | None = None,
        check_steam_running: bool = True,
    ) -> None:
        self.updater_dir = updater_dir
        self.check_steam_running = check_steam_running
        self.steam3_id = steam3_id
        self.runner = ToolRunner(self.updater_dir, tool_name="Non-Steam updater")

        if not self.updater_dir:
            logger.warning("Non-Steam Updater directory is not configured.")
        elif not Path(self.updater_dir).exists():
            logger.warning(f"Non-Steam Updater directory does not exist: {self.updater_dir}")

    def is_steam_running(self) -> bool:
        """Checks if Steam is currently running."""
        if not self.check_steam_running:
            return False
        return self.runner.is_process_running("steam.exe")

    def _run_subprocess(
        self,
        subcommand_args: list[str],
        stdin_payload: str | None = None,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[str] | None:
        """Helper to run updater CLI commands via ToolRunner."""
        return self.runner.run(
            module_name="non_steam_game_updater.cli",
            subcommand_args=subcommand_args,
            stdin_payload=stdin_payload,
            capture_output=capture_output,
        )

    # -- UI/CLI Action Handlers --

    def add_nonsteam_app(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Manually adds the Non-Steam shortcut Additional App to the manifest."""
        if self.is_steam_running():
            logger.warning("Steam is currently running. Please close Steam before performing update modifications.")
            return False

        game = game_manager.get_manifest_game(game_id)
        if not game:
            logger.error(f"Game with ID {game_id} not found in manifest.")
            return False
        return self.handle_game_update(game_manager, game)

    def remove_nonsteam_app(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Manually removes the Non-Steam shortcut Additional App from the manifest and deletes it from Steam."""
        if self.is_steam_running():
            logger.warning("Steam is currently running. Please close Steam before performing update modifications.")
            return False

        success = self._remove_shortcut_from_steam(game_manager, game_id)
        if success:
            game_manager.remove_additional_app(game_id, "Play on Steam")
        return success

    def handle_game_update(self, game_manager: BaseGameManager, game_data: dict[str, Any]) -> bool:
        """Export a single game as a Steam shortcut, aborting when Steam is running."""
        if self.is_steam_running():
            logger.warning("Steam is currently running. Please close Steam before performing update modifications.")
            return False

        game_id = game_data["game_id"]
        manifest_game = game_manager.get_manifest_game(game_id) if game_id else None
        target_data = manifest_game or game_data
        gm_source_name = getattr(game_manager, "source_name", None)
        if isinstance(gm_source_name, str) and gm_source_name.strip() and not target_data.get("source_name"):
            target_data = {**target_data, "source_name": gm_source_name.strip()}

        logger.info(f"Triggering Steam update for {target_data.get('game_name', game_id)}...")
        success = self.execute_direct(target_data)
        if success:
            logger.info("Steam update succeeded")
            if game_id:
                self.update_game_non_steam_shortcut(game_manager, game_id)
        else:
            logger.error("Steam update failed")
        return success

    def handle_batch_update(self, game_manager: BaseGameManager) -> bool:
        """Reconcile removals and export all manifest games as Steam shortcuts."""
        if self.is_steam_running():
            logger.warning("Steam is currently running. Please close Steam before performing update modifications.")
            return False

        logger.info("Reconciling Steam shortcut removals...")
        self._reconcile_removals_from_steam(game_manager)

        platform_id = getattr(game_manager, "platform_id", "windows")
        source_id = getattr(game_manager, "source_id", "") or getattr(game_manager.config, "source_id", "")
        config_key = f"{platform_id}.{source_id}"

        logger.info(f"Triggering Steam batch update for config '{config_key}'...")
        success = self.execute_manifest(config_key=config_key)
        if success:
            logger.info("Steam batch update succeeded")
            self.update_manifest_non_steam_shortcuts(game_manager)
        else:
            logger.error("Steam batch update failed")
        return success

    def _remove_shortcut_from_steam(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Helper to remove shortcut from Steam's database only (no manifest updates)."""
        if self.is_steam_running():
            logger.warning("Steam is currently running. Cannot remove shortcut from Steam database.")
            return False

        game = game_manager.get_manifest_game(game_id)
        if not game:
            return False

        game_dir = game.get("game_dir")
        if not game_dir:
            return False

        try:
            args = ["remove", "--game-dir", game_dir]
            if self.steam3_id:
                args.extend(["--steam3-id", self.steam3_id])

            res = self._run_subprocess(args)
            if res is None or res.returncode != 0:
                logger.error("Failed to execute remove shortcut command via CLI.")
                return False

            logger.info(f"Removed shortcut for '{game.get('game_name')}' from Steam database.")
            return True
        except Exception as e:
            logger.error(f"Failed to remove Steam shortcut from database: {e}")
            return False

    def _reconcile_removals_from_steam(self, game_manager: BaseGameManager) -> bool:
        """Removes Steam shortcuts for uninstalled/disabled games and prunes cleared-dir source orphans."""
        manifest_games = game_manager.get_manifest_games()
        removals: list[str] = []
        active_keep_dirs: list[str] = []
        for game in manifest_games:
            is_installed = game.get("is_installed", False)
            game_dir = game.get("game_dir")
            addl_apps = game.get("addl_apps") or []
            has_shortcut = any(app.get("app_name") == "Play on Steam" for app in addl_apps)

            if game_dir and is_installed and has_shortcut:
                active_keep_dirs.append(game_dir)
            elif game_dir:
                removals.append(game_dir)

        gm_source_name = getattr(game_manager, "source_name", None)
        prune_source = gm_source_name.strip() if isinstance(gm_source_name, str) and gm_source_name.strip() else None
        if not removals and not prune_source:
            return True

        commands: list[tuple[list[str], list[str], str]] = []
        if removals:
            commands.append((["remove", "--batch"], removals, f"batch removal for {len(removals)} directories"))
        if prune_source:
            commands.append(
                (
                    ["remove", "--prune-source", prune_source, "--batch"],
                    active_keep_dirs,
                    f"source prune for '{prune_source}'",
                )
            )

        try:
            for base_args, dir_list, desc in commands:
                args = [*base_args, "--steam3-id", self.steam3_id] if self.steam3_id else list(base_args)
                res = self._run_subprocess(args, stdin_payload=json.dumps(dir_list))
                if res is None or res.returncode != 0:
                    logger.error(f"Failed to execute {desc} via CLI.")
                    return False

            logger.info(
                f"Reconciled Steam shortcuts ({len(removals)} removals, {len(active_keep_dirs)} kept for prune)."
            )
            return True
        except Exception as e:
            logger.error(f"Failed to reconcile Steam shortcut removals: {e}")
            return False

    # -- Syncing Manifest addl_apps --

    def _get_epic_manifests_dir(self) -> Path:
        """Resolve the Epic Games Launcher manifests directory from updater config or defaults."""
        default_data_dir = r"C:\ProgramData\Epic"
        if self.updater_dir:
            config_path = Path(self.updater_dir) / "config.toml"
            if config_path.exists():
                try:
                    with config_path.open("rb") as f:
                        cfg = tomllib.load(f)
                    defaults = cfg.get("defaults", {}) if isinstance(cfg.get("defaults"), dict) else {}
                    explicit_dir = defaults.get("epic_launcher_manifests_dir")
                    if explicit_dir:
                        return Path(str(explicit_dir))
                    epic_data_dir = defaults.get("epic_data_dir")
                    if epic_data_dir:
                        return Path(str(epic_data_dir)) / "EpicGamesLauncher" / "Data" / "Manifests"
                except Exception as e:
                    logger.warning(f"Failed to read Epic manifests config from {config_path}: {e}")
        return Path(default_data_dir) / "EpicGamesLauncher" / "Data" / "Manifests"

    def _resolve_epic_launcher_paths(self, app_path: str, game_dir: str) -> tuple[str, str]:
        """Resolve InstallLocation and LaunchExecutable from Epic .item manifests when available."""
        match = re.search(r"apps/([a-fA-F0-9]+)\?", app_path)
        if not match:
            return game_dir, app_path

        app_name = match.group(1).lower()
        manifests_dir = self._get_epic_manifests_dir()
        if not manifests_dir.exists():
            return game_dir, app_path

        for item_path in sorted(manifests_dir.glob("*.item")):
            try:
                with item_path.open("r", encoding="utf-8") as f:
                    manifest_data = json.load(f)
                if str(manifest_data.get("AppName") or "").lower() == app_name:
                    install_dir = manifest_data.get("InstallLocation")
                    launch_exe = manifest_data.get("LaunchExecutable")
                    if install_dir and launch_exe:
                        return str(install_dir), str(launch_exe)
            except Exception as e:
                logger.warning(f"Failed reading Epic manifest {item_path}: {e}")
        return game_dir, app_path

    @staticmethod
    def _is_unc_path(path_str: str) -> bool:
        """Return True if path_str is a Windows or forward-slashed UNC share path."""
        return len(path_str) > 2 and path_str[:2] in ("\\\\", "//") and path_str[2] not in ("/", "\\")

    @classmethod
    def _is_windows_path(cls, path_str: str) -> bool:
        """Return True if path_str uses Windows drive or UNC path semantics."""
        if not path_str or "://" in path_str:
            return False
        is_drive = len(path_str) >= 2 and path_str[0].isalpha() and path_str[1] == ":"
        return sys.platform == "win32" or "\\" in path_str or is_drive or cls._is_unc_path(path_str)

    @classmethod
    def _normalize_path(cls, path_str: str) -> str:
        """Normalize path separators while preserving Windows drive and UNC backslashes."""
        cleaned = path_str.strip()
        if not cleaned or "://" in cleaned:
            return cleaned
        if cls._is_windows_path(cleaned):
            return ntpath.normpath(cleaned.replace("/", "\\"))
        return str(Path(cleaned))

    @classmethod
    def _join_path(cls, base_dir: str, rel_path: str) -> str:
        """Join a relative launch or media path to base_dir consistently across Windows and POSIX hosts."""
        base_str = str(base_dir).strip()
        rel_str = str(rel_path).strip()
        if cls._is_unc_path(base_str) or (sys.platform != "win32" and cls._is_windows_path(base_str)):
            return ntpath.normpath(ntpath.join(base_str.replace("/", "\\"), rel_str.replace("/", "\\")))
        return str(Path(base_str, rel_str).resolve())

    def _resolve_launch_paths(self, app_path: str | None, game_dir: str) -> tuple[str, str]:
        """Resolve Epic launcher URIs and relative executables identically to non-steam-game-updater."""
        resolved_dir = str(game_dir or "")
        resolved_app = str(app_path or "")

        if resolved_app and "com.epicgames.launcher://" in resolved_app:
            resolved_dir, resolved_app = self._resolve_epic_launcher_paths(resolved_app, resolved_dir)

        if not resolved_app:
            return resolved_dir, ""

        if (
            Path(resolved_app).is_absolute()
            or ":" in resolved_app
            or "://" in resolved_app
            or resolved_app.startswith("\\\\")
            or not resolved_dir
        ):
            return resolved_dir, resolved_app

        return resolved_dir, self._join_path(resolved_dir, resolved_app)

    def _resolve_application_path(self, game_data: dict[str, Any]) -> str:
        """Resolves application_path to absolute, matching the logic used in execute_direct."""
        game_dir = str(game_data.get("game_dir") or "")
        app_path = str(game_data.get("application_path") or "")
        _, resolved_app = self._resolve_launch_paths(app_path, game_dir)
        return resolved_app

    def _calc_steam_play_action(self, application_path: str, game_name: str) -> str:
        """
        Compute the deterministic Steam play action URI for a non-Steam shortcut.
        Mirrors the formula in NonSteamGameManager._calc_non_steam_appid (which hashes
        the quoted exe path + game name) so the pre-computed URI matches the shortcut.
        """
        clean_path = str(application_path).strip().strip('"')
        quoted_path = f'"{clean_path}"' if clean_path else ""
        key = (quoted_path + game_name).encode("utf-8")
        crc_value = zlib.crc32(key) & 0xFFFFFFFF
        unsigned_app_id = crc_value | 0x80000000
        app_id_64 = (unsigned_app_id << 32) | 0x02000000
        return f"steam://rungameid/{app_id_64}"

    def update_game_non_steam_shortcut(self, game_manager: BaseGameManager, game_id: str) -> None:
        """
        Synchronize the 'Play on Steam' addl_app for a single game in the manifest.
        The URI is computed deterministically from manifest data — no VDF read required.
        """
        game = game_manager.get_manifest_game(game_id)
        if not game:
            return

        is_installed = game.get("is_installed", False)
        raw_game_dir = game.get("game_dir")
        game_name = game.get("game_name")
        resolved_game_dir, application_path = self._resolve_launch_paths(
            game.get("application_path"), str(raw_game_dir or "")
        )
        game_dir = resolved_game_dir or raw_game_dir

        if is_installed and game_dir and application_path and game_name:
            play_action = self._calc_steam_play_action(application_path, game_name)
            expected_app = {
                "app_name": "Play on Steam",
                "app_path": play_action,
                "app_arguments": "",
                "auto_run_after": False,
            }
            game_manager.register_additional_app(game_id, expected_app)
        else:
            game_manager.remove_additional_app(game_id, "Play on Steam")

    def update_manifest_non_steam_shortcuts(self, game_manager: BaseGameManager) -> None:
        """
        Synchronize the 'Play on Steam' addl_app for all games in the manifest.
        The URI is computed deterministically from manifest data — no VDF read required.
        """
        for game_id in game_manager.get_manifest_game_ids():
            self.update_game_non_steam_shortcut(game_manager, game_id)

    # -- CLI Execution Subprocesses --

    def execute_direct(self, game_data: dict[str, Any]) -> bool:
        """Executes the CLI tool in Direct Mode, sending the game data JSON over stdin."""
        # Build direct mode inputs payload
        raw_game_dir = game_data.get("game_dir")
        app_path = game_data.get("application_path", "")
        resolved_game_dir, resolved_exe = self._resolve_launch_paths(app_path, str(raw_game_dir or ""))
        game_dir = resolved_game_dir or raw_game_dir

        icon_path = ""
        logo_path = ""
        cover_path = ""
        background_path = ""

        media = game_data.get("media", {})
        media_dir = None
        if isinstance(media, dict):
            media_dir = media.get("media_dir")
        if not media_dir:
            meta = game_data.get("metadata", {})
            if isinstance(meta, dict):
                media_dir = meta.get("metadata_dir")

        def _resolve_img(rel: str | None) -> str:
            if not rel:
                return ""
            rel_str = str(rel).strip()
            if not rel_str:
                return ""
            if "://" in rel_str:
                return rel_str
            if Path(rel_str).is_absolute() or ntpath.isabs(rel_str):
                return self._normalize_path(rel_str)
            for base_dir in (media_dir, game_dir):
                if not base_dir:
                    continue
                if not (sys.platform != "win32" and self._is_windows_path(str(base_dir))):
                    candidate = Path(str(base_dir), rel_str)
                    if candidate.exists():
                        return self._normalize_path(str(candidate.resolve()))
            for base_dir in (media_dir, game_dir):
                if base_dir:
                    return self._join_path(str(base_dir), rel_str)
            return ""

        if isinstance(media, dict):
            image_paths = media.get("image_paths", {})
            if isinstance(image_paths, dict):
                icon_path = _resolve_img(image_paths.get("icon"))
                logo_path = _resolve_img(image_paths.get("logo"))
                cover_path = _resolve_img(image_paths.get("cover"))
                if image_paths.get("hero"):
                    background_path = _resolve_img(image_paths.get("hero"))
                elif image_paths.get("background"):
                    background_path = _resolve_img(image_paths.get("background"))

        platform_id = str(game_data.get("platform_id") or "")
        platform_name = str(game_data.get("platform_name") or "")
        source_id = str(game_data.get("source_id") or "")
        source_name = str(game_data.get("source_name") or "Local")
        input_payload = {
            "game_id": str(game_data.get("game_id") or ""),
            "platform_id": platform_id,
            "platform_name": platform_name,
            "source_id": source_id,
            "source_name": source_name,
            "game_name": game_data.get("game_name"),
            "game_dir": game_dir,
            "logo_image_path": logo_path,
            "cover_image_path": cover_path,
            "background_image_path": background_path,
            "icon_path": icon_path,
            "application_path": resolved_exe,
            "application_arguments": game_data.get("application_arguments", ""),
        }

        cmd = ["direct"]
        if self.steam3_id:
            cmd.extend(["--steam3-id", self.steam3_id])

        try:
            json_input = json.dumps(input_payload)
            result = self._run_subprocess(cmd, stdin_payload=json_input, capture_output=True)
            if result is None:
                return False
            if result.stdout:
                for line in result.stdout.splitlines():
                    logger.info(f"  [Steam Update] {line}")
            if result.stderr:
                for line in result.stderr.splitlines():
                    logger.error(f"  [Steam Update Error] {line}")
            return result.returncode == 0
        except Exception as e:
            logger.error(f"Failed to execute direct non-Steam shortcut update: {e}")
            return False

    def execute_manifest(self, config_key: str) -> bool:
        """Executes the CLI tool in Manifest Mode for a batch config key."""
        cmd = [
            "manifest",
            "--manifest-id",
            config_key,
        ]
        if self.steam3_id:
            cmd.extend(["--steam3-id", self.steam3_id])

        try:
            result = self._run_subprocess(cmd, capture_output=True)
            if result is None:
                return False
            if result.stdout:
                for line in result.stdout.splitlines():
                    logger.info(f"  [Steam Update] {line}")
            if result.stderr:
                for line in result.stderr.splitlines():
                    logger.error(f"  [Steam Update Error] {line}")
            return result.returncode == 0
        except Exception as e:
            logger.error(f"Failed to execute batch non-Steam shortcut update: {e}")
            return False
