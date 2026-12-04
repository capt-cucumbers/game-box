from dataclasses import dataclass
from pathlib import Path

from game_box.core.base.config import BaseConfig


@dataclass
class AmazonConfig(BaseConfig):
    """Configuration for Amazon Games (Nile) source management."""

    nile_dir: Path | None = None
    nile_path: Path | None = None
    nile_config_dir: Path | None = None
