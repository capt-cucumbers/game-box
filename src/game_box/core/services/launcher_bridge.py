import argparse
import ctypes
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

import game_box.core.base.config as base_config
from game_box.core.base.modules.global_module import (
    BaseGlobalModule,
    execute_global_source_batch,
    find_global_game_targets,
    resolve_global_sources,
)
from game_box.core.services.tool_runner import ToolRunner
from game_box.core.utils import read_toml

logger = logging.getLogger(__name__)

DEFAULT_AUTO_START_TIMEOUT: float = 45.0
DEFAULT_AUTO_START_POLL_INTERVAL: float = 0.5


class BridgeError(RuntimeError):
    """Base error raised when communicating with a launcher sync plugin bridge."""


class BridgeUnavailableError(BridgeError):
    """Raised when the launcher sync bridge cannot be reached."""


def _safe_nonneg_int(val: Any) -> int:
    """Coerce a bridge counter value into a non-negative integer safely."""
    if val is None or isinstance(val, bool) or val == "":
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def resolve_sync_flags(import_game: bool, update_media: bool) -> tuple[bool, bool]:
    """Resolve launcher sync_games / sync_media booleans matching updater CLI defaults."""
    if not import_game and not update_media:
        return True, True
    return bool(import_game), bool(update_media)


@dataclass(frozen=True)
class BridgeSyncResult:
    """Normalized sync result payload returned by a launcher sync plugin bridge."""

    status: str
    processed: int
    added: int
    updated: int
    skipped: int
    logs: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Any) -> "BridgeSyncResult":
        """Build a BridgeSyncResult from raw JSON dictionary data."""
        if not isinstance(data, dict):
            return cls(status="ok", processed=0, added=0, updated=0, skipped=0)

        raw_logs = data.get("logs")
        logs = tuple(str(item) for item in raw_logs) if isinstance(raw_logs, list) else ()
        raw_errors = data.get("errors")
        errors = tuple(str(item) for item in raw_errors) if isinstance(raw_errors, list) else ()
        return cls(
            status=str(data.get("status") or "ok"),
            processed=_safe_nonneg_int(data.get("processed")),
            added=_safe_nonneg_int(data.get("added")),
            updated=_safe_nonneg_int(data.get("updated")),
            skipped=_safe_nonneg_int(data.get("skipped")),
            logs=logs,
            errors=errors,
        )


def log_bridge_result(prefix: str, result: BridgeSyncResult, target_logger: logging.Logger | None = None) -> bool:
    """Emit bridge logs and errors cleanly and return True when the bridge reported success."""
    log = target_logger or logger
    for line in result.logs:
        log.info(f"  [{prefix}] {line}")
    for err in result.errors:
        log.error(f"  [{prefix} Error] {err}")
    return result.status.lower() == "ok" and not result.errors


def populate_bridge_payload(
    game_data: dict[str, Any],
    *,
    platform_id: str | None = None,
    platform_name: str | None = None,
    source_id: str | None = None,
    source_name: str | None = None,
) -> dict[str, Any]:
    """Return a shallow copy of game_data with fallback platform and source metadata populated."""
    payload = dict(game_data)
    if not payload.get("platform_id") and platform_id:
        payload["platform_id"] = platform_id
    if not payload.get("platform_name") and platform_name:
        payload["platform_name"] = platform_name
    if not payload.get("source_id") and source_id:
        payload["source_id"] = source_id
    if not payload.get("source_name") and source_name:
        payload["source_name"] = source_name
    return payload


def _extract_error_detail(response: requests.Response) -> str:
    """Extract a human-readable error message from a failed HTTP response."""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get("error") or payload.get("detail")
            if detail:
                return str(detail)
    except ValueError:
        pass
    text = response.text.strip()
    return text or f"HTTP {response.status_code}"


