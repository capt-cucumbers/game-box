import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import game_box.core.base.config as base_config
from game_box.core.utils import get_abs_path, read_json, read_toml

logger = logging.getLogger(__name__)

_DEFAULT_PROFILES_REL = Path("modules") / "backuphandler" / "profiles"
_MODULE_SETTINGS_KEYS = frozenset({"backup_handler_dir", "enabled", "profiles_dir"})


def _merge_profile_entry(profile_defaults: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Merge module-level defaults with a single game's backup profile entry."""
    resolved_profile = dict(profile_defaults)
    if "ignore_list" in profile_defaults and "ignore_list" in entry:
        resolved_profile["ignore_list"] = list(profile_defaults["ignore_list"]) + list(entry["ignore_list"])
    elif "ignore_list" in entry:
        resolved_profile["ignore_list"] = list(entry["ignore_list"])
    resolved_profile.update({k: v for k, v in entry.items() if k != "ignore_list"})
    return resolved_profile


def _normalize_profile_entry(
    profile_defaults: dict[str, Any],
    entry: Any,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Normalize a profile entry (single dict or list of target dicts) with defaults."""
    if isinstance(entry, dict):
        return _merge_profile_entry(profile_defaults, entry)
    if isinstance(entry, list):
        items = [_merge_profile_entry(profile_defaults, item) for item in entry if isinstance(item, dict)]
        return items or None
    return None


def _load_profiles_dir(profiles_dir: Path, profile_defaults: dict[str, Any]) -> dict[str, Any]:
    """Load per-source JSON backup profiles from <profiles_dir>/<source_id>.json (skipping *.dist.json)."""
    profiles: dict[str, Any] = {}
    if not profiles_dir.is_dir():
        return profiles

    for profile_file in sorted(profiles_dir.glob("*.json")):
        if not profile_file.is_file() or profile_file.name.endswith(".dist.json"):
            continue
        source_id = profile_file.stem
        raw = read_json(profile_file, default={})
        if not isinstance(raw, dict):
            logger.warning(f"Backup profiles file is not a JSON object; skipping: {profile_file}")
            continue
        for game_id, entry in raw.items():
            gid = str(game_id).strip()
            if not gid:
                continue
            normalized = _normalize_profile_entry(profile_defaults, entry)
            if normalized is None:
                continue
            profiles[f"{source_id}.{gid}"] = normalized

    return profiles


@dataclass
class BackupHandlerConfig:
    backup_handler_dir: str
    profiles: dict[str, Any] | None = None
    enabled: bool = True
    base_dir: Path = field(default_factory=lambda: base_config.BASE_DIR)
    profiles_dir: Path | None = None

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "BackupHandlerConfig":
        """Load module settings from modules.toml and per-source JSON profiles from modules/backuphandler/profiles."""
        resolved_base = Path(base_dir or base_config.BASE_DIR)
        config_path = resolved_base / "modules.toml"
        if not config_path.exists():
            raise FileNotFoundError(f"Missing required '{config_path.name}'. Please run setup first.")
        data = read_toml(config_path)

        mod_data = data.get("backuphandler") or {}
        enabled = bool(mod_data.get("enabled", True))
        handler_dir = mod_data.get("backup_handler_dir") or ""

        if enabled and not handler_dir:
            raise ValueError(f"Missing required config setting 'backup_handler_dir' in {config_path}")

        raw_profiles_dir = mod_data.get("profiles_dir")
        if raw_profiles_dir:
            profiles_dir = Path(get_abs_path(str(raw_profiles_dir), resolved_base)).resolve()
        else:
            profiles_dir = (resolved_base / _DEFAULT_PROFILES_REL).resolve()

        profile_defaults = {k: v for k, v in mod_data.items() if k not in _MODULE_SETTINGS_KEYS}
        profiles = _load_profiles_dir(profiles_dir, profile_defaults)

        return cls(
            backup_handler_dir=handler_dir,
            profiles=profiles,
            enabled=enabled,
            base_dir=resolved_base,
            profiles_dir=profiles_dir,
        )
