import logging
from pathlib import Path
from typing import Any

from game_box.core.utils import read_json

logger = logging.getLogger(__name__)


def get_launcher_rel_path(game_dir: str | None) -> str | None:
    """Find the relative launcher path using Nile's fuel.json."""
    if not game_dir:
        return None

    fuel_path = Path(game_dir) / "fuel.json"
    if fuel_path.exists():
        try:
            fuel_data: dict[str, Any] | None = read_json(fuel_path)
            if fuel_data and "Main" in fuel_data and "Command" in fuel_data["Main"]:
                return "./" + fuel_data["Main"]["Command"]
        except Exception as e:
            logger.debug(f"Failed to read fuel.json at {fuel_path}: {e}")

    return None