class LauncherBridgeClient:
    """Reusable localhost HTTP client for launcher sync plugin bridges (LaunchBox, Playnite)."""

    def __init__(
        self,
        base_url: str | None,
        *,
        launcher_name: str = "Launcher",
        token: str = "",
        health_timeout: float = 1.0,
        sync_timeout: float = 300.0,
    ) -> None:
        self.base_url: str = str(base_url or "").strip().rstrip("/")
        self.launcher_name: str = launcher_name
        self.token: str = str(token or "").strip()
        self.health_timeout: float = health_timeout
        self.sync_timeout: float = sync_timeout

    def is_configured(self) -> bool:
        """Return True when a non-empty bridge base URL is configured."""
        return bool(self.base_url)

    def _headers(self) -> dict[str, str]:
        """Build request headers including optional bearer/bridge token."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.token:
            headers["X-Bridge-Token"] = self.token
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def get_health(self) -> dict[str, Any] | None:
        """Query GET /health and return parsed JSON when reachable, else None."""
        if not self.is_configured():
            return None
        try:
            resp = requests.get(
                f"{self.base_url}/health",
                timeout=self.health_timeout,
            )
            if not resp.ok:
                return None
            payload = resp.json()
            return payload if isinstance(payload, dict) else {"status": "ok"}
        except (requests.RequestException, ValueError):
            return None

    def is_reachable(self) -> bool:
        """Return True if the launcher bridge responds healthy."""
        health = self.get_health()
        return health is not None and str(health.get("status", "")).lower() == "ok"

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST JSON to a bridge endpoint and parse the JSON object response."""
        if not self.is_configured():
            raise BridgeUnavailableError(f"{self.launcher_name} bridge URL is not configured.")

        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            resp = requests.post(
                url,
                json=payload,
                headers=self._headers(),
                timeout=self.sync_timeout,
            )
        except requests.RequestException as e:
            raise BridgeUnavailableError(
                f"Unable to communicate with {self.launcher_name} sync plugin at {self.base_url}: {e}"
            ) from e

        if not resp.ok:
            detail = _extract_error_detail(resp)
            raise BridgeError(f"{self.launcher_name} bridge returned HTTP {resp.status_code}: {detail}")

        try:
            data = resp.json()
        except ValueError as e:
            raise BridgeError(f"Invalid JSON response from {self.launcher_name} bridge: {e}") from e

        if not isinstance(data, dict):
            raise BridgeError(f"Unexpected response payload from {self.launcher_name} bridge.")
        return data

    def reload_config(self) -> dict[str, Any]:
        """Ask the launcher bridge to reload its manifest and bridge configuration."""
        return self._post_json("/reload-config", {})

    def sync_all(self, *, sync_games: bool = True, sync_media: bool = True) -> BridgeSyncResult:
        """Trigger a full sync of all configured manifests inside the running launcher."""
        data = self._post_json(
            "/sync/all",
            {"sync_games": sync_games, "sync_media": sync_media},
        )
        return BridgeSyncResult.from_dict(data)

    def sync_manifest(
        self,
        *,
        manifest_key: str | None = None,
        manifest_path: str | Path | None = None,
        entries: dict[str, Any] | list[dict[str, Any]] | None = None,
        game_id: str | None = None,
        source_id: str | None = None,
        source_name: str | None = None,
        sync_games: bool = True,
        sync_media: bool = True,
    ) -> BridgeSyncResult:
        """Trigger a manifest sync (optionally passing manifest entries over API) via the launcher bridge."""
        payload: dict[str, Any] = {
            "sync_games": sync_games,
            "sync_media": sync_media,
        }
        if manifest_key:
            payload["manifest_key"] = manifest_key
        if manifest_path:
            payload["manifest_path"] = str(manifest_path)
        if entries is not None:
            payload["entries"] = entries
        if game_id:
            payload["game_id"] = str(game_id)
        if source_id:
            payload["source_id"] = source_id
        if source_name:
            payload["source_name"] = source_name

        data = self._post_json("/sync/manifest", payload)
        return BridgeSyncResult.from_dict(data)

    def sync_direct(
        self,
        entry: dict[str, Any],
        *,
        manifest_key: str | None = None,
        source_name: str | None = None,
        sync_games: bool = True,
        sync_media: bool = True,
    ) -> BridgeSyncResult:
        """Push a single manifest game record directly via the launcher bridge."""
        payload: dict[str, Any] = {
            "entry": entry,
            "sync_games": sync_games,
            "sync_media": sync_media,
        }
        if manifest_key:
            payload["manifest_key"] = manifest_key
        if source_name:
            payload["source_name"] = source_name

        data = self._post_json("/sync/direct", payload)
        return BridgeSyncResult.from_dict(data)


