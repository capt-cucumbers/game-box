from pathlib import Path

from game_box.core.services.launcher_bridge import (
    DEFAULT_AUTO_START_TIMEOUT,
    BaseBridgeUpdaterInterface,
)
from game_box.modules.launchboxupdater.config import DEFAULT_BRIDGE_URL


class LaunchBoxUpdaterInterface(BaseBridgeUpdaterInterface):
    """Orchestration for LaunchBox updates via live GameBox Sync Plugin HTTP bridge."""

    def __init__(
        self,
        platform_id: str,
        source_id: str,
        check_launchbox_running: bool = False,
        *,
        bridge_url: str | None = DEFAULT_BRIDGE_URL,
        bridge_token: str = "",
        executable_path: str | Path | None = None,
        auto_start: bool = False,
        auto_start_timeout: float = DEFAULT_AUTO_START_TIMEOUT,
        manifest_path: str | Path | None = None,
        platform_name: str | None = None,
        source_name: str | None = None,
    ) -> None:
        super().__init__(
            platform_id,
            source_id,
            launcher_name="LaunchBox",
            log_prefix="LaunchBox Sync",
            process_names=("launchbox.exe", "bigbox.exe"),
            bridge_url=bridge_url,
            bridge_token=bridge_token,
            executable_path=executable_path,
            auto_start=auto_start,
            check_running=check_launchbox_running,
            auto_start_timeout=auto_start_timeout,
            manifest_path=manifest_path,
            platform_name=platform_name,
            source_name=source_name,
        )

    @property
    def check_launchbox_running(self) -> bool:
        """Whether unreachable-bridge warnings check LaunchBox process status."""
        return self.check_running

    @check_launchbox_running.setter
    def check_launchbox_running(self, value: bool) -> None:
        self.check_running = bool(value)

    def is_launchbox_running(self) -> bool:
        """Check whether LaunchBox or BigBox appears to be running."""
        return self.is_launcher_running()

    def import_game_to_launchbox(self, game_id: str) -> bool:
        """Import a single game into LaunchBox via manifest bridge."""
        return self.execute_manifest(game_id=game_id, import_game=True)

    def update_launchbox_media(self, game_id: str) -> bool:
        """Refresh LaunchBox media for a single game via manifest bridge."""
        return self.execute_manifest(game_id=game_id, update_media=True)
