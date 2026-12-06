import importlib
import inspect
import logging
from pathlib import Path
from typing import Any, NotRequired, TypedDict, TypeVar

from game_box.core.base.cli import BaseCLI
from game_box.core.base.config import BaseConfig, clear_config_cache, load_toml_cached
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.managers.meta_manager import BaseMetaManager
from game_box.core.base.modules.global_module import BaseGlobalModule
from game_box.core.base.modules.source_module import BaseSourceModule
from game_box.core.base.ui import BaseUI
from game_box.core.mixins.hooks import HookMixin
from game_box.core.plugin import MetaProvider, SourcePlugin

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parents[3]
PACKAGE_DIR = Path(__file__).resolve().parents[1]

REQUIRED_STRING_FIELDS: tuple[str, ...] = (
    "platform_id",
    "platform_name",
    "source_id",
    "source_name",
    "game_manager",
)
T = TypeVar("T")

_REGISTRY_CACHE: dict[str, SourcePlugin] | None = None
_META_PROVIDER_CACHE: dict[str, MetaProvider] | None = None
_GLOBAL_MODULES_CACHE: list[type[BaseGlobalModule]] | None = None


class SourcePluginConfig(TypedDict):
    """Shape of a single [source.<source_id>] block in registry.toml."""

    platform_id: str
    platform_name: str
    source_id: str
    source_name: str
    game_manager: str
    metadata_managers: list[str]
    media_managers: list[str]
    enabled: NotRequired[bool]
    source_modules: NotRequired[list[str]]


def clear_registry_cache() -> None:
    """Reset cached registry, meta providers, global modules, and parsed TOML cache."""
    global _REGISTRY_CACHE, _META_PROVIDER_CACHE, _GLOBAL_MODULES_CACHE
    _REGISTRY_CACHE = None
    _META_PROVIDER_CACHE = None
    _GLOBAL_MODULES_CACHE = None
    clear_config_cache()


# --- Convention Class Discovery ---


def find_unique_subclass(module_path: str, base_cls: type[T]) -> type[T]:
    """Import module_path and return the unique concrete subclass of base_cls defined in that module."""
    mod = importlib.import_module(module_path)
    matches = [
        obj
        for obj in vars(mod).values()
        if isinstance(obj, type)
        and issubclass(obj, base_cls)
        and obj is not base_cls
        and not inspect.isabstract(obj)
        and obj.__module__ == mod.__name__
    ]
    if len(matches) != 1:
        found = ", ".join(m.__name__ for m in matches) or "none"
        raise ValueError(
            f"Expected 1 concrete subclass of {base_cls.__name__} in '{module_path}', found {len(matches)} ({found})"
        )
    return matches[0]


def _validate_short_name(name: str, kind: str) -> str:
    """Validate that a convention slug is a clean short name without module dots or path separators."""
    cleaned = name.strip() if isinstance(name, str) else ""
    if not cleaned or "." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid {kind} short name: {name!r}")
    return cleaned


def _resolve_optional_source_component(source_id: str, component: str, default_cls: type[T]) -> type[T]:
    """Return unique extension subclass from sources/<source_id>/<component>.py when present, else default_cls."""
    ext_file = PACKAGE_DIR / "sources" / source_id / f"{component}.py"
    if not ext_file.is_file():
        return default_cls
    return find_unique_subclass(f"game_box.sources.{source_id}.{component}", default_cls)


# --- Registry Loaders ---


def _load_registry_toml(reload: bool = False) -> dict[str, Any]:
    """Read registry.toml with cached stat verification."""
    return load_toml_cached(BASE_DIR / "registry.toml", reload=reload)


def _build_plugin(source_id: str, src_info: SourcePluginConfig) -> SourcePlugin:
    """Construct a SourcePlugin from a validated [source.<source_id>] config block."""
    clean_source_id = _validate_short_name(source_id, "source_id")
    declared_source_id = _validate_short_name(src_info["source_id"], "source_id")
    if declared_source_id != clean_source_id:
        raise ValueError(f"Mismatched source_id '{declared_source_id}' for [source.{clean_source_id}]")

    clean_game_manager = _validate_short_name(src_info["game_manager"], "game_manager")
    game_manager_class = find_unique_subclass(f"game_box.managers.game.{clean_game_manager}", BaseGameManager)
    config_class = _resolve_optional_source_component(clean_game_manager, "config", BaseConfig)
    cli_class = _resolve_optional_source_component(clean_game_manager, "cli", BaseCLI)
    ui_class = _resolve_optional_source_component(clean_game_manager, "ui", BaseUI)

    source_modules: list[type[BaseSourceModule]] = []
    for mod_entry in src_info.get("source_modules", []):
        mod_name = _validate_short_name(mod_entry, "module")
        source_modules.append(find_unique_subclass(f"game_box.modules.{mod_name}.module", BaseSourceModule))

    raw_metadata = src_info["metadata_managers"]
    metadata_managers = [str(m).strip().lower() for m in raw_metadata if str(m).strip()]
    raw_media = src_info["media_managers"]
    media_managers = [str(m).strip().lower() for m in raw_media if str(m).strip()]

    return SourcePlugin(
        platform_id=src_info["platform_id"],
        platform_name=src_info["platform_name"],
        source_id=clean_source_id,
        source_name=src_info["source_name"],
        config_class=config_class,
        cli_class=cli_class,
        ui_class=ui_class,
        game_manager_class=game_manager_class,
        game_manager=clean_game_manager,
        metadata_managers=metadata_managers,
        media_managers=media_managers,
        module_classes=source_modules,
        enabled=bool(src_info.get("enabled", True)),
    )


