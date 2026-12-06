from dataclasses import dataclass
from pathlib import Path

from game_box.core.base.config import BaseConfig


@dataclass
class EpicConfig(BaseConfig):
    """Configuration for Epic Games (Legendary) source management."""

    legendary_dir: Path | None = None
    legendary_path: Path | None = None
    legendary_config_dir: Path | None = None

    egl_manifest_dir: Path | None = None
    egl_launcher_data_path: Path | None = None
