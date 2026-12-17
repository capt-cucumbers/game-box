from typing import Any

from game_box.app.errors import ApiError
from game_box.app.events import event_broker
from game_box.app.executor import (
    _get_cached_managers,
    _registry,
    get_game_orchestrator,
    get_plugin_managers,
    invalidate_ignores_cache,
)
from game_box.app.services.sources_service import build_batch_result, require_source_app
from game_box.core.registry import create_web_ui
from game_box.core.services.ignore_service import IgnoreService


def _normalize_targets(targets: list[dict[str, str]] | None) -> list[dict[str, str]] | None:
    """Validate and normalize explicit game target coordinates."""
    if not targets:
        return None
    normalized: list[dict[str, str]] = []
    for item in targets:
        clean_src, _plugin, _app = require_source_app(item["source_id"])
        normalized.append({"source_id": clean_src, "game_id": item["game_id"].strip()})
    return normalized


def run_library_sync(*, targets: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Synchronize targeted games or every enabled source manifest."""
    normalized = _normalize_targets(targets)
    if normalized:
        orch = get_game_orchestrator()
        summary = orch.run_bulk_game_operation(
            _registry,
            "sync_game",
            targets=normalized,
            manager_getter=_get_cached_managers,
        )
        event_broker.publish("manifest.updated", {"scope": "targets", "count": len(normalized)})
        return build_batch_result(summary)

    synced_sources: list[str] = []
    failed: dict[str, str] = {}
    for src, plugin in _registry.items():
        if not getattr(plugin, "enabled", True):
            continue
        app = get_plugin_managers(src)
        if not app or not app.game_manager:
            continue
        try:
            app.game_manager.sync_manifest(force_reload=True)
            synced_sources.append(src)
        except Exception as exc:
            failed[src] = str(exc)

    event_broker.publish("manifest.updated", {"scope": "all", "sources": synced_sources})
    return {"ok": not failed, "sources": synced_sources, "failed": failed}


def run_library_update(*, targets: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Run game file/manifest update across targets or all outdated/all source games."""
    normalized = _normalize_targets(targets)
    orch = get_game_orchestrator()
    summary = orch.run_bulk_game_operation(
        _registry,
        "update_game",
        targets=normalized,
        manager_getter=_get_cached_managers,
    )
    event_broker.publish("manifest.updated", {"scope": "targets" if normalized else "all"})
    return build_batch_result(summary)


def run_library_verify(*, targets: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Run integrity verification across targets or all installed source games."""
    normalized = _normalize_targets(targets)
    orch = get_game_orchestrator()
    summary = orch.run_bulk_game_operation(
        _registry,
        "verify_game",
        targets=normalized,
        manager_getter=_get_cached_managers,
    )
    return build_batch_result(summary)


def run_library_ignore(*, targets: list[dict[str, str]]) -> dict[str, Any]:
    """Ignore specific targeted games across sources."""
    normalized = _normalize_targets(targets)
    if not normalized:
        raise ApiError(422, "missing_targets", "'targets' is required for ignoring selected games.")
    orch = get_game_orchestrator()
    summary = orch.run_bulk_game_operation(
        _registry,
        "ignore_game",
        targets=normalized,
        manager_getter=_get_cached_managers,
    )
    event_broker.publish("manifest.updated", {"scope": "targets"})
    return build_batch_result(summary)


def run_library_clear_ignores(*, scope: str = "duplicates_only") -> dict[str, Any]:
    """Clear duplicate (or all manual+duplicate) ignores across configured sources."""
    duplicates_only = scope != "all"
    IgnoreService.clear_ignores(duplicates_only=duplicates_only)
    invalidate_ignores_cache()
    event_broker.publish("manifest.updated", {"scope": "all"})
    return {"ok": True, "duplicates_only": duplicates_only}


def _collect_ui_module_options() -> list[dict[str, Any]]:
    """Inspect global module hooks registered on WebUI."""
    ui = create_web_ui(_registry)
    opts: list[dict[str, Any]] = []
    ui._fire_hooks("global_options", opts, ui)
    return [item for item in opts if str(item.get("id") or "").startswith("opt_")]


def list_module_operations() -> list[dict[str, Any]]:
    """Return discoverable global/platform module operations."""
    ops: list[dict[str, Any]] = []
    for opt in _collect_ui_module_options():
        opt_id = str(opt.get("id") or "")
        module_name = str(opt.get("group") or "module").strip().lower().replace(" ", "")
        if "ignore" in opt_id:
            module_name = "ignoresgenerator"
        elif "launchbox" in opt_id:
            module_name = "launchboxupdater"
        elif "playnite" in opt_id:
            module_name = "playniteupdater"
        elif "nonsteam" in opt_id:
            module_name = "nonsteamupdater"
        elif "backup" in opt_id:
            module_name = "backuphandler"

        category = "backup" if module_name == "backuphandler" else "module"
        ops.append(
            {
                "id": opt_id,
                "label": str(opt.get("label") or opt_id),
                "module": module_name,
                "scope": "global",
                "category": category,
            }
        )
    return ops


_FRIENDLY_MODULE_ALIASES: dict[tuple[str | None, str], str] = {
    ("ignoresgenerator", "generate_duplicates"): "opt_ignores_generate_duplicates",
    ("ignoresgenerator", "clear_duplicates"): "opt_ignores_clear_duplicates",
    ("launchboxupdater", "update_all"): "opt_launchbox_update_all",
    ("launchboxupdater", "update"): "opt_launchbox_update",
    ("playniteupdater", "update_all"): "opt_playnite_update_all",
    ("playniteupdater", "update"): "opt_playnite_update",
    ("nonsteamupdater", "update_all"): "opt_nonsteam_update_all",
    ("nonsteamupdater", "update"): "opt_nonsteam_update",
    ("backuphandler", "backup_all"): "opt_backuphandler_backup_all",
    ("backuphandler", "restore_all"): "opt_backuphandler_restore_all",
    ("backuphandler", "backup"): "opt_backuphandler_backup",
    ("backuphandler", "restore"): "opt_backuphandler_restore",
}


def resolve_module_callback(
    *,
    action: str,
    module: str | None = None,
    source_id: str | None = None,
    game_id: str | None = None,
) -> tuple[str, str, Any]:
    """Resolve (resolved_action_id, job_category, callable) for global, source, or game modules."""
    clean_module = module.strip().lower() if module else None
    clean_action = action.strip()
    mapped_id = _FRIENDLY_MODULE_ALIASES.get((clean_module, clean_action), clean_action)

    if source_id and game_id:
        clean_src, _plugin, app = require_source_app(source_id)
        game_data = (app.game_manager.manifest or {}).get(game_id)
        if not isinstance(game_data, dict):
            raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_src}' manifest.")
        _opts, callbacks = (
            app.ui.capture_game_options(game_data)
            if hasattr(app.ui, "capture_game_options")
            else (app.ui.get_game_options(game_data), getattr(app.ui, "_action_callbacks", {}))
        )
        fn = callbacks.get(mapped_id)
    elif source_id:
        clean_src, _plugin, app = require_source_app(source_id)
        _opts, callbacks = (
            app.ui.capture_platform_options()
            if hasattr(app.ui, "capture_platform_options")
            else (app.ui.get_platform_options(), getattr(app.ui, "_action_callbacks", {}))
        )
        platform_specific_id = (
            f"{mapped_id}_{clean_src}"
            if mapped_id in {"opt_ignores_generate_duplicates", "opt_ignores_clear_duplicates"}
            else mapped_id
        )
        fn = callbacks.get(platform_specific_id) or callbacks.get(mapped_id)
        mapped_id = platform_specific_id if platform_specific_id in callbacks else mapped_id
    else:
        ui = create_web_ui(_registry)
        ui._manager_getter = _get_cached_managers
        opts: list[dict[str, Any]] = []
        ui._fire_hooks("global_options", opts, ui)
        fn = ui._action_callbacks.get(mapped_id)

    if not callable(fn):
        raise ApiError(404, "module_action_not_found", f"Module action '{action}' is not available.")

    category = "backup" if "backup" in mapped_id else "module"
    if "ignores" in mapped_id:
        target_source = source_id.strip().lower() if source_id else None
        raw_fn = fn

        def _wrapped_ignores_action() -> Any:
            try:
                return raw_fn()
            finally:
                invalidate_ignores_cache(target_source)

        return mapped_id, category, _wrapped_ignores_action

    return mapped_id, category, fn
