from typing import Any

from game_box.app.errors import ApiError
from game_box.app.events import event_broker
from game_box.app.executor import (
    _get_cached_managers,
    _registry,
    get_game_orchestrator,
    get_meta_orchestrator,
)
from game_box.app.schemas.meta import MetaJobRequest
from game_box.app.services.sources_service import build_batch_result, require_source_app
from game_box.core.base.config import PLATFORM_META_IMPORT_SCOPES, resolve_meta_capabilities
from game_box.core.query import get_library_status


def _scope_flags(scope: str) -> tuple[bool, bool]:
    """Convert canonical scope ('meta', 'metadata', 'media') into (include_metadata, include_media)."""
    if scope == "metadata":
        return (True, False)
    if scope == "media":
        return (False, True)
    return (True, True)


def list_meta_providers() -> list[dict[str, Any]]:
    """Return all configured metadata/media providers and their capability flags."""
    meta_orch = get_meta_orchestrator()
    items: list[dict[str, Any]] = []
    for name, provider in (meta_orch.providers or {}).items():
        cfg = getattr(provider, "meta_config", None)
        items.append(
            {
                "meta_source": name,
                "enabled": bool(getattr(cfg, "enabled", True)) if cfg is not None else True,
                "supports_metadata": bool(getattr(provider, "supports_metadata", False)),
                "supports_media": bool(getattr(provider, "supports_media", False)),
                "supports_search": bool(getattr(provider, "supports_search", False)),
            }
        )
    return items


def validate_meta_job_request(payload: MetaJobRequest) -> None:
    """Enforce selection rules, global/source import restrictions, and provider capabilities."""
    if (
        payload.mode == "import"
        and payload.selection in ("missing", "all")
        and payload.scope not in PLATFORM_META_IMPORT_SCOPES
    ):
        raise ApiError(
            422,
            "unsupported_meta_import_scope",
            "Global and source meta import only supports scope='meta'. "
            "Provide explicit game targets to import metadata or media separately.",
        )

    if payload.selection == "targets":
        if not payload.targets:
            raise ApiError(422, "missing_targets", "'targets' must not be empty when selection='targets'.")
        plugins = []
        for target in payload.targets:
            _src, plugin, _app = require_source_app(target.source_id)
            plugins.append(plugin)
    elif payload.source_id:
        _src, plugin, _app = require_source_app(payload.source_id)
        plugins = [plugin]
    else:
        plugins = list(_registry.values())

    include_metadata, include_media = _scope_flags(payload.scope)
    has_supported = any(
        (include_metadata and caps.has_metadata) or (include_media and caps.has_media)
        for plugin in plugins
        for caps in (resolve_meta_capabilities(plugin),)
    )
    if not has_supported:
        raise ApiError(
            422,
            "unsupported_meta_scope",
            f"No targeted sources have providers configured for scope '{payload.scope}'.",
        )


def run_meta_job(payload: MetaJobRequest) -> dict[str, Any]:
    """Execute download or import metadata/media batch or bulk operation."""
    include_metadata, include_media = _scope_flags(payload.scope)
    action_type = "meta_import_game" if payload.mode == "import" else "meta_download_game"
    orch = get_game_orchestrator()

    op_kwargs: dict[str, Any] = {
        "include_metadata": include_metadata,
        "include_media": include_media,
    }
    if payload.mode == "download":
        op_kwargs["force_metadata"] = payload.force_metadata
        op_kwargs["force_media"] = payload.force_media
        op_kwargs["force_rederive"] = payload.force_rederive

    if payload.selection == "targets" and payload.targets:
        targets = [{"source_id": t.source_id.strip().lower(), "game_id": t.game_id} for t in payload.targets]
        summary = orch.run_bulk_game_operation(
            _registry,
            action_type,
            targets=targets,
            manager_getter=_get_cached_managers,
            **op_kwargs,
        )
    elif payload.source_id:
        clean_source, plugin, app = require_source_app(payload.source_id)
        summary = orch.run_batch_game_operation(
            app.game_manager,
            action_type,
            missing=(payload.selection == "missing"),
            all_games=(payload.selection == "all"),
            plugin=plugin,
            **op_kwargs,
        )
        summary = {"source_id": clean_source, **summary}
    else:
        summary = orch.run_bulk_game_operation(
            _registry,
            action_type,
            targets=None,
            missing=(payload.selection == "missing"),
            manager_getter=_get_cached_managers,
            **op_kwargs,
        )

    event_broker.publish("manifest.updated", {"source_id": payload.source_id, "scope": payload.scope})
    return build_batch_result(summary)


