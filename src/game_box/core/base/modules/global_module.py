import argparse
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from game_box.core.protocols import IGlobalModule

logger = logging.getLogger(__name__)


def source_allows_module(plugin: Any, source_module_cls: type[Any] | None) -> bool:
    """Return True when a registry plugin is enabled and permits source_module_cls."""
    if plugin is None or not getattr(plugin, "enabled", True):
        return False
    if source_module_cls is None:
        return True
    module_classes = getattr(plugin, "module_classes", None)
    if isinstance(module_classes, (list, tuple, set, frozenset)):
        return source_module_cls in module_classes
    return True


def resolve_global_sources(
    registry: dict[str, Any],
    *,
    source_module_cls: type[Any] | None = None,
    include_sources: list[str] | tuple[str, ...] | None = None,
    exclude_sources: list[str] | tuple[str, ...] | None = None,
    target_source: str | None = None,
) -> list[str]:
    """Resolve eligible registry source IDs obeying source_modules and global include/exclude filters."""
    if target_source is not None:
        clean_target = target_source.strip().lower()
        if not clean_target:
            return []
        matched_key = next((key for key in registry if key.strip().lower() == clean_target), None)
        plugin = registry.get(matched_key) if matched_key is not None else None
        if plugin is None or not getattr(plugin, "enabled", True):
            logger.warning(f"Source '{clean_target}' is not enabled or not found in registry.")
            return []
        if not source_allows_module(plugin, source_module_cls):
            mod_name = source_module_cls.__name__ if source_module_cls else "requested module"
            logger.warning(f"Source '{matched_key}' does not have {mod_name} enabled in source_modules.")
            return []
        return [matched_key]

    include_set = {item.strip().lower() for item in (include_sources or []) if isinstance(item, str) and item.strip()}
    exclude_set = {item.strip().lower() for item in (exclude_sources or []) if isinstance(item, str) and item.strip()}

    eligible: list[str] = []
    for source_id, plugin in registry.items():
        if not source_allows_module(plugin, source_module_cls):
            continue
        norm_id = source_id.strip().lower()
        if include_set and norm_id not in include_set:
            continue
        if norm_id in exclude_set:
            continue
        eligible.append(source_id)
    return eligible


def resolve_source_game_manager(
    plugin: Any,
    source_id: str,
    *,
    get_managers_cb: Callable[[str], Any] | None = None,
) -> Any | None:
    """Resolve the GameManager for source_id using an optional host callback or plugin initializer."""
    if get_managers_cb is not None:
        resolved = get_managers_cb(source_id)
        if resolved is None:
            return None
        if hasattr(resolved, "game_manager"):
            return resolved.game_manager
        if isinstance(resolved, (tuple, list)) and len(resolved) >= 2:
            return resolved[1]
        return resolved

    _, game_mgr = plugin.initialize_managers(run_auto_sync=False)
    return game_mgr


def source_has_manifest(game_mgr: Any) -> bool:
    """Return True when the source holds manifest data or has a serialized manifest file on disk."""
    raw_manifest = getattr(game_mgr, "manifest", None)
    if isinstance(raw_manifest, dict):
        if raw_manifest:
            return True
        manifest_path = getattr(game_mgr, "manifest_path", None)
        return isinstance(manifest_path, (str, Path)) and bool(str(manifest_path)) and Path(manifest_path).is_file()
    return True


