import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import game_box.core.base.config as base_config
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.services.tool_runner import ToolRunner

logger = logging.getLogger(__name__)


class BackupHandlerInterface:
    """Orchestrates backup/restore commands and synchronization of backup addl_apps in the manifest."""

    def __init__(
        self,
        backup_handler_dir: str | Path | None,
        profiles: dict[str, Any] | None,
        base_dir: Path | None = None,
    ) -> None:
        self.backup_handler_dir = backup_handler_dir
        self.profiles = profiles or {}
        self.base_dir = Path(base_dir or base_config.BASE_DIR)
        self.runner = ToolRunner(self.backup_handler_dir, tool_name="Backup-handler")

    @staticmethod
    def _resolve_source_id(game_manager: BaseGameManager) -> str:
        """Return the canonical instance source_id name for game_manager."""
        return str(getattr(game_manager, "source_id", "") or getattr(game_manager.config, "source_id", ""))

    def _get_profile_key(self, game_manager: BaseGameManager, game_id: str) -> str:
        """Return the profile key used to look up a game's backup profile."""
        source_id = self._resolve_source_id(game_manager)
        return f"{source_id}.{game_id}"

    def _run_subprocess(
        self,
        subcommand_args: list[str],
        stdin_payload: str | None = None,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[str] | None:
        """Helper to run backup-handler CLI commands via ToolRunner."""
        return self.runner.run(
            module_name="backup_handler.cli",
            subcommand_args=subcommand_args,
            stdin_payload=stdin_payload,
            capture_output=capture_output,
        )

    # -- Action Handlers --

    @staticmethod
    def _iter_profile_configs(profile_cfg: dict[str, Any] | list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Normalize a profile entry (single dict or list of target dicts) into a config list."""
        if isinstance(profile_cfg, list):
            return [cfg for cfg in profile_cfg if isinstance(cfg, dict)]
        if isinstance(profile_cfg, dict):
            return [profile_cfg]
        return []

    def _run_profile_action(self, game_manager: BaseGameManager, game_id: str, mode: str) -> bool:
        """Execute backup or restore across all configured save targets for a game."""
        profile_key = self._get_profile_key(game_manager, game_id)
        profile_cfg = self.profiles.get(profile_key)
        configs = self._iter_profile_configs(profile_cfg) if profile_cfg else []
        if not configs:
            logger.error(f"No backup profile configured for key '{profile_key}'")
            return False

        logger.info(f"Triggering {mode} for '{profile_key}'...")
        results = [self.execute_direct(cfg, mode=mode) for cfg in configs]
        return all(results)

    def backup_game_saves(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Triggers backup for a single game using direct mode."""
        return self._run_profile_action(game_manager, game_id, mode="backup")

    def restore_game_saves(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Triggers restore for a single game using direct mode."""
        return self._run_profile_action(game_manager, game_id, mode="restore")

    # -- Tool Runners --

    def execute_direct(self, profile_cfg: dict[str, Any], mode: str = "backup") -> bool:
        """Executes backup-handler CLI in direct mode, sending profile configuration over stdin."""
        cmd = ["direct", "-m", mode]

        try:
            payload = {k: v for k, v in profile_cfg.items() if k != "game_name"}
            json_payload = json.dumps(payload)
            result = self._run_subprocess(cmd, stdin_payload=json_payload, capture_output=True)
            if result is None:
                return False
            if result.stdout:
                for line in result.stdout.splitlines():
                    logger.info(f"  [Backup Update] {line}")
            if result.stderr:
                for line in result.stderr.splitlines():
                    logger.error(f"  [Backup Update Error] {line}")
            return result.returncode == 0
        except Exception as e:
            logger.error(f"Failed to execute backup-handler direct command: {e}")
            return False

    # -- Syncing Manifest addl_apps --

    def update_game_backup_app(self, game_manager: BaseGameManager, game_id: str) -> None:
        """Checks and updates the Backup Saves additional app in the manifest for a single game."""
        game = game_manager.get_manifest_game(game_id)
        if not game:
            return

        profile_key = self._get_profile_key(game_manager, game_id)
        source_id = self._resolve_source_id(game_manager)
        is_installed = game.get("is_installed", False)

        if profile_key in self.profiles and is_installed:
            gm_run_bat = str(self.base_dir / "run.bat")
            expected_app = {
                "app_name": "Backup Saves",
                "app_path": gm_run_bat,
                "app_arguments": f"--source-id {source_id} backuphandler --game-id {game_id} --backup",
                "auto_run_after": True,
            }
            game_manager.register_additional_app(game_id, expected_app)
        else:
            game_manager.remove_additional_app(game_id, "Backup Saves")

    def add_backup_app(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Manually adds the Backup Saves additional app to the manifest for a game."""
        source_id = self._resolve_source_id(game_manager)
        expected_app = {
            "app_name": "Backup Saves",
            "app_path": str(self.base_dir / "run.bat"),
            "app_arguments": f"--source-id {source_id} backuphandler --game-id {game_id} --backup",
            "auto_run_after": True,
        }
        return game_manager.register_additional_app(game_id, expected_app)

    def remove_backup_app(self, game_manager: BaseGameManager, game_id: str) -> bool:
        """Manually removes the Backup Saves additional app from the manifest for a game."""
        return game_manager.remove_additional_app(game_id, "Backup Saves")

    def update_manifest_backup_apps(self, game_manager: BaseGameManager) -> None:
        """Loops through all games in the manifest and updates their Backup Saves additional apps."""
        for game_id in game_manager.get_manifest_game_ids():
            self.update_game_backup_app(game_manager, game_id)
