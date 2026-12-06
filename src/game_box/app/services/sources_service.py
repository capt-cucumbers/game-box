import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from game_box.app.errors import ApiError
from game_box.app.events import event_broker
from game_box.app.executor import _registry, get_game_orchestrator, get_plugin_managers, invalidate_ignores_cache
from game_box.core.base.config import resolve_meta_capabilities
from game_box.core.base.models import normalize_manifest_data
from game_box.core.plugin import SourceApp, SourcePlugin
from game_box.core.query import get_library_status
from game_box.core.services.ignore_service import IgnoreService

logger = logging.getLogger(__name__)


def build_batch_result(summary: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    """Normalize a GameOrchestrator summary so 'ok' is always a boolean success indicator."""
    failed = dict(summary.get("failed") or {})
    succeeded = list(summary.get("ok") or [])
    skipped = list(summary.get("skipped") or [])
    return {
        **extra,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "ok": not failed,
    }


def _require_single_game_id(selection: str, game_id: str | None) -> list[str] | None:
    """Validate that selection='single' supplies a non-empty game_id before running source jobs."""
    if selection == "single":
        cleaned = (game_id or "").strip()
        if not cleaned:
            raise ApiError(422, "missing_game_id", "'game_id' is required when selection='single'.")
        return [cleaned]
    return None


def compute_etag(payload: Any) -> str:
    """Compute a quoted strong SHA-256 ETag over canonical JSON content."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    return f'"{digest}"'


def matches_etag(if_none_match: str | None, etag: str) -> bool:
    """Return True when the client's If-None-Match header matches etag (or '*')."""
    if not if_none_match:
        return False
    target_bare = etag.strip().removeprefix("W/").strip().strip('"')
    for part in if_none_match.split(","):
        cleaned = part.strip()
        if cleaned == "*":
            return True
        candidate_bare = cleaned.removeprefix("W/").strip().strip('"')
        if candidate_bare == target_bare:
            return True
    return False


def parse_timestamp_value(raw: Any) -> float | None:
    """Parse an ISO-8601 string or epoch numeric timestamp into Unix epoch seconds."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    iso_candidate = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.timestamp()
    except ValueError:
        return None


def parse_updated_since(raw: str | None) -> float | None:
    """Parse an ?updated_since= query string into Unix seconds, raising 422 on invalid input."""
    if raw is None or not raw.strip():
        return None
    parsed = parse_timestamp_value(raw)
    if parsed is None:
        raise ApiError(
            422,
            "invalid_timestamp",
            f"Invalid updated_since timestamp '{raw}': expected ISO-8601 or Unix epoch.",
        )
    return parsed


def require_source_app(
    source_id: str,
    *,
    registry: dict[str, SourcePlugin] | None = None,
    manager_getter: Callable[[str], SourceApp | None] | None = None,
) -> tuple[str, SourcePlugin, SourceApp]:
    """Resolve normalized (source_id, SourcePlugin, SourceApp) or raise ApiError 404."""
    reg = _registry if registry is None else registry
    getter = get_plugin_managers if manager_getter is None else manager_getter
    clean_source = source_id.strip().lower()
    plugin = reg.get(clean_source)
    app = getter(clean_source) if plugin is not None else None
    if plugin is None or app is None or not app.game_manager:
        raise ApiError(404, "source_not_found", f"Platform source '{source_id}' not found.")
    return clean_source, plugin, app


def read_manifest_map(game_manager: Any, *, reload: bool = False) -> dict[str, dict[str, Any]]:
    """Read and normalize manifest entries keyed by game_id for one game manager."""
    if reload and hasattr(game_manager, "_load_manifest_data"):
        raw_manifest = game_manager._load_manifest_data()
    else:
        raw_manifest = getattr(game_manager, "manifest", None)
    return normalize_manifest_data(raw_manifest)


def _manifest_updated_at(game_manager: Any, entries: dict[str, dict[str, Any]]) -> str | None:
    """Return latest timestamp string observed across manifest entries or manifest file mtime."""
    best_ts: float | None = None
    best_str: str | None = None
    for entry in entries.values():
        for key in ("updated_at", "synced_at", "last_synced_at", "added_at"):
            val = entry.get(key)
            parsed = parse_timestamp_value(val)
            if parsed is not None and (best_ts is None or parsed > best_ts):
                best_ts = parsed
                best_str = str(val)
    if best_str is not None:
        return best_str
    manifest_path = getattr(getattr(game_manager, "config", None), "manifest_path", None)
    if manifest_path is not None:
        p = Path(manifest_path)
        if p.is_file():
            return datetime.fromtimestamp(p.stat().st_mtime).astimezone().isoformat()
    return None


def build_source_metadata(source_id: str, plugin: SourcePlugin | None) -> dict[str, str]:
    """Return canonical source naming and manifest grouping metadata for API clients."""
    source_name = str(getattr(plugin, "source_name", "") or "").strip() if plugin else ""
    if not source_name:
        source_name = source_id.title()

    platform_id = str(getattr(plugin, "platform_id", "") or "").strip() if plugin else ""
    platform_name = str(getattr(plugin, "platform_name", "") or "").strip() if plugin else ""
    if not platform_name:
        platform_name = "Windows"

    manifest_key = f"{platform_id}_{source_id}".lower() if platform_id else f"{platform_name.lower()}_{source_id}"

    return {
        "source_id": source_id,
        "source_name": source_name,
        "platform_id": platform_id,
        "platform_name": platform_name,
        "manifest_key": manifest_key,
    }


def collect_sources(
    *,
    reload: bool = False,
    registry: dict[str, SourcePlugin] | None = None,
    manager_getter: Callable[[str], SourceApp | None] | None = None,
) -> list[dict[str, Any]]:
    """Collect configured enabled sources and manifest game counts."""
    reg = _registry if registry is None else registry
    getter = get_plugin_managers if manager_getter is None else manager_getter
    sources: list[dict[str, Any]] = []
    for source_id, plugin in reg.items():
        if not getattr(plugin, "enabled", True):
            continue
        app = getter(source_id)
        if not app or not app.game_manager:
            continue
        entries = read_manifest_map(app.game_manager, reload=reload)
        meta = build_source_metadata(source_id, plugin)
        caps = resolve_meta_capabilities(plugin if plugin is not None else app.game_manager.config)
        sources.append(
            {
                **meta,
                "game_count": len(entries),
                "has_metadata": caps.has_metadata,
                "has_media": caps.has_media,
                "auto_sync": bool(getattr(app.game_manager.config, "auto_sync", False)),
                "updated_at": _manifest_updated_at(app.game_manager, entries),
            }
        )
    return sources


def filter_entries_updated_since(
    entries: dict[str, dict[str, Any]],
    updated_since: float | None,
) -> dict[str, dict[str, Any]]:
    """Filter manifest entries to those modified at or after updated_since (Unix seconds)."""
    if updated_since is None:
        return entries
    filtered: dict[str, dict[str, Any]] = {}
    for gid, entry in entries.items():
        ts: float | None = None
        for key in ("updated_at", "synced_at", "last_synced_at", "added_at"):
            ts = parse_timestamp_value(entry.get(key))
            if ts is not None:
                break
        if ts is None or ts >= updated_since:
            filtered[gid] = entry
    return filtered


def collect_source_manifest(
    source_id: str,
    *,
    game_id: str | None = None,
    reload: bool = False,
    updated_since: float | None = None,
    registry: dict[str, SourcePlugin] | None = None,
    manager_getter: Callable[[str], SourceApp | None] | None = None,
) -> dict[str, Any]:
    """Collect manifest payload for a single source or a single game within that source."""
    clean_source, plugin, app = require_source_app(source_id, registry=registry, manager_getter=manager_getter)
    entries = read_manifest_map(app.game_manager, reload=reload)
    meta = build_source_metadata(clean_source, plugin)

    if game_id is not None:
        entry = entries.get(game_id)
        if entry is None:
            raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_source}' manifest.")
        selected = {game_id: entry}
    else:
        selected = filter_entries_updated_since(entries, updated_since)

    return {
        **meta,
        "total": len(selected),
        "updated_at": _manifest_updated_at(app.game_manager, selected),
        "entries": selected,
    }


def collect_manifest_entries(
    targets: list[dict[str, str]],
    *,
    reload: bool = False,
    registry: dict[str, SourcePlugin] | None = None,
    manager_getter: Callable[[str], SourceApp | None] | None = None,
) -> dict[str, Any]:
    """Look up manifest entries across targeted {source_id, game_id} pairs cleanly."""
    reg = _registry if registry is None else registry
    getter = get_plugin_managers if manager_getter is None else manager_getter
    grouped_cache: dict[str, tuple[SourcePlugin | None, dict[str, dict[str, Any]]]] = {}
    matched: list[dict[str, Any]] = []
    missing: list[dict[str, str]] = []

    for item in targets:
        g_src = (item.get("source_id") or "").strip().lower()
        g_id = (item.get("game_id") or "").strip()
        if not g_src or not g_id:
            continue

        if g_src not in grouped_cache:
            plugin = reg.get(g_src)
            if not plugin:
                grouped_cache[g_src] = (None, {})
            else:
                app = getter(g_src)
                entries = read_manifest_map(app.game_manager, reload=reload) if app and app.game_manager else {}
                grouped_cache[g_src] = (plugin, entries)

        plugin, entries = grouped_cache[g_src]
        if plugin is None or g_id not in entries:
            missing.append({"source_id": g_src, "game_id": g_id})
            continue

        meta = build_source_metadata(g_src, plugin)
        matched.append(
            {
                "source_id": g_src,
                "source_name": meta["source_name"],
                "platform_id": meta["platform_id"],
                "platform_name": meta["platform_name"],
                "manifest_key": meta["manifest_key"],
                "entry": entries[g_id],
            }
        )

    return {"entries": matched, "missing": missing}


def get_source_status(source_id: str) -> dict[str, Any]:
    """Return status breakdown and entries for a source via core.query.get_library_status."""
    clean_source, plugin, app = require_source_app(source_id)
    meta = build_source_metadata(clean_source, plugin)
    games = get_library_status(app.game_manager)
    counts: dict[str, int] = {
        "total": len(games),
        "installed": 0,
        "not_installed": 0,
        "missing_meta": 0,
        "updated": 0,
    }
    for game in games:
        states = set(game.get("status") or [])
        if "is_installed" in states:
            counts["installed"] += 1
        if "not_installed" in states:
            counts["not_installed"] += 1
        if "missing_metadata" in states:
            counts["missing_meta"] += 1
        if "has_update" in states:
            counts["updated"] += 1

    return {
        "source_id": clean_source,
        "source_name": meta["source_name"],
        "platform_id": meta["platform_id"],
        "platform_name": meta["platform_name"],
        "total": len(games),
        "counts": counts,
        "games": games,
    }


def get_source_ignores(source_id: str) -> dict[str, Any]:
    """List manual + generated ignores for source_id."""
    clean_source, _plugin, app = require_source_app(source_id)
    base_dir = getattr(app.game_manager, "base_dir", None)
    ignores = IgnoreService.get_ignores(clean_source, base_dir=base_dir) or {}
    return {"source_id": clean_source, "ignores": ignores, "total": len(ignores)}


def add_source_ignore(source_id: str, game_id: str, reason: str | None = None) -> dict[str, Any]:
    """Add a manual ignore for a game in source_id."""
    clean_source, _plugin, app = require_source_app(source_id)
    base_dir = getattr(app.game_manager, "base_dir", None)
    IgnoreService.add_manual_ignore(
        source_id=clean_source,
        game_id=game_id,
        reason=reason or "Manual ignore",
        game_mgr=app.game_manager,
        base_dir=base_dir,
    )
    event_broker.publish("manifest.updated", {"source_id": clean_source, "game_id": game_id})
    return get_source_ignores(clean_source)


def clear_source_ignores(source_id: str, *, include_manual: bool = False) -> dict[str, Any]:
    """Clear generated duplicates (or all ignores) for source_id."""
    clean_source, _plugin, app = require_source_app(source_id)
    base_dir = getattr(app.game_manager, "base_dir", None)
    IgnoreService.clear_ignores(
        source_id=clean_source,
        duplicates_only=not include_manual,
        base_dir=base_dir,
    )
    invalidate_ignores_cache(clean_source)
    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return get_source_ignores(clean_source)


def get_source_overrides(source_id: str) -> dict[str, Any]:
    """Return active overrides for source_id."""
    clean_source, _plugin, app = require_source_app(source_id)
    overrides = dict(getattr(app.game_manager, "overrides", None) or {})
    return {"source_id": clean_source, "overrides": overrides, "total": len(overrides)}


# -- Synchronous Job Callables (executed inside worker thread) --


def run_source_sync(source_id: str, *, game_id: str | None = None, force: bool = True) -> dict[str, Any]:
    """Synchronize manifest entries for a full source or single game."""
    clean_source, plugin, app = require_source_app(source_id)
    orch = get_game_orchestrator()
    if game_id:
        summary = orch.run_batch_game_operation(app.game_manager, "sync_game", game_ids=[game_id], plugin=plugin)
        event_broker.publish("manifest.updated", {"source_id": clean_source, "game_id": game_id})
        return build_batch_result(summary, source_id=clean_source, game_id=game_id)

    app.game_manager.sync_manifest(force_reload=force)
    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return {"ok": True, "source_id": clean_source, "game_count": len(app.game_manager.manifest or {})}


def run_source_auth(source_id: str) -> dict[str, Any]:
    """Authenticate against a platform provider using interactive web prompts."""
    clean_source, _plugin, app = require_source_app(source_id)
    ok = bool(app.game_manager.authenticate())
    return {"ok": ok, "source_id": clean_source}


def run_source_install(
    source_id: str,
    *,
    game_id: str | None = None,
    selection: str = "single",
    target_dir: str | None = None,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Install one, missing, or all games for source_id."""
    game_ids = _require_single_game_id(selection, game_id)
    clean_source, plugin, app = require_source_app(source_id)
    kwargs: dict[str, Any] = {"plugin": plugin}
    if target_dir:
        kwargs["target_root_dir"] = target_dir
    if extra_args:
        kwargs["extra_args"] = extra_args
    orch = get_game_orchestrator()
    summary = orch.run_batch_game_operation(
        app.game_manager,
        "install_game",
        game_ids=game_ids,
        missing=(selection == "missing"),
        all_games=(selection == "all"),
        **kwargs,
    )
    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return build_batch_result(summary, source_id=clean_source)


def run_source_update(
    source_id: str,
    *,
    game_id: str | None = None,
    selection: str = "single",
    updates: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Update one, outdated, or all games for source_id."""
    game_ids = _require_single_game_id(selection, game_id)
    clean_source, plugin, app = require_source_app(source_id)
    kwargs: dict[str, Any] = {"plugin": plugin, "updates": updates}
    if extra_args:
        kwargs["extra_args"] = extra_args
    orch = get_game_orchestrator()
    summary = orch.run_batch_game_operation(
        app.game_manager,
        "update_game",
        game_ids=game_ids,
        updated=(selection == "updated"),
        all_games=(selection == "all"),
        **kwargs,
    )
    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return build_batch_result(summary, source_id=clean_source)


def run_source_verify(
    source_id: str,
    *,
    game_id: str | None = None,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Verify file integrity for one or all installed games in source_id."""
    clean_source, plugin, app = require_source_app(source_id)
    kwargs: dict[str, Any] = {}
    if extra_args:
        kwargs["extra_args"] = extra_args
    orch = get_game_orchestrator()
    if game_id:
        summary = orch.run_batch_game_operation(
            app.game_manager,
            "verify_game",
            game_ids=[game_id],
            plugin=plugin,
            **kwargs,
        )
        return build_batch_result(summary, source_id=clean_source)
    summary = orch.run_all_game_operation(app.game_manager, "verify_game", plugin=plugin, **kwargs)
    return build_batch_result(summary, source_id=clean_source)


def run_source_move(
    source_id: str,
    *,
    game_id: str | None = None,
    selection: str = "single",
    target_dir: str,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Move one or all games to target_dir and relocate associated sidecars."""
    game_ids = _require_single_game_id(selection, game_id)
    clean_source, plugin, app = require_source_app(source_id)
    kwargs: dict[str, Any] = {"target_dir": target_dir, "plugin": plugin}
    if extra_args:
        kwargs["extra_args"] = extra_args
    orch = get_game_orchestrator()
    summary = orch.run_batch_game_operation(
        app.game_manager,
        "move_game",
        game_ids=game_ids,
        all_games=(selection == "all"),
        **kwargs,
    )
    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return build_batch_result(summary, source_id=clean_source)


def run_source_remove(
    source_id: str,
    *,
    game_id: str | None = None,
    selection: str = "single",
    delete_files: bool = False,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Uninstall one or all games in source_id."""
    game_ids = _require_single_game_id(selection, game_id)
    clean_source, plugin, app = require_source_app(source_id)
    kwargs: dict[str, Any] = {"delete_files": delete_files, "plugin": plugin}
    if extra_args:
        kwargs["extra_args"] = extra_args
    orch = get_game_orchestrator()
    summary = orch.run_batch_game_operation(
        app.game_manager,
        "remove_game",
        game_ids=game_ids,
        all_games=(selection == "all"),
        **kwargs,
    )
    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return build_batch_result(summary, source_id=clean_source)


def run_source_import(
    source_id: str,
    *,
    game_dir: str | None = None,
    game_root_dir: str | None = None,
    identifier: str | None = None,
    game_name: str | None = None,
) -> dict[str, Any]:
    """Import unmanaged local game folder(s) into source_id's manifest."""
    clean_source, _plugin, app = require_source_app(source_id)
    targets: list[dict[str, Any]] = []
    if game_dir:
        path = Path(game_dir)
        if not path.is_dir():
            return {"ok": False, "error": f"Game directory not found: {game_dir}"}
        targets.append({"game_dir": str(path), "identifier": identifier, "game_name": game_name})
    elif game_root_dir:
        root = Path(game_root_dir)
        if not root.is_dir():
            return {"ok": False, "error": f"Root directory not found: {game_root_dir}"}
        targets.extend({"game_dir": str(item)} for item in root.iterdir() if item.is_dir())
    else:
        return {"ok": False, "error": "Provide either game_dir or game_root_dir."}

    imported: list[str] = []
    failed: dict[str, str] = {}
    for target in targets:
        g_dir = target["game_dir"]
        try:
            imported_row = app.game_manager.import_game(
                g_dir,
                **{k: v for k, v in target.items() if k != "game_dir" and v is not None},
            )
            if imported_row:
                imported.append(g_dir)
            else:
                failed[g_dir] = "Import failed (check logs for details)."
        except Exception as exc:
            logger.error(f"Error importing {g_dir}: {exc}")
            failed[g_dir] = str(exc)

    event_broker.publish("manifest.updated", {"source_id": clean_source})
    return {"ok": not failed, "source_id": clean_source, "imported": imported, "failed": failed}
