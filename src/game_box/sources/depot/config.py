from dataclasses import dataclass
from pathlib import Path

from game_box.core.base.config import BaseConfig


@dataclass
class DepotConfig(BaseConfig):
    """Configuration for upstream depot-directory game sources."""

    source_root_dirs: list[Path] | None = None