def find_global_game_targets(
    registry: dict[str, Any],
    *,
    game_id: str,
    source_module_cls: type[Any] | None = None,
    include_sources: list[str] | tuple[str, ...] | None = None,
    exclude_sources: list[str] | tuple[str, ...] | None = None,
    target_source: str | None = None,
    get_managers_cb: Callable[[str], Any] | None = None,
) -> list[tuple[str, Any, Any, dict[str, Any]]]:
    """Locate (source_id, plugin, game_manager, game_data) matches across eligible global sources."""
    sources = resolve_global_sources(
        registry,
        source_module_cls=source_module_cls,
        include_sources=include_sources,
        exclude_sources=exclude_sources,
        target_source=target_source,
    )
    if not sources:
        return []

    matches: list[tuple[str, Any, Any, dict[str, Any]]] = []
    for source_id in sources:
        plugin = registry[source_id]
        game_mgr = resolve_source_game_manager(plugin, source_id, get_managers_cb=get_managers_cb)
        if game_mgr is None:
            continue
        game_data = game_mgr.get_manifest_game(game_id)
        if not game_data and target_source is not None:
            catalog_game = game_mgr.get_catalog_game(game_id) or {}
            game_data = {
                "game_id": game_id,
                "platform_id": getattr(game_mgr, "platform_id", getattr(plugin, "platform_id", "windows")),
                "platform_name": getattr(game_mgr, "platform_name", getattr(plugin, "platform_name", "Windows")),
                "source_id": getattr(game_mgr, "source_id", source_id),
                "source_name": getattr(game_mgr, "source_name", getattr(plugin, "source_name", source_id)),
                "game_name": catalog_game.get("game_name", game_id),
            }
        if isinstance(game_data, dict):
            matches.append((source_id, plugin, game_mgr, game_data))
    return matches


def execute_global_source_batch(
    registry: dict[str, Any],
    *,
    action_label: str,
    source_module_cls: type[Any] | None = None,
    include_sources: list[str] | tuple[str, ...] | None = None,
    exclude_sources: list[str] | tuple[str, ...] | None = None,
    target_source: str | None = None,
    get_managers_cb: Callable[[str], Any] | None = None,
    preflight: Callable[[], str | None] | None = None,
    run_source: Callable[[str, Any, Any], bool],
) -> dict[str, Any]:
    """Run a batch action across all globally eligible sources with once-only preflight validation."""
    sources = resolve_global_sources(
        registry,
        source_module_cls=source_module_cls,
        include_sources=include_sources,
        exclude_sources=exclude_sources,
        target_source=target_source,
    )
    if not sources:
        if target_source is not None:
            err = f"Source '{target_source}' is not eligible for {action_label}."
            return {"ok": False, "error": err, "sources": [], "skipped": [], "failed": {target_source: err}}
        logger.info(f"No eligible sources found for {action_label}.")
        return {"ok": True, "sources": [], "skipped": [], "failed": {}}

    if preflight is not None and (err := preflight()):
        return {"ok": False, "error": err, "sources": [], "skipped": [], "failed": {"preflight": err}}

    succeeded: list[str] = []
    skipped: list[str] = []
    failed: dict[str, str] = {}

    for source_id in sources:
        plugin = registry[source_id]
        try:
            game_mgr = resolve_source_game_manager(plugin, source_id, get_managers_cb=get_managers_cb)
            if game_mgr is None or not source_has_manifest(game_mgr):
                logger.info(f"Skipping '{source_id}' for {action_label}: no manifest available yet.")
                skipped.append(source_id)
                continue
            if run_source(source_id, plugin, game_mgr):
                succeeded.append(source_id)
            else:
                failed[source_id] = f"{action_label} failed for '{source_id}'."
        except Exception as exc:
            logger.error(f"{action_label} failed for source '{source_id}': {exc}", exc_info=True)
            failed[source_id] = str(exc)

    return {
        "ok": not failed,
        "sources": succeeded,
        "skipped": skipped,
        "failed": failed,
    }


class BaseGlobalModule(IGlobalModule):
    """Base class for cross-source/global modules."""

    def __init__(self, registry: dict[str, Any]) -> None:
        self.registry = registry
        self.enabled: bool = True

    def extend_cli(self, parser: argparse.ArgumentParser, bulk_commands: set[str]) -> argparse.ArgumentParser:
        """
        Allows registering new global command-line options.
        Args:
            parser: The central argparse.ArgumentParser.
            bulk_commands: The set of bulk commands to add to.
        """
        return parser

    def extend_ui(self, ui: Any) -> Any:
        """
        Allows extending the main Dashboard UI using hooks.
        Args:
            ui: The host UI object.
        """
        return ui

    def run_cli_command(self, command_name: str, args: Any, get_managers_cb: Callable[..., Any]) -> None:
        """Callback to execute global CLI commands."""
        pass
