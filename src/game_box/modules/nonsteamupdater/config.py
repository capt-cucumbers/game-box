import logging
from dataclasses import dataclass, field

import game_box.core.base.config as base_config
from game_box.core.utils import read_toml

logger = logging.getLogger(__name__)


@dataclass
class NonSteamUpdaterConfig:
    non_steam_updater_dir: str
    check_steam_running: bool = True
    steam3_id: str | None = None
    enabled: bool = True
    global_sources: list[str] = field(default_factory=list)
    global_exclude_sources: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> "NonSteamUpdaterConfig":
        """Load and validate the module config from modules.toml."""
        config_path = base_config.BASE_DIR / "modules.toml"
        if not config_path.exists():
            raise FileNotFoundError(f"Missing required '{config_path.name}'. Please run setup first.")
        data = read_toml(config_path)
        settings = data.get("nonsteamupdater") or data.get("settings") or {}
        if isinstance(settings, dict) and settings:
            base_config.warn_unknown_keys(
                "nonsteamupdater",
                settings,
                {
                    "enabled",
                    "non_steam_updater_dir",
                    "check_steam_running",
                    "steam3_id",
                    "global_sources",
                    "global_exclude_sources",
                },
            )
        else:
            settings = {}

        enabled = bool(settings.get("enabled", bool(settings)))
        updater_dir = settings.get("non_steam_updater_dir") or ""
        check_running = settings.get("check_steam_running")
        if check_running is None:
            check_running = True
        global_sources, global_exclude_sources = base_config.parse_source_filter_lists(
            settings, section="nonsteamupdater"
        )

        if enabled and not updater_dir:
            raise ValueError(f"Missing required setting 'non_steam_updater_dir' in {config_path}")

        return cls(
            non_steam_updater_dir=updater_dir,
            check_steam_running=bool(check_running),
            steam3_id=settings.get("steam3_id") or None,
            enabled=enabled,
            global_sources=global_sources,
            global_exclude_sources=global_exclude_sources,
        )
