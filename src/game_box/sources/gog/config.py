from dataclasses import dataclass
from pathlib import Path

from game_box.core.base.config import BaseConfig


@dataclass
class GogConfig(BaseConfig):
    """Configuration for GOG.com (gogrepoc) source management."""

    gogrepoc_dir: Path | None = None
    gogrepoc_python_path: Path | None = None
    gogrepoc_path: Path | None = None

    innoextract_path: Path | None = None

    gog_email: str = ""
    gog_password: str = ""
    gog_pass_path: Path | None = None
