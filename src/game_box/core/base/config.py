import logging
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from game_box.core.base.models import _as_bool
from game_box.core.utils import get_abs_path

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parents[4]

_TOML_CACHE: dict[Path, tuple[int, int, dict[str, Any]]] = {}


def clear_config_cache() -> None:
    """Clear the cached parsed TOML files."""
    _TOML_CACHE.clear()


def load_toml_cached(path: Path, reload: bool = False) -> dict[str, Any]:
    """Load and parse a TOML file, caching by (path, mtime_ns, st_size)."""
    resolved = path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Missing required '{resolved.name}'. Please run setup first.")

    stat = resolved.stat()
    cached = _TOML_CACHE.get(resolved)
    if not reload and cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]

    with resolved.open("rb") as f:
        data = tomllib.load(f)
    _TOML_CACHE[resolved] = (stat.st_mtime_ns, stat.st_size, data)
    return data


def _normalize_source_list(values: Any) -> list[str]:
    """Normalize a provider/source list config value into lowercase non-empty slugs."""
    if not isinstance(values, (list, tuple)):
        return []
    return [str(item).strip().lower() for item in values if str(item).strip()]


def parse_source_filter_lists(settings: Mapping[str, Any], *, section: str) -> tuple[list[str], list[str]]:
    """Parse and validate optional global_sources and global_exclude_sources config lists."""
    parsed: list[list[str]] = []
    for key in ("global_sources", "global_exclude_sources"):
        raw = settings.get(key)
        if raw is None:
            parsed.append([])
            continue
        if not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) for item in raw):
            raise ValueError(f"Invalid setting '{key}' in [{section}]: expected a list of source ID strings.")
        deduped: list[str] = []
        for slug in _normalize_source_list(raw):
            if slug not in deduped:
                deduped.append(slug)
        parsed.append(deduped)
    return parsed[0], parsed[1]


@dataclass(frozen=True)
class MetaCapabilities:
    """Resolved metadata, media, and combined meta availability flags for a source."""

    has_metadata: bool = False
    has_media: bool = False

    @property
    def has_meta(self) -> bool:
        """Return True when both metadata and media providers are configured."""
        return self.has_metadata and self.has_media

    @property
    def has_any_meta(self) -> bool:
        """Return True when either metadata or media providers are configured."""
        return self.has_metadata or self.has_media


META_SCOPE_SPECS: tuple[tuple[str, str, bool, bool], ...] = (
    ("metadata", "Metadata", True, False),
    ("media", "Media", False, True),
    ("meta", "Meta", True, True),
)

META_GROUP_TITLES: dict[str, str] = {
    "metadata": "Metadata",
    "media": "Media",
    "meta": "Meta (Metadata & Media)",
}

PLATFORM_META_IMPORT_SCOPES: frozenset[str] = frozenset({"meta"})
GAME_META_IMPORT_SCOPES: frozenset[str] = frozenset({"metadata", "media", "meta"})


def resolve_meta_capabilities(source_obj: Any) -> MetaCapabilities:
    """Resolve MetaCapabilities cleanly from a SourcePlugin or BaseConfig instance."""
    if source_obj is None:
        return MetaCapabilities()
    raw_metadata = getattr(source_obj, "metadata_managers", None)
    raw_media = getattr(source_obj, "media_managers", None)
    return MetaCapabilities(
        has_metadata=bool(_normalize_source_list(raw_metadata)),
        has_media=bool(_normalize_source_list(raw_media)),
    )


def resolve_config_value(key: str, val: Any, base_dir: Path | None = None) -> Any:
    """Resolve _path / _dir / _dirs config strings, lists, and dicts to absolute Paths."""
    ref_dir = base_dir or BASE_DIR
    key_upper = key.upper()
    if any(key_upper.endswith(suffix) for suffix in ("_PATH", "_DIR", "_DIRS")):
        if isinstance(val, str):
            return Path(get_abs_path(val, ref_dir)) if val else None
        if isinstance(val, list):
            return [Path(get_abs_path(v, ref_dir)) for v in val if v]
        if isinstance(val, dict):
            return {k: Path(get_abs_path(v, ref_dir)) for k, v in val.items() if v}
    return val


def load_game_settings(game_manager: str, reload: bool = False) -> dict[str, Any]:
    """Load resolved config settings directly from [game.<game_manager>] in config.toml."""
    full_config = load_toml_cached(BASE_DIR / "config.toml", reload=reload)
    raw = full_config.get("game", {}).get(game_manager, {})
    if not isinstance(raw, dict):
        return {}
    return {k: resolve_config_value(k, v, BASE_DIR) for k, v in raw.items()}


def warn_unknown_keys(section: str, raw: dict[str, Any], allowed_keys: Iterable[str]) -> list[str]:
    """Log a warning for unrecognized keys in a TOML section without failing load."""
    allowed = set(allowed_keys)
    unknown = sorted(str(k) for k in raw if k not in allowed)
    if unknown:
        logger.warning(f"Ignoring unknown config key(s) in [{section}]: {', '.join(unknown)}")
    return unknown


