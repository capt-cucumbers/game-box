from dataclasses import dataclass
from pathlib import Path

from game_box.core.base.config import BaseConfig


@dataclass
class SteamConfig(BaseConfig):
    """Configuration for Steam source management."""

    steam_install_dir: Path | None = None
    steam_libraryfolders_vdf_path: Path | None = None
    steam_api_key: str = ""
    steam_id: str = ""
