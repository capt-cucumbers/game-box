from dataclasses import dataclass
from pathlib import Path

from game_box.core.base.config import BaseConfig


@dataclass
class XboxConfig(BaseConfig):
    """Source configuration for Xbox PC / Microsoft Store games."""

    market: str = "US"
    language: str = "en-us"
    token_cache_dir: Path | None = None
    client_id: str = "388ea51c-0b25-4029-aae2-17df49d23905"
