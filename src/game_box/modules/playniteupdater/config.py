from dataclasses import dataclass, field

from game_box.core.services.launcher_bridge import DEFAULT_AUTO_START_TIMEOUT, load_bridge_settings

DEFAULT_BRIDGE_URL = "http://127.0.0.1:58101"


@dataclass
class PlayniteUpdaterConfig:
    """Configuration for the Playnite updater module."""

    enabled: bool = False
    bridge_url: str = DEFAULT_BRIDGE_URL
    bridge_token: str = ""
    executable_path: str = ""
    auto_start: bool = False
    auto_start_timeout: float = DEFAULT_AUTO_START_TIMEOUT
    check_playnite_running: bool = False
    global_sources: list[str] = field(default_factory=list)
    global_exclude_sources: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> "PlayniteUpdaterConfig":
        """Load and validate the module config from modules.toml."""
        loaded = load_bridge_settings(
            "playniteupdater",
            default_bridge_url=DEFAULT_BRIDGE_URL,
            check_running_key="check_playnite_running",
        )
        return cls(
            enabled=loaded["enabled"],
            bridge_url=loaded["bridge_url"],
            bridge_token=loaded["bridge_token"],
            executable_path=loaded["executable_path"],
            auto_start=loaded["auto_start"],
            auto_start_timeout=loaded["auto_start_timeout"],
            check_playnite_running=loaded["check_running"],
            global_sources=loaded["global_sources"],
            global_exclude_sources=loaded["global_exclude_sources"],
        )