def run_link_job(
    *,
    source_id: str | None = None,
    targets: list[dict[str, str]] | None = None,
    force_rederive: bool = False,
) -> dict[str, Any]:
    """Resolve cross-source linked IDs across targets, one source, or all enabled sources."""
    meta_orch = get_meta_orchestrator()
    source_filter = source_id.strip().lower() if source_id else None
    target_map: dict[str, list[str] | None] = {}

    if targets:
        for t in targets:
            src = t["source_id"].strip().lower()
            gid = t["game_id"].strip()
            target_map.setdefault(src, []).append(gid)  # type: ignore[union-attr]
    elif source_filter:
        require_source_app(source_filter)
        target_map[source_filter] = None
    else:
        for src in _registry:
            target_map[src] = None

    processed = 0
    for src, gids in target_map.items():
        clean_src, plugin, app = require_source_app(src)
        mgr = app.game_manager
        ids = gids if gids is not None else list((mgr.manifest or {}).keys())
        items = [
            {
                "manifest_entry": entry,
                "catalog_entry": mgr.get_catalog_game(gid),
                "override_entry": mgr._get_overrides(gid),
            }
            for gid in ids
            if (entry := mgr.get_manifest_game(gid))
        ]
        if not items:
            continue
        resolved = meta_orch.resolve_links_batch(
            items,
            metadata_sources=getattr(plugin, "metadata_managers", None),
            media_sources=getattr(plugin, "media_managers", None),
            force_rederive=force_rederive,
        )
        processed += len(resolved)
        event_broker.publish("manifest.updated", {"source_id": clean_src})

    return {"ok": True, "processed": processed}


def run_check_meta(
    *,
    source_id: str | None = None,
    targets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate metadata/media completeness across targeted games, one source, or full library."""
    target_by_source: dict[str, set[str]] = {}
    if targets:
        for t in targets:
            src = t["source_id"].strip().lower()
            require_source_app(src)
            target_by_source.setdefault(src, set()).add(t["game_id"].strip())
    elif source_id:
        clean_src, _plugin, _app = require_source_app(source_id)
        target_by_source[clean_src] = set()
    else:
        for src in _registry:
            target_by_source[src] = set()

    checked = 0
    complete = 0
    missing_metadata: list[dict[str, str]] = []
    missing_media: list[dict[str, str]] = []

    for src, wanted_ids in target_by_source.items():
        _src, _plugin, app = require_source_app(src)
        for game in get_library_status(app.game_manager):
            gid = str(game.get("game_id") or "")
            if wanted_ids and gid not in wanted_ids:
                continue
            checked += 1
            statuses = set(game.get("status") or [])
            has_miss_meta = "missing_metadata" in statuses
            manifest_entry = app.game_manager.get_manifest_game(gid) or {}
            media_obj = manifest_entry.get("media") if isinstance(manifest_entry.get("media"), dict) else {}
            imgs = media_obj.get("image_paths") if isinstance(media_obj.get("image_paths"), dict) else {}
            has_miss_media = not any(imgs.values())
            if has_miss_meta:
                missing_metadata.append(
                    {"source_id": src, "game_id": gid, "game_name": str(game.get("game_name") or gid)}
                )
            if has_miss_media:
                missing_media.append({"source_id": src, "game_id": gid, "game_name": str(game.get("game_name") or gid)})
            if not has_miss_meta and not has_miss_media:
                complete += 1

    return {
        "ok": True,
        "checked": checked,
        "complete": complete,
        "missing_metadata_count": len(missing_metadata),
        "missing_media_count": len(missing_media),
        "missing_metadata": missing_metadata,
        "missing_media": missing_media,
    }


def search_meta_provider(
    meta_source: str,
    *,
    query: str | None = None,
    source_id: str | None = None,
    game_id: str | None = None,
) -> dict[str, Any]:
    """Run synchronous title search against a configured metadata/media provider."""
    clean_source = meta_source.strip().lower()
    meta_orch = get_meta_orchestrator()
    prov_inst = meta_orch._active_provider(clean_source)
    if prov_inst is None:
        raise ApiError(404, "provider_not_found", f"Metadata provider '{meta_source}' is not active.")
    if not getattr(prov_inst, "supports_search", False):
        raise ApiError(422, "provider_search_unsupported", f"Provider '{clean_source}' does not support search.")

    search_query = (query or "").strip()
    if not search_query and source_id and game_id:
        _src, _plugin, app = require_source_app(source_id)
        man = app.game_manager.get_manifest_game(game_id) or {}
        cat = app.game_manager.get_catalog_game(game_id) or {}
        search_query = str(man.get("game_name") or cat.get("game_name") or game_id).strip()

    if not search_query:
        raise ApiError(422, "missing_search_query", "Provide 'query' or valid ('source_id', 'game_id').")

    results = meta_orch.search(clean_source, search_query)
    return {
        "meta_source": clean_source,
        "query": search_query,
        "results": results,
        "total": len(results),
    }