def load_bridge_settings(
    section: str,
    *,
    default_bridge_url: str,
    check_running_key: str,
) -> dict[str, Any]:
    """Load and validate shared launcher bridge updater settings from modules.toml."""
    config_path = base_config.BASE_DIR / "modules.toml"
    if not config_path.exists():
        raise FileNotFoundError(f"Missing required '{config_path.name}'. Please run setup first.")

    data = read_toml(config_path)
    settings = data.get(section) or {}
    if isinstance(settings, dict) and settings:
        base_config.warn_unknown_keys(
            section,
            settings,
            {
                "enabled",
                "bridge_url",
                "bridge_token",
                "executable_path",
                "auto_start",
                "auto_start_timeout",
                check_running_key,
                "global_sources",
                "global_exclude_sources",
            },
        )
    else:
        settings = {}

    enabled = bool(settings.get("enabled", False))
    bridge_url = str(settings.get("bridge_url") or default_bridge_url).strip()
    bridge_token = str(settings.get("bridge_token") or "").strip()
    executable_path = str(settings.get("executable_path") or "").strip().strip('"')
    auto_start = bool(settings.get("auto_start", False))
    check_running = bool(settings.get(check_running_key, False))
    global_sources, global_exclude_sources = base_config.parse_source_filter_lists(settings, section=section)

    raw_timeout = settings.get("auto_start_timeout")
    if raw_timeout is None or raw_timeout == "":
        auto_start_timeout = DEFAULT_AUTO_START_TIMEOUT
    elif isinstance(raw_timeout, bool):
        raise ValueError(f"Invalid auto_start_timeout '{raw_timeout}' in {config_path}")
    else:
        try:
            auto_start_timeout = float(raw_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid auto_start_timeout '{raw_timeout}' in {config_path}") from exc
        if auto_start_timeout <= 0:
            raise ValueError(f"Invalid auto_start_timeout '{raw_timeout}' in {config_path} (must be > 0)")

    if enabled and auto_start and not executable_path:
        raise ValueError(f"Missing required setting 'executable_path' in {config_path} when auto_start is enabled")

    return {
        "enabled": enabled,
        "bridge_url": bridge_url,
        "bridge_token": bridge_token,
        "executable_path": executable_path,
        "auto_start": auto_start,
        "auto_start_timeout": auto_start_timeout,
        "check_running": check_running,
        "global_sources": global_sources,
        "global_exclude_sources": global_exclude_sources,
    }


class BaseBridgeUpdaterInterface:
    """Shared orchestration for front-end launcher sync plugin bridges (LaunchBox, Playnite)."""

    def __init__(
        self,
        platform_id: str,
        source_id: str,
        *,
        launcher_name: str,
        log_prefix: str,
        process_names: tuple[str, ...],
        bridge_url: str | None,
        bridge_token: str = "",
        executable_path: str | Path | None = None,
        auto_start: bool = False,
        check_running: bool = False,
        auto_start_timeout: float = DEFAULT_AUTO_START_TIMEOUT,
        poll_interval: float = DEFAULT_AUTO_START_POLL_INTERVAL,
        manifest_path: str | Path | None = None,
        platform_name: str | None = None,
        source_name: str | None = None,
    ) -> None:
        self.platform_id = platform_id
        self.platform_name = (
            str(platform_name).strip() if isinstance(platform_name, str) and platform_name.strip() else None
        )
        self.source_id = source_id
        self.launcher_name = launcher_name
        self.log_prefix = log_prefix
        self.process_names = process_names
        self.check_running = bool(check_running)
        self.executable_path = str(executable_path).strip().strip('"') if executable_path else ""
        self.auto_start = bool(auto_start)
        self.auto_start_timeout = float(auto_start_timeout)
        self.poll_interval = max(0.01, float(poll_interval))
        self.manifest_path = Path(manifest_path) if manifest_path else None
        self.source_name = str(source_name).strip() if isinstance(source_name, str) and source_name.strip() else None

        self.runner = ToolRunner(Path.cwd(), tool_name=f"{launcher_name} updater")
        self.bridge: LauncherBridgeClient | None = (
            LauncherBridgeClient(bridge_url, launcher_name=launcher_name, token=bridge_token) if bridge_url else None
        )

    def _is_process_present(self) -> bool:
        """Check whether the target launcher process is currently running."""
        return self.runner.is_process_running(list(self.process_names))

    def is_launcher_running(self) -> bool:
        """Check whether the target launcher process is running when process checks are enabled."""
        if not self.check_running:
            return False
        return self._is_process_present()

    @staticmethod
    def _is_windows_elevated() -> bool:
        """Return True when the current Windows process holds an elevated Administrator token."""
        if sys.platform != "win32":
            return False
        try:
            shell32 = getattr(ctypes, "windll", None)
            return bool(shell32 and shell32.shell32.IsUserAnAdmin())
        except Exception:
            return False

    @staticmethod
    def _windows_explorer_executable() -> str:
        """Resolve the standard Windows Explorer desktop shell executable path."""
        system_root = os.environ.get("SYSTEMROOT")
        if system_root:
            candidate = Path(system_root) / "explorer.exe"
            if candidate.is_file():
                return str(candidate)
        return "explorer.exe"

    def _launch_executable(self, exe: Path) -> bool:
        """Launch the configured launcher executable detached without inheriting admin elevation."""
        try:
            if sys.platform == "win32" and self._is_windows_elevated():
                # Delegate to the medium-integrity desktop shell so front-end launchers
                # (notably Playnite 11 with ShowElevatedRightsWarning) do not inherit elevation.
                subprocess.Popen(
                    [self._windows_explorer_executable(), str(exe)],
                    cwd=str(exe.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True

            if sys.platform == "win32" and exe.suffix.lower() == ".lnk" and hasattr(os, "startfile"):
                os.startfile(str(exe))  # type: ignore[attr-defined]
                return True

            popen_kwargs: dict[str, Any] = {"cwd": str(exe.parent)}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                )
            else:
                popen_kwargs["start_new_session"] = True

            subprocess.Popen(
                [str(exe)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **popen_kwargs,
            )
            return True
        except Exception as exc:
            logger.error(f"Failed to start {self.launcher_name} executable '{exe}': {exc}")
            return False

    def _wait_for_bridge_ready(self) -> LauncherBridgeClient | None:
        """Poll GET /health until the launcher sync bridge responds or auto_start_timeout expires."""
        if self.bridge is None:
            return None
        deadline = time.monotonic() + max(0.0, float(self.auto_start_timeout))
        while (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(self.poll_interval, remaining))
            if self.bridge.is_reachable():
                logger.info(f"{self.launcher_name} sync plugin bridge is ready at {self.bridge.base_url}.")
                return self.bridge
        logger.warning(
            f"Timed out after {self.auto_start_timeout:g}s waiting for "
            f"{self.launcher_name} sync plugin bridge at {self.bridge.base_url}."
        )
        return None

    def _ensure_bridge_ready(self) -> LauncherBridgeClient | None:
        """Verify bridge reachability, optionally launching the front-end when auto_start is enabled."""
        if self.bridge is None or not self.bridge.is_configured():
            logger.error(f"{self.launcher_name} bridge URL is not configured.")
            return None

        if self.bridge.is_reachable():
            return self.bridge

        if self.auto_start:
            if not self.executable_path:
                logger.error(f"{self.launcher_name} auto_start is enabled, but executable_path is not configured.")
                return None
            exe = Path(self.executable_path).expanduser()
            if not exe.is_file():
                logger.error(f"{self.launcher_name} executable does not exist: {exe}")
                return None

            if self._is_process_present():
                logger.info(
                    f"{self.launcher_name} is already running; waiting for sync plugin bridge at "
                    f"{self.bridge.base_url}..."
                )
            else:
                logger.info(
                    f"Starting {self.launcher_name} from {exe} and waiting for sync plugin bridge at "
                    f"{self.bridge.base_url}..."
                )
                if not self._launch_executable(exe):
                    return None
            return self._wait_for_bridge_ready()

        if self.check_running and not self._is_process_present():
            logger.warning(
                f"{self.launcher_name} does not appear to be running. Please start {self.launcher_name} "
                "with GameBox Sync Plugin installed before syncing."
            )
        else:
            logger.warning(
                f"Unable to communicate with {self.launcher_name} at {self.bridge.base_url}. "
                f"Please ensure {self.launcher_name} is open with GameBox Sync Plugin enabled."
            )
        return None

    def _log_bridge_result(self, result: BridgeSyncResult) -> bool:
        """Emit bridge logs and errors cleanly to the module logger."""
        return log_bridge_result(self.log_prefix, result, logger)

    def handle_game_update(self, game_manager: Any, game_data: dict[str, Any]) -> bool:
        """Push a single game record to the launcher over its live plugin bridge."""
        game_id = game_data["game_id"]
        manifest_game = game_manager.get_manifest_game(game_id) if game_id else None
        target_data = manifest_game or game_data
        gm_source_name = getattr(game_manager, "source_name", None) or self.source_name
        if isinstance(gm_source_name, str) and gm_source_name.strip() and not target_data.get("source_name"):
            target_data = {**target_data, "source_name": gm_source_name.strip()}

        logger.info(f"Triggering {self.launcher_name} update for {target_data.get('game_name', game_id)}...")
        success = self.execute_direct(
            target_data,
            import_game=True,
            update_media=True,
        )
        if success:
            logger.info(f"{self.launcher_name} operation succeeded")
        else:
            logger.error(f"{self.launcher_name} operation failed")
        return success

    def handle_batch_update(
        self,
        game_manager: Any,
        *,
        import_game: bool = True,
        update_media: bool = True,
    ) -> bool:
        """Push the source's manifest entries to the launcher over its live plugin bridge."""
        gm_manifest_path = getattr(game_manager, "manifest_path", None)
        if isinstance(gm_manifest_path, (str, Path)) and str(gm_manifest_path):
            self.manifest_path = Path(gm_manifest_path)
        gm_platform_id = getattr(game_manager, "platform_id", None)
        if isinstance(gm_platform_id, str) and gm_platform_id.strip():
            self.platform_id = gm_platform_id.strip()
        gm_platform_name = getattr(game_manager, "platform_name", None)
        if isinstance(gm_platform_name, str) and gm_platform_name.strip():
            self.platform_name = gm_platform_name.strip()
        gm_source_name = getattr(game_manager, "source_name", None)
        if isinstance(gm_source_name, str) and gm_source_name.strip():
            self.source_name = gm_source_name.strip()
        raw_manifest = getattr(game_manager, "manifest", None)
        entries = raw_manifest if isinstance(raw_manifest, dict) and raw_manifest else None

        logger.info(
            f"Triggering {self.launcher_name} batch update for platform '{self.platform_id}' "
            f"and source '{self.source_id}'..."
        )
        success = self.execute_manifest(
            import_game=import_game,
            update_media=update_media,
            entries=entries,
        )
        if success:
            logger.info(f"{self.launcher_name} batch update succeeded")
        else:
            logger.error(f"{self.launcher_name} batch update failed")
        return success

    def execute_direct(
        self,
        game_data: dict[str, Any],
        import_game: bool = False,
        update_media: bool = False,
    ) -> bool:
        """Push a single game record via the live launcher HTTP bridge."""
        bridge = self._ensure_bridge_ready()
        if bridge is None:
            return False

        payload = populate_bridge_payload(
            game_data,
            platform_id=self.platform_id,
            platform_name=self.platform_name,
            source_id=self.source_id,
            source_name=self.source_name,
        )
        sync_games, sync_media = resolve_sync_flags(import_game, update_media)
        manifest_key = f"{self.platform_id}_{self.source_id}"
        source_name = str(payload.get("source_name") or self.source_name or "").strip()

        try:
            result = bridge.sync_direct(
                payload,
                manifest_key=manifest_key,
                source_name=source_name or None,
                sync_games=sync_games,
                sync_media=sync_media,
            )
            return self._log_bridge_result(result)
        except BridgeError as exc:
            logger.error(f"{self.launcher_name} bridge direct update failed: {exc}")
            return False

    def execute_manifest(
        self,
        game_id: str | None = None,
        import_game: bool = False,
        update_media: bool = False,
        *,
        entries: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> bool:
        """Sync manifest entries via the live launcher HTTP bridge."""
        bridge = self._ensure_bridge_ready()
        if bridge is None:
            return False

        sync_games, sync_media = resolve_sync_flags(import_game, update_media)
        manifest_key = f"{self.platform_id}_{self.source_id}"

        try:
            result = bridge.sync_manifest(
                manifest_key=manifest_key,
                manifest_path=self.manifest_path,
                entries=entries,
                game_id=game_id,
                source_id=self.source_id,
                source_name=self.source_name,
                sync_games=sync_games,
                sync_media=sync_media,
            )
            return self._log_bridge_result(result)
        except BridgeError as exc:
            logger.error(f"{self.launcher_name} bridge manifest update failed: {exc}")
            return False


def register_bridge_cli(cli: Any, module: Any, *, command_name: str, launcher_name: str) -> Any:
    """Register a standard front-end updater subcommand on the host CLI."""

    def on_commands(subparsers: Any, cli_self: Any) -> None:
        parser = subparsers.add_parser(command_name, help=f"{launcher_name} front-end orchestration")
        parser.add_argument("-g", "--game-id", help="Target game ID")
        parser.add_argument("--all", action="store_true", help="Sync all manifest games")
        parser.add_argument("--import-game", action="store_true", help="Trigger metadata ingestion")
        parser.add_argument("--update-media", action="store_true", help="Trigger media refreshing")

        def handle_command(args: argparse.Namespace, game_mgr: Any, **kwargs: Any) -> None:
            targets: list[Any] = []
            if args.game_id:
                targets = [args.game_id]
            elif args.all:
                targets = game_mgr.get_manifest_game_ids()

            if not targets:
                logger.info(f"No games found for {launcher_name} operation")
                return

            logger.info(f"Processing {len(targets)} items for {launcher_name} operations...")
            for idx, target in enumerate(targets):
                game_id = target.get("game_id") if isinstance(target, dict) else target
                logger.info(f"[{idx + 1}/{len(targets)}] Managing {launcher_name} for {game_id}...")
                if module.interface.execute_manifest(
                    game_id=game_id,
                    import_game=args.import_game,
                    update_media=args.update_media,
                ):
                    logger.info(f"  {launcher_name} operation successful for {game_id}")
                else:
                    logger.error(f"  {launcher_name} operation failed for {game_id}")

        parser.set_defaults(handler=handle_command)

    cli.register_hook("commands", on_commands)
    return cli


def register_bridge_ui(ui: Any, module: Any, *, launcher_name: str, action_prefix: str) -> Any:
    """Register standard front-end updater platform and game UI actions."""
    group_name = f"{launcher_name} Updater"
    batch_opt_id = f"opt_{action_prefix}_update_all"
    game_opt_id = f"opt_{action_prefix}_update"

    def on_platform_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
        opts.append(
            {
                "label": f"Update {launcher_name} Game & Media (All)",
                "id": batch_opt_id,
                "group": group_name,
            }
        )
        ui_self._action_callbacks[batch_opt_id] = lambda: module.interface.handle_batch_update(module.game_manager)

    def on_game_options(opts: list[dict[str, Any]], game_data: dict[str, Any], ui_self: Any) -> None:
        if not game_data.get("is_installed"):
            return
        opts.append(
            {
                "label": f"Update {launcher_name} Game & Media",
                "id": game_opt_id,
                "group": group_name,
            }
        )
        ui_self._action_callbacks[game_opt_id] = lambda gid=game_data["game_id"]: module.interface.handle_game_update(
            module.game_manager,
            module.game_manager.get_manifest_game(gid) or game_data,
        )

    ui.register_hook("platform_options", on_platform_options)
    ui.register_hook("game_options", on_game_options)
    return ui


class BaseBridgeGlobalModule(BaseGlobalModule):
    """Shared BaseGlobalModule implementation for front-end launcher bridges."""

    command_name: str = ""
    action_prefix: str = ""
    launcher_name: str = ""
    source_module_cls: type[Any] | None = None
    interface_cls: type[BaseBridgeUpdaterInterface] | None = None
    check_running_attr: str = "check_running"

    def __init__(self, registry: dict[str, Any], *, bridge_config: Any) -> None:
        super().__init__(registry=registry)
        self.bridge_config = bridge_config
        self.enabled = bool(getattr(bridge_config, "enabled", False))

    def eligible_sources(self, *, target_source: str | None = None) -> list[str]:
        """Return enabled registry source IDs permitted for this launcher bridge."""
        return resolve_global_sources(
            self.registry,
            source_module_cls=self.source_module_cls,
            include_sources=getattr(self.bridge_config, "global_sources", []),
            exclude_sources=getattr(self.bridge_config, "global_exclude_sources", []),
            target_source=target_source,
        )

    def _build_source_interface(self, source_id: str, game_manager: Any | None = None) -> BaseBridgeUpdaterInterface:
        """Instantiate the concrete bridge interface for a given source and optional GameManager."""
        if self.interface_cls is None:
            raise ValueError(f"{type(self).__name__} must configure interface_cls.")
        plugin = self.registry.get(source_id)
        platform_id = str(getattr(game_manager, "platform_id", None) or getattr(plugin, "platform_id", "windows"))
        platform_name = getattr(game_manager, "platform_name", None) or getattr(plugin, "platform_name", "Windows")
        source_name = getattr(game_manager, "source_name", None) or getattr(plugin, "source_name", None)
        manifest_path = getattr(game_manager, "manifest_path", None)
        check_running = bool(getattr(self.bridge_config, self.check_running_attr, False))
        return self.interface_cls(  # type: ignore[call-arg]
            platform_id=platform_id,
            source_id=source_id,
            bridge_url=self.bridge_config.bridge_url,
            bridge_token=self.bridge_config.bridge_token,
            executable_path=self.bridge_config.executable_path,
            auto_start=self.bridge_config.auto_start,
            auto_start_timeout=self.bridge_config.auto_start_timeout,
            manifest_path=manifest_path,
            platform_name=platform_name,
            source_name=source_name,
            **{self.check_running_attr: check_running},
        )

    def _ensure_global_bridge_ready(self, sample_source_id: str) -> str | None:
        """Verify or auto-start the launcher bridge once before syncing across sources."""
        probe = self._build_source_interface(sample_source_id)
        if probe._ensure_bridge_ready() is None:
            return f"{self.launcher_name} sync plugin bridge is not reachable."
        return None

    def run_batch_across_sources(
        self,
        *,
        get_managers_cb: Callable[..., Any] | None = None,
        target_source: str | None = None,
        import_game: bool = True,
        update_media: bool = True,
    ) -> dict[str, Any]:
        """Push manifests for all globally eligible sources (or target_source) over the bridge."""
        sources = self.eligible_sources(target_source=target_source)
        preflight = (lambda: self._ensure_global_bridge_ready(sources[0])) if sources else None

        def _sync_one(source_id: str, _plugin: Any, game_mgr: Any) -> bool:
            iface = self._build_source_interface(source_id, game_mgr)
            return iface.handle_batch_update(
                game_mgr,
                import_game=import_game,
                update_media=update_media,
            )

        return execute_global_source_batch(
            self.registry,
            action_label=f"{self.launcher_name} global update",
            source_module_cls=self.source_module_cls,
            include_sources=getattr(self.bridge_config, "global_sources", []),
            exclude_sources=getattr(self.bridge_config, "global_exclude_sources", []),
            target_source=target_source,
            get_managers_cb=get_managers_cb,
            preflight=preflight,
            run_source=_sync_one,
        )

    def extend_cli(self, parser: argparse.ArgumentParser, bulk_commands: set[str]) -> argparse.ArgumentParser:
        """Register the launcher global command on the host bulk command set."""
        bulk_commands.add(self.command_name)
        return parser

    def extend_ui(self, ui: Any) -> Any:
        """Register the cross-source launcher update action under global dashboard options."""

        def on_global_options(opts: list[dict[str, Any]], ui_self: Any) -> None:
            if not self.eligible_sources():
                return
            opt_id = f"opt_{self.action_prefix}_update_all"
            opts.append(
                {
                    "label": f"Update {self.launcher_name} Games & Media (All Sources)",
                    "id": opt_id,
                    "group": f"{self.launcher_name} Updater",
                }
            )
            ui_self._action_callbacks[opt_id] = lambda: self.run_batch_across_sources(
                get_managers_cb=getattr(ui_self, "_manager_getter", None)
            )

        ui.register_hook("global_options", on_global_options)
        return ui

    def run_cli_command(self, command_name: str, args: Any, get_managers_cb: Callable[..., Any]) -> bool:
        """Execute global CLI invocations for this launcher across eligible sources."""
        if command_name != self.command_name:
            return False

        parser = argparse.ArgumentParser(description=f"{self.launcher_name} front-end global orchestration.")
        parser.add_argument("-s", "--source-id", help="Restrict update to a specific eligible source ID.")
        parser.add_argument("-g", "--game-id", help="Target game ID.")
        parser.add_argument("--all", action="store_true", help="Sync all eligible sources.")
        parser.add_argument("--import-game", action="store_true", help="Trigger metadata ingestion.")
        parser.add_argument("--update-media", action="store_true", help="Trigger media refreshing.")
        parsed = parser.parse_args(args)

        if parsed.game_id:
            matches = find_global_game_targets(
                self.registry,
                game_id=parsed.game_id,
                source_module_cls=self.source_module_cls,
                include_sources=getattr(self.bridge_config, "global_sources", []),
                exclude_sources=getattr(self.bridge_config, "global_exclude_sources", []),
                target_source=parsed.source_id,
                get_managers_cb=get_managers_cb,
            )
            if not matches:
                logger.info(f"No eligible manifest entry found for game '{parsed.game_id}' in {self.launcher_name}.")
                return True
            if self._ensure_global_bridge_ready(matches[0][0]) is not None:
                return True
            for source_id, _plugin, game_mgr, _game_data in matches:
                iface = self._build_source_interface(source_id, game_mgr)
                raw_manifest = getattr(game_mgr, "manifest", None)
                entries = raw_manifest if isinstance(raw_manifest, dict) and raw_manifest else None
                if iface.execute_manifest(
                    game_id=parsed.game_id,
                    import_game=parsed.import_game,
                    update_media=parsed.update_media,
                    entries=entries,
                ):
                    logger.info(f"  {self.launcher_name} operation successful for {source_id}:{parsed.game_id}")
                else:
                    logger.error(f"  {self.launcher_name} operation failed for {source_id}:{parsed.game_id}")
            return True

        self.run_batch_across_sources(
            get_managers_cb=get_managers_cb,
            target_source=parsed.source_id,
            import_game=parsed.import_game,
            update_media=parsed.update_media,
        )
        return True