def load_registry(reload: bool = False) -> dict[str, SourcePlugin]:
    """Load all enabled source plugins defined under [source.*] in registry.toml."""
    global _REGISTRY_CACHE
    if not reload and _REGISTRY_CACHE is not None:
        return _REGISTRY_CACHE

    sources = _load_registry_toml(reload=reload).get("source", {})
    if not isinstance(sources, dict):
        sources = {}

    registry: dict[str, SourcePlugin] = {}
    for source_id, src_info in sorted(sources.items()):
        if not isinstance(src_info, dict):
            continue

        if src_info.get("enabled") is False:
            logger.debug(f"Skipping disabled source '{source_id}'.")
            continue

        missing: list[str] = [
            f for f in REQUIRED_STRING_FIELDS if not isinstance(src_info.get(f), str) or not src_info.get(f, "").strip()
        ]
        if not isinstance(src_info.get("metadata_managers"), list):
            missing.append("metadata_managers")
        if not isinstance(src_info.get("media_managers"), list):
            missing.append("media_managers")

        if missing:
            logger.warning(f"Skipping source '{source_id}' due to invalid/missing fields: {', '.join(missing)}")
            continue

        try:
            plugin = _build_plugin(source_id, src_info)  # type: ignore[arg-type]
        except Exception as e:
            logger.warning(f"Failed to load source plugin '{source_id}': {e}", exc_info=True)
            continue
        registry[source_id] = plugin

    _REGISTRY_CACHE = registry
    return registry


def load_meta_providers(reload: bool = False) -> dict[str, MetaProvider]:
    """Auto-discover all MetaProvider descriptors from managers/meta/*.py."""
    global _META_PROVIDER_CACHE
    if not reload and _META_PROVIDER_CACHE is not None:
        return _META_PROVIDER_CACHE

    providers: dict[str, MetaProvider] = {}
    meta_dir = PACKAGE_DIR / "managers" / "meta"
    if meta_dir.is_dir():
        for py_file in sorted(meta_dir.glob("*.py")):
            meta_source = py_file.stem
            if meta_source.startswith("_"):
                continue
            try:
                mgr_cls = find_unique_subclass(f"game_box.managers.meta.{meta_source}", BaseMetaManager)
            except Exception as e:
                logger.warning(f"Failed to load meta provider '{meta_source}': {e}", exc_info=True)
                continue
            providers[meta_source] = MetaProvider(meta_source=meta_source, manager_class=mgr_cls)

    _META_PROVIDER_CACHE = providers
    return providers


def load_global_modules(reload: bool = False) -> list[type[BaseGlobalModule]]:
    """Load all global modules defined by short name under [global].global_modules in registry.toml."""
    global _GLOBAL_MODULES_CACHE
    if not reload and _GLOBAL_MODULES_CACHE is not None:
        return _GLOBAL_MODULES_CACHE

    global_info = _load_registry_toml(reload=reload).get("global", {})
    if not isinstance(global_info, dict):
        global_info = {}

    global_modules: list[type[BaseGlobalModule]] = []
    for mod_entry in global_info.get("global_modules", []):
        try:
            mod_name = _validate_short_name(mod_entry, "global module")
            mod_cls = find_unique_subclass(f"game_box.modules.{mod_name}.module", BaseGlobalModule)
            global_modules.append(mod_cls)
        except Exception as e:
            logger.warning(f"Failed to load global module '{mod_entry}': {e}", exc_info=True)

    _GLOBAL_MODULES_CACHE = global_modules
    return global_modules


def create_web_ui(registry: dict[str, SourcePlugin]) -> HookMixin:
    """Build a transient WebDashboardUI extended with all enabled global modules."""

    class WebDashboardUI(HookMixin):
        def __init__(self) -> None:
            self._action_callbacks: dict[str, Any] = {}
            self._init_hooks()

    ui = WebDashboardUI()
    for mod_class in load_global_modules():
        mod = mod_class(registry)
        if getattr(mod, "enabled", True):
            mod.extend_ui(ui)
    return ui