@dataclass(frozen=True)
class MetaPolicyConfig:
    """Global metadata orchestrator policy defaults loaded from [global] (or legacy [meta]) in config.toml."""

    backfill_metadata: bool = True
    backfill_media: bool = True
    search_min_confidence: float = 0.88
    use_override_media: bool = True

    @classmethod
    def load(cls, reload: bool = False) -> "MetaPolicyConfig":
        """Load orchestrator policy defaults from [global] (falling back to legacy [meta]) in config.toml."""
        full_config = load_toml_cached(BASE_DIR / "config.toml", reload=reload)
        allowed = {"backfill_metadata", "backfill_media", "search_min_confidence", "use_override_media"}

        raw_global = full_config.get("global")
        if isinstance(raw_global, dict):
            raw = raw_global
            warn_unknown_keys("global", raw, allowed)
        else:
            raw_meta = full_config.get("meta", {})
            raw = raw_meta if isinstance(raw_meta, dict) else {}
            scalar_meta = {k: v for k, v in raw.items() if not isinstance(v, dict)}
            warn_unknown_keys("meta", scalar_meta, allowed)

        confidence_raw = raw.get("search_min_confidence", 0.88)
        try:
            confidence = float(confidence_raw)
        except (TypeError, ValueError):
            confidence = 0.88
        return cls(
            backfill_metadata=_as_bool(raw.get("backfill_metadata"), default=True),
            backfill_media=_as_bool(raw.get("backfill_media"), default=True),
            search_min_confidence=confidence,
            use_override_media=_as_bool(raw.get("use_override_media"), default=True),
        )


@dataclass
class MetaConfig:
    """Provider-scoped configuration loaded strictly from [meta.<meta_source>] in config.toml."""

    meta_source: str
    base_dir: Path
    enabled: bool = True
    settings: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        """Return a setting from [meta.<meta_source>] or default when absent."""
        return self.settings.get(key, default)

    @classmethod
    def load(cls, meta_source: str, reload: bool = False) -> "MetaConfig":
        """Load configuration from [meta.<meta_source>] in config.toml."""
        full_config = load_toml_cached(BASE_DIR / "config.toml", reload=reload)
        meta_table = full_config.get("meta", {})
        raw = meta_table.get(meta_source, {}) if isinstance(meta_table, dict) else {}
        if not isinstance(raw, dict):
            raw = {}

        enabled = _as_bool(raw.get("enabled"), default=True)
        resolved = {k: resolve_config_value(k, v, BASE_DIR) for k, v in raw.items() if k != "enabled"}
        return cls(
            meta_source=meta_source,
            base_dir=BASE_DIR,
            enabled=enabled,
            settings=resolved,
        )


@dataclass
class BaseConfig:
    """Source-scoped configuration loaded from registry.toml [source.*] and config.toml [game.*]."""

    platform_id: str
    platform_name: str
    source_id: str
    source_name: str
    base_dir: Path
    catalog_path: Path
    manifest_path: Path
    game_manager: str = ""
    ignores_path: Path | None = None
    overrides_path: Path | None = None
    default_game_root_dir: Path | None = None
    metadata_root_dir: Path | None = None
    media_root_dir: Path | None = None
    game_root_dirs: list[Path] | None = None
    metadata_managers: list[str] = field(default_factory=list)
    media_managers: list[str] = field(default_factory=list)
    auto_sync: bool = False

    @property
    def manifest_key(self) -> str:
        """Canonical manifest filename stem for this platform and source."""
        return f"{self.platform_id}_{self.source_id}"

    @property
    def has_metadata(self) -> bool:
        """Return True when metadata_managers defines at least one provider."""
        return bool(_normalize_source_list(self.metadata_managers))

    @property
    def has_media(self) -> bool:
        """Return True when media_managers defines at least one provider."""
        return bool(_normalize_source_list(self.media_managers))

    @property
    def has_meta(self) -> bool:
        """Return True when both metadata_managers and media_managers are configured."""
        return self.has_metadata and self.has_media

    @property
    def has_any_meta(self) -> bool:
        """Return True when either metadata_managers or media_managers is configured."""
        return self.has_metadata or self.has_media

    @classmethod
    def load(cls, source_id: str, reload: bool = False) -> "BaseConfig":
        """Load and validate source config from registry.toml [source.*] and config.toml [game.*]."""
        full_registry = load_toml_cached(BASE_DIR / "registry.toml", reload=reload)
        reg_sources = full_registry.get("source", {})
        registry_raw = reg_sources.get(source_id, {}) if isinstance(reg_sources, dict) else {}
        if not isinstance(registry_raw, dict):
            registry_raw = {}

        game_manager = str(registry_raw.get("game_manager") or source_id).strip()

        full_config = load_toml_cached(BASE_DIR / "config.toml", reload=reload)
        game_section = full_config.get("game", {})
        game_raw = game_section.get(game_manager, {}) if isinstance(game_section, dict) else {}
        if not isinstance(game_raw, dict):
            game_raw = {}

        result: dict[str, Any] = {
            "source_id": source_id,
            "game_manager": game_manager,
            "base_dir": BASE_DIR,
            "catalog_path": BASE_DIR / "data" / "sources" / source_id / "catalog.json",
            "manifest_path": BASE_DIR / "data" / "sources" / source_id / "manifest.json",
            "ignores_path": BASE_DIR / "ignores" / f"{source_id}.json",
            "overrides_path": BASE_DIR / "overrides" / f"{source_id}.json",
        }

        _registry_only_keys = {"enabled", "source_id", "source_modules"}
        for k, v in registry_raw.items():
            if k in _registry_only_keys:
                continue
            if k in ("metadata_managers", "media_managers") and isinstance(v, list):
                result[k] = [str(item).strip().lower() for item in v if str(item).strip()]
            else:
                resolved = resolve_config_value(k, v, BASE_DIR)
                if resolved is not None or k not in ("catalog_path", "manifest_path"):
                    result[k] = resolved

        for k, v in game_raw.items():
            resolved = resolve_config_value(k, v, BASE_DIR)
            if resolved is not None or k not in ("catalog_path", "manifest_path"):
                result[k] = resolved

        class_fields = {f.name for f in fields(cls)}
        warn_unknown_keys(f"game.{game_manager}", game_raw, class_fields)
        init_args = {name: result[name] for name in class_fields if name in result}

        return cls(**init_args)
