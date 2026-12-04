import contextlib
import logging
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from game_box.app.errors import ApiError
from game_box.app.events import event_broker
from game_box.app.executor import _registry, get_meta_orchestrator
from game_box.app.services.sources_service import require_source_app
from game_box.core.base.models import (
    MEDIA_INFO_FILENAME,
    METADATA_INFO_FILENAME,
    METADATA_LIST_FIELDS,
    METADATA_SCORE_FIELDS,
    OVERRIDE_BOOL_ALL_FIELDS,
    normalize_asset_sources,
    normalize_linked_ids_map,
    normalize_override_media,
    normalize_source_order,
    normalize_str_list,
    normalize_web_links,
)
from game_box.core.orchestrators.meta import MetaOrchestrator
from game_box.core.query import get_game_status
from game_box.core.services.ignore_service import IgnoreService
from game_box.core.services.link_service import LinkService
from game_box.core.services.override_service import OverrideService
from game_box.core.utils import read_json

logger = logging.getLogger(__name__)


def _has_active_overrides(raw_ov: dict[str, Any] | None) -> bool:
    """Return True when raw_ov contains at least one active override field."""
    if not isinstance(raw_ov, dict):
        return False
    for key, val in raw_ov.items():
        if key == "media" and isinstance(val, dict):
            if normalize_override_media(val):
                return True
        elif key == "linked_ids" and isinstance(val, dict):
            if normalize_linked_ids_map(val):
                return True
        elif key in ("metadata_sources", "media_sources") and isinstance(val, list):
            if normalize_source_order(val):
                return True
        elif key in ("metadata", "extras") and isinstance(val, dict):
            if any(mv is not None for mv in val.values()):
                return True
        elif val is not None:
            return True
    return False


def resolve_link_summary(
    link_service: LinkService,
    source_id: str,
    game_id: str,
    manifest_game: dict[str, Any],
) -> tuple[str, dict[str, str], str]:
    """Resolve (global_id, linked_ids, match_status) from manifest entry and LinkService."""
    global_id = str(manifest_game.get("global_id") or "").strip()
    record = link_service.get_record(global_id) if global_id else None
    if record is None:
        record = link_service.find_by_source_game(source_id, game_id)
    if record is not None:
        gid = str(record.get("global_id") or global_id or "").strip()
        links = dict(record.get("linked_ids") or {})
        status = str(record.get("match_status") or "unlinked").strip() or "unlinked"
        return gid, links, status
    return global_id, {}, "unlinked"


def _resolve_link_info(
    base_dir: Path | None,
    source_id: str,
    game_id: str,
    manifest_game: dict[str, Any],
    meta_orch: Any = None,
) -> tuple[str | None, dict[str, str]]:
    """Resolve (global_id, derived_links) using shared LinkService."""
    orch = meta_orch or get_meta_orchestrator()
    link_service = getattr(orch, "link_service", None)
    if not isinstance(link_service, LinkService):
        resolved_base = Path(base_dir).resolve() if base_dir else Path.cwd()
        link_service = LinkService(resolved_base)

    gid, links, _status = resolve_link_summary(link_service, source_id, game_id, manifest_game)
    return (gid or None), links


def resolve_game_sidecar_dir(
    game_mgr: Any,
    game_id: str,
    manifest_game: dict[str, Any],
    catalog_game: dict[str, Any],
    kind: str,
    meta_orch: Any = None,
) -> Path | None:
    """Resolve the centralized or co-located directory for kind ('metadata' or 'media')."""
    raw_game_dir = manifest_game.get("game_dir") or catalog_game.get("game_dir") or ""
    game_dir = raw_game_dir if isinstance(raw_game_dir, (str, Path)) else ""
    raw_root = getattr(getattr(game_mgr, "config", None), f"{kind}_root_dir", None)
    root_dir = raw_root if isinstance(raw_root, (str, Path)) else None
    resolver_name = f"resolve_{kind}_dir"

    resolved_dir: Path | None = None
    with contextlib.suppress(Exception):
        resolver = getattr(meta_orch, resolver_name, None) if meta_orch is not None else None
        if not callable(resolver):
            resolver = getattr(MetaOrchestrator, resolver_name)
        resolved = resolver(game_id, game_dir=game_dir, **{f"{kind}_root_dir": root_dir})
        if isinstance(resolved, (str, Path)) and str(resolved):
            resolved_dir = Path(resolved)
    if resolved_dir is None:
        raw_sub = manifest_game.get(kind)
        raw_path = raw_sub.get(f"{kind}_dir") if isinstance(raw_sub, dict) else None
        if isinstance(raw_path, (str, Path)) and str(raw_path):
            resolved_dir = Path(raw_path)
    return resolved_dir


def read_sidecar_json(directory: Path | None, filename: str) -> dict[str, Any]:
    """Read a JSON sidecar file from directory when present, guarding against invalid payloads."""
    if directory is None:
        return {}
    info_file = directory / filename
    with contextlib.suppress(Exception):
        if not info_file.is_file():
            return {}
        data = read_json(info_file, default={})
        if isinstance(data, dict):
            return data
    return {}


def _restore_media_map_entries(
    removed_keys: set[str],
    current_paths: dict[str, Any],
    sidecar_paths: dict[str, Any],
    current_sources: dict[str, str],
    sidecar_sources: dict[str, str],
) -> None:
    """Restore removed media map keys and provenance from sidecar, or drop stale override keys."""
    for key in removed_keys:
        if sidecar_paths.get(key):
            current_paths[key] = sidecar_paths[key]
        else:
            current_paths.pop(key, None)
        if sidecar_sources.get(key):
            current_sources[key] = sidecar_sources[key]
        else:
            current_sources.pop(key, None)


def restore_cleared_overrides_from_sidecars(
    game_mgr: Any,
    game_id: str,
    prev_overrides: dict[str, Any],
    new_overrides: dict[str, Any],
    meta_orch: Any = None,
) -> None:
    """Restore manifest metadata/media fields cleared from overrides back to sidecar defaults."""
    manifest_game = game_mgr.get_manifest_game(game_id)
    if not isinstance(manifest_game, dict) or not hasattr(game_mgr, "_update_manifest_game"):
        return

    catalog_game = game_mgr.get_catalog_game(game_id) or {}
    orch = meta_orch or get_meta_orchestrator()

    prev_meta = dict(prev_overrides.get("metadata") or {}) if isinstance(prev_overrides.get("metadata"), dict) else {}
    new_meta = dict(new_overrides.get("metadata") or {}) if isinstance(new_overrides.get("metadata"), dict) else {}
    removed_meta_keys = set(prev_meta) - set(new_meta)
    prev_web_links = normalize_web_links(prev_meta.get("links"))
    new_web_links = normalize_web_links(new_meta.get("links"))
    removed_web_link_keys = set(prev_web_links) - set(new_web_links)

    prev_media = normalize_override_media(prev_overrides.get("media"))
    new_media = normalize_override_media(new_overrides.get("media"))
    removed_img_slots = set(prev_media.get("image_paths") or {}) - set(new_media.get("image_paths") or {})
    removed_vid_keys = set(prev_media.get("video_paths") or {}) - set(new_media.get("video_paths") or {})
    removed_manual = bool(prev_media.get("manual_path")) and not new_media.get("manual_path")
    removed_music = bool(prev_media.get("music_path")) and not new_media.get("music_path")
    removed_bool_keys = [bk for bk in OVERRIDE_BOOL_ALL_FIELDS if bk in prev_overrides and bk not in new_overrides]
    removed_config_keys = [
        ck for ck in ("config_app_path", "config_app_arguments") if ck in prev_overrides and ck not in new_overrides
    ]
    removed_catalog_scalar_keys = [
        sk
        for sk in ("dosbox_config_path", "dosbox_version_path", "status", "progress")
        if sk in prev_overrides and sk not in new_overrides
    ]
    removed_meta_prov_keys = [
        pk for pk in ("metadata_source", "metadata_id") if pk in prev_overrides and pk not in new_overrides
    ]
    removed_media_prov_keys = [
        pk for pk in ("media_source", "media_id") if pk in prev_overrides and pk not in new_overrides
    ]

    if not (
        removed_meta_keys
        or removed_web_link_keys
        or removed_img_slots
        or removed_vid_keys
        or removed_manual
        or removed_music
        or removed_bool_keys
        or removed_config_keys
        or removed_catalog_scalar_keys
        or removed_meta_prov_keys
        or removed_media_prov_keys
    ):
        return

    updates: dict[str, Any] = {}
    for bk in removed_bool_keys:
        updates[bk] = bool(catalog_game.get(bk, False))
    for sk in removed_catalog_scalar_keys:
        if not manifest_game.get("is_installed") or sk in ("status", "progress"):
            updates[sk] = str(catalog_game.get(sk) or "")
    if not manifest_game.get("is_installed"):
        for ck in removed_config_keys:
            updates[ck] = str(catalog_game.get(ck) or "")
    if (removed_meta_keys or removed_web_link_keys or removed_meta_prov_keys) and "metadata" in manifest_game:
        metadata_dir = resolve_game_sidecar_dir(
            game_mgr, game_id, manifest_game, catalog_game, "metadata", meta_orch=orch
        )
        meta_sidecar = read_sidecar_json(metadata_dir, METADATA_INFO_FILENAME)
        for pk in removed_meta_prov_keys:
            updates[pk] = str(meta_sidecar.get(pk) or "")
        meta_dict = dict(manifest_game.get("metadata") or {})
        raw_fs = meta_dict.get("field_sources")
        field_sources = dict(raw_fs) if isinstance(raw_fs, dict) else {}
        side_fs = meta_sidecar.get("field_sources") if isinstance(meta_sidecar.get("field_sources"), dict) else {}
        for mk in removed_meta_keys:
            if mk == "links":
                continue
            if mk in meta_sidecar and meta_sidecar.get(mk) is not None and meta_sidecar.get(mk) != "":
                meta_dict[mk] = meta_sidecar[mk]
            elif mk in METADATA_LIST_FIELDS:
                meta_dict[mk] = []
            elif mk in METADATA_SCORE_FIELDS:
                meta_dict[mk] = None
            else:
                meta_dict.pop(mk, None)
            if mk in side_fs and side_fs.get(mk):
                field_sources[mk] = side_fs[mk]
            else:
                field_sources.pop(mk, None)

        if removed_web_link_keys:
            side_links = normalize_web_links(meta_sidecar.get("links"))
            cur_links = normalize_web_links(meta_dict.get("links"))
            for lk in removed_web_link_keys:
                if lk in side_links:
                    cur_links[lk] = side_links[lk]
                else:
                    cur_links.pop(lk, None)
            cur_links.update(new_web_links)
            meta_dict["links"] = cur_links
            if new_web_links:
                field_sources["links"] = "override"
            elif "links" in side_fs and side_fs.get("links"):
                field_sources["links"] = side_fs["links"]
            else:
                field_sources.pop("links", None)

        if field_sources:
            meta_dict["field_sources"] = field_sources
        else:
            meta_dict.pop("field_sources", None)
        updates["metadata"] = meta_dict

    if (removed_img_slots or removed_vid_keys or removed_manual or removed_music or removed_media_prov_keys) and (
        "media" in manifest_game
    ):
        media_dir = resolve_game_sidecar_dir(game_mgr, game_id, manifest_game, catalog_game, "media", meta_orch=orch)
        media_sidecar = read_sidecar_json(media_dir, MEDIA_INFO_FILENAME)
        for pk in removed_media_prov_keys:
            updates[pk] = str(media_sidecar.get(pk) or "")
        media_dict = dict(manifest_game.get("media") or {})
        imgs = dict(media_dict.get("image_paths") or {})
        vids = dict(media_dict.get("video_paths") or {})
        side_imgs = media_sidecar.get("image_paths") if isinstance(media_sidecar.get("image_paths"), dict) else {}
        side_vids = media_sidecar.get("video_paths") if isinstance(media_sidecar.get("video_paths"), dict) else {}
        cur_as = normalize_asset_sources(media_dict.get("asset_sources"))
        side_as = normalize_asset_sources(media_sidecar.get("asset_sources"))

        _restore_media_map_entries(removed_img_slots, imgs, side_imgs, cur_as["image_paths"], side_as["image_paths"])
        _restore_media_map_entries(removed_vid_keys, vids, side_vids, cur_as["video_paths"], side_as["video_paths"])

        if removed_manual:
            if media_sidecar.get("manual_path"):
                media_dict["manual_path"] = media_sidecar["manual_path"]
            else:
                media_dict.pop("manual_path", None)
            cur_as["manual_path"] = side_as["manual_path"]

        if removed_music:
            if media_sidecar.get("music_path"):
                media_dict["music_path"] = media_sidecar["music_path"]
            else:
                media_dict.pop("music_path", None)
            cur_as["music_path"] = side_as["music_path"]

        media_dict["image_paths"] = imgs
        media_dict["video_paths"] = vids
        media_dict["asset_sources"] = cur_as
        updates["media"] = media_dict

    if updates or (manifest_game.get("is_installed") and removed_config_keys):
        game_mgr._update_manifest_game(
            manifest_game,
            updates=updates,
            write_sidecars=False,
            save_manifest=True,
        )


def build_media_url(source_id: str, game_id: str, image_type: str) -> str:
    """Build a URL-encoded /api/v1/media route for arbitrary source_id and game_id values."""
    src_q = urllib.parse.quote(str(source_id), safe="")
    gid_q = urllib.parse.quote(str(game_id), safe="")
    slot_q = urllib.parse.quote(str(image_type), safe="")
    return f"/api/v1/media/{src_q}/{gid_q}/{slot_q}"


def _open_local_directory(target_dir: Path) -> None:
    """Open an existing local directory in the host OS file explorer cleanly."""
    if sys.platform.startswith("win") and hasattr(os, "startfile"):
        os.startfile(str(target_dir))  # type: ignore[attr-defined]
        return
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(target_dir)])
        return
    subprocess.Popen(["xdg-open", str(target_dir)])


def list_games(
    *,
    source_id: str | None = None,
    q: str | None = None,
    state: str | None = None,
    installed: bool | None = None,
    ignored: bool | None = None,
    missing_meta: bool | None = None,
    missing_media: bool | None = None,
    has_update: bool | None = None,
    sort: str = "game_name",
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """List paginated games matching query, source_id, and status filters."""
    source_filter = source_id.strip().lower() if source_id else None
    if source_filter and source_filter not in _registry:
        raise ApiError(404, "source_not_found", f"Platform source '{source_id}' not found.")

    q_lower = q.strip().lower() if q else ""
    items: list[dict[str, Any]] = []

    for g_src, plugin in _registry.items():
        if not getattr(plugin, "enabled", True):
            continue
        if source_filter and g_src != source_filter:
            continue

        _clean_src, _plugin, app = require_source_app(g_src)
        game_mgr = app.game_manager
        base_dir = getattr(game_mgr, "base_dir", None)
        catalog_data = game_mgr.catalog or {}
        manifest_data = game_mgr.manifest or {}
        ignores = IgnoreService.get_ignores(g_src, base_dir=base_dir) or {}
        meta_orch = app.meta_orchestrator or get_meta_orchestrator()

        all_ids = set(catalog_data.keys()) | set(manifest_data.keys()) | set(ignores.keys())
        for g_id in all_ids:
            catalog_game = catalog_data.get(g_id) or {}
            manifest_game = manifest_data.get(g_id) or {}
            ignore_entry = ignores.get(g_id)
            is_ignored = ignore_entry is not None

            if ignored is True and not is_ignored:
                continue
            if ignored is False and is_ignored:
                continue
            if state == "ignored" and not is_ignored:
                continue

            fallback_ignored_name = ignore_entry.get("game_name") if isinstance(ignore_entry, dict) else g_id
            game_name = str(
                manifest_game.get("game_name") or catalog_game.get("game_name") or fallback_ignored_name or g_id
            )
            if q_lower and q_lower not in game_name.lower() and q_lower not in str(g_id).lower():
                continue

            states = ["ignored"] if is_ignored else get_game_status(catalog_game, manifest_game)
            raw_ov = game_mgr._get_overrides(g_id)
            has_overrides = _has_active_overrides(raw_ov)
            if has_overrides and "has_overrides" not in states:
                states.append("has_overrides")

            is_installed = "is_installed" in states
            is_missing_meta = "missing_metadata" in states or not bool(manifest_game.get("metadata"))
            media_obj = manifest_game.get("media") if isinstance(manifest_game.get("media"), dict) else {}
            imgs = media_obj.get("image_paths") if isinstance(media_obj.get("image_paths"), dict) else {}
            is_missing_media = not any(imgs.values())
            is_has_update = "has_update" in states

            if state and state not in states:
                continue
            if installed is not None and is_installed != installed:
                continue
            if missing_meta is not None and is_missing_meta != missing_meta:
                continue
            if missing_media is not None and is_missing_media != missing_media:
                continue
            if has_update is not None and is_has_update != has_update:
                continue

            global_id, derived_links = _resolve_link_info(base_dir, g_src, g_id, manifest_game, meta_orch=meta_orch)
            metadata = manifest_game.get("metadata") if isinstance(manifest_game.get("metadata"), dict) else {}

            items.append(
                {
                    "source_id": g_src,
                    "source_name": getattr(plugin, "source_name", g_src.title()),
                    "platform_id": getattr(plugin, "platform_id", ""),
                    "platform_name": getattr(plugin, "platform_name", "Windows"),
                    "game_id": g_id,
                    "global_id": global_id,
                    "game_name": game_name,
                    "is_installed": is_installed,
                    "is_ignored": is_ignored,
                    "has_metadata": not is_missing_meta,
                    "has_media": not is_missing_media,
                    "has_overrides": has_overrides,
                    "states": states,
                    "developers": normalize_str_list(metadata.get("developers")),
                    "publishers": normalize_str_list(metadata.get("publishers")),
                    "release_date": metadata.get("release_date") or "",
                    "install_size_bytes": manifest_game.get("install_size_bytes"),
                    "added_at": manifest_game.get("added_at") or "",
                    "linked_ids": derived_links,
                    "cover_url": build_media_url(g_src, g_id, "cover"),
                    "hero_url": build_media_url(g_src, g_id, "hero"),
                }
            )

    if sort == "added_at":
        items.sort(key=lambda item: (str(item.get("added_at") or ""), item["game_name"].lower()), reverse=True)
    elif sort == "source":
        items.sort(key=lambda item: ((item["source_name"] or item["source_id"]).lower(), item["game_name"].lower()))
    else:
        items.sort(key=lambda item: item["game_name"].lower())

    total = len(items)
    return items[offset : offset + limit], total


def get_game_detail(source_id: str, game_id: str) -> dict[str, Any]:
    """Return complete resolved game record (manifest, catalog, overrides, links, media URLs)."""
    clean_src, plugin, app = require_source_app(source_id)
    game_mgr = app.game_manager
    base_dir = getattr(game_mgr, "base_dir", None)
    meta_orch = app.meta_orchestrator or get_meta_orchestrator()

    manifest_game = game_mgr.get_manifest_game(game_id)
    catalog_game = game_mgr.get_catalog_game(game_id)
    ignores = IgnoreService.get_ignores(clean_src, base_dir=base_dir) or {}
    is_ignored = str(game_id) in ignores

    if manifest_game is None and catalog_game is None and not is_ignored:
        raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_src}'.")

    manifest_dict = dict(manifest_game) if isinstance(manifest_game, dict) else None
    catalog_dict = dict(catalog_game) if isinstance(catalog_game, dict) else None
    overrides_data = OverrideService.get_overrides(clean_src, game_id, base_dir=base_dir) or {}

    global_id, derived_links = _resolve_link_info(
        base_dir,
        clean_src,
        game_id,
        manifest_dict or {},
        meta_orch=meta_orch,
    )
    link_overrides = normalize_linked_ids_map(overrides_data.get("linked_ids"))
    effective_links = {**derived_links, **link_overrides}

    states = ["ignored"] if is_ignored else get_game_status(catalog_dict or {}, manifest_dict or {})
    if _has_active_overrides(overrides_data) and "has_overrides" not in states:
        states.append("has_overrides")

    ignore_entry = ignores.get(str(game_id))
    fallback_name = ignore_entry.get("game_name") if isinstance(ignore_entry, dict) else None
    game_name = str(
        (manifest_dict or {}).get("game_name") or (catalog_dict or {}).get("game_name") or fallback_name or game_id
    )

    return {
        "source_id": clean_src,
        "source_name": getattr(plugin, "source_name", clean_src.title()),
        "platform_id": getattr(plugin, "platform_id", ""),
        "platform_name": getattr(plugin, "platform_name", "Windows"),
        "game_id": game_id,
        "game_name": game_name,
        "manifest": manifest_dict,
        "catalog": catalog_dict,
        "overrides": overrides_data,
        "effective_links": effective_links,
        "derived_links": derived_links,
        "link_overrides": link_overrides,
        "global_id": global_id,
        "states": states,
        "is_installed": "is_installed" in states,
        "is_ignored": is_ignored,
        "cover_url": build_media_url(clean_src, game_id, "cover"),
        "hero_url": build_media_url(clean_src, game_id, "hero"),
    }


def launch_game(source_id: str, game_id: str) -> bool:
    """Launch a single game directly without blocking the background job queue."""
    clean_src, _plugin, app = require_source_app(source_id)
    if app.game_manager.get_manifest_game(game_id) is None:
        raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_src}'.")
    return bool(app.game_manager.launch_game(game_id))


def ignore_game(source_id: str, game_id: str, *, reason: str | None = None) -> dict[str, Any]:
    """Manually ignore a game and publish manifest.updated event."""
    clean_src, _plugin, app = require_source_app(source_id)
    base_dir = getattr(app.game_manager, "base_dir", None)
    IgnoreService.add_manual_ignore(
        source_id=clean_src,
        game_id=game_id,
        reason=reason or "Manual ignore",
        game_mgr=app.game_manager,
        base_dir=base_dir,
    )
    event_broker.publish("manifest.updated", {"source_id": clean_src, "game_id": game_id})
    return {"status": "ignored", "source_id": clean_src, "game_id": game_id}


def unignore_game(source_id: str, game_id: str) -> dict[str, Any]:
    """Remove manual ignore entry for a game and publish manifest.updated event."""
    clean_src, _plugin, app = require_source_app(source_id)
    base_dir = getattr(app.game_manager, "base_dir", None)
    removed = bool(
        IgnoreService.remove_manual_ignore(
            source_id=clean_src,
            game_id=game_id,
            game_mgr=app.game_manager,
            base_dir=base_dir,
        )
    )
    if not removed:
        raise ApiError(404, "ignore_not_found", f"Game '{game_id}' is not ignored in '{clean_src}'.")
    event_broker.publish("manifest.updated", {"source_id": clean_src, "game_id": game_id})
    return {"status": "unignored", "source_id": clean_src, "game_id": game_id}


def open_game_directory(source_id: str, game_id: str, target: str) -> Path:
    """Resolve and open a game's metadata, media, or installation directory."""
    _clean_src, _plugin, app = require_source_app(source_id)
    clean_target = target.strip().lower()
    if clean_target not in ("metadata", "media", "game"):
        raise ApiError(422, "invalid_target", "Directory target must be 'metadata', 'media', or 'game'.")

    game_mgr = app.game_manager
    manifest_game = game_mgr.get_manifest_game(game_id) or {}
    catalog_game = game_mgr.get_catalog_game(game_id) or {}
    meta_orch = app.meta_orchestrator or get_meta_orchestrator()

    target_dir: Path | None = None
    if clean_target == "game":
        raw_dir = manifest_game.get("game_dir") or catalog_game.get("game_dir")
        target_dir = Path(raw_dir) if raw_dir else None
    else:
        target_dir = resolve_game_sidecar_dir(
            game_mgr,
            game_id,
            manifest_game,
            catalog_game,
            clean_target,
            meta_orch=meta_orch,
        )

    if target_dir is None:
        raise ApiError(404, "directory_not_configured", f"No {clean_target} directory configured.")
    if not target_dir.is_dir():
        raise ApiError(404, "directory_not_found", f"Directory does not exist yet: {target_dir}")

    _open_local_directory(target_dir)
    return target_dir


def patch_game_overrides(source_id: str, game_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    """Merge structured JSON override updates cleanly and return refreshed game detail."""
    clean_src, _plugin, app = require_source_app(source_id)
    game_mgr = app.game_manager
    base_dir = getattr(game_mgr, "base_dir", None)

    if game_mgr.get_manifest_game(game_id) is None and game_mgr.get_catalog_game(game_id) is None:
        raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_src}'.")

    _clear_when_blank_fields = {
        "game_name",
        "application_path",
        "config_app_path",
        "dosbox_config_path",
        "dosbox_version_path",
        "metadata_source",
        "metadata_id",
        "media_source",
        "media_id",
        "status",
        "progress",
    }
    clean_updates: dict[str, Any] = {}
    for key, val in updates.items():
        if val is not None:
            if key in ("metadata_sources", "media_sources") and isinstance(val, list):
                clean_updates[key] = normalize_source_order(val)
            elif key == "linked_ids" and isinstance(val, dict):
                clean_updates[key] = normalize_linked_ids_map(val)
            elif key in _clear_when_blank_fields and isinstance(val, str):
                stripped = val.strip()
                clean_updates[key] = stripped if stripped else None
            else:
                clean_updates[key] = val

    if clean_updates:
        prev_overrides = OverrideService.get_overrides(clean_src, game_id, base_dir=base_dir) or {}
        merged_overrides = OverrideService.set_override(
            source_id=clean_src,
            game_id=game_id,
            overrides_dict=clean_updates,
            game_mgr=game_mgr,
            base_dir=base_dir,
            replace=False,
        )
        restore_cleared_overrides_from_sidecars(
            game_mgr,
            game_id,
            prev_overrides,
            merged_overrides or {},
            meta_orch=app.meta_orchestrator,
        )
        event_broker.publish("overrides.updated", {"source_id": clean_src, "game_id": game_id})

    return get_game_detail(clean_src, game_id)


def delete_game_overrides(source_id: str, game_id: str, *, fields: list[str] | None = None) -> dict[str, Any]:
    """Remove all or selected override fields for a game and return refreshed detail."""
    clean_src, _plugin, app = require_source_app(source_id)
    game_mgr = app.game_manager
    base_dir = getattr(game_mgr, "base_dir", None)

    if game_mgr.get_manifest_game(game_id) is None and game_mgr.get_catalog_game(game_id) is None:
        raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_src}'.")

    prev_overrides = OverrideService.get_overrides(clean_src, game_id, base_dir=base_dir) or {}
    OverrideService.remove_override(
        source_id=clean_src,
        game_id=game_id,
        fields=fields,
        game_mgr=game_mgr,
        base_dir=base_dir,
    )
    remaining_overrides = OverrideService.get_overrides(clean_src, game_id, base_dir=base_dir) or {}
    restore_cleared_overrides_from_sidecars(
        game_mgr,
        game_id,
        prev_overrides,
        remaining_overrides,
        meta_orch=app.meta_orchestrator,
    )
    event_broker.publish("overrides.updated", {"source_id": clean_src, "game_id": game_id})
    return get_game_detail(clean_src, game_id)


def update_game_links(
    source_id: str,
    game_id: str,
    *,
    links: dict[str, str] | None = None,
    merge: bool = True,
    force_rederive: bool = False,
) -> dict[str, Any]:
    """Update or re-derive cross-source links for a single game cleanly."""
    clean_src, plugin, app = require_source_app(source_id)
    game_mgr = app.game_manager
    manifest_entry = game_mgr.get_manifest_game(game_id)
    if manifest_entry is None:
        raise ApiError(404, "game_not_found", f"Game '{game_id}' not found in '{clean_src}' manifest.")

    meta_orch = app.meta_orchestrator or get_meta_orchestrator()
    cleaned_links = normalize_linked_ids_map(links) if links else {}
    global_id = str(manifest_entry.get("global_id") or "").strip()

    if cleaned_links and global_id:
        if merge:
            meta_orch.link_service.merge_links(
                global_id,
                cleaned_links,
                source_id=clean_src,
                game_name=str(manifest_entry.get("game_name") or ""),
                match_status="linked",
                overwrite=True,
            )
        else:
            meta_orch.link_service.set_links(
                global_id,
                cleaned_links,
                source_id=clean_src,
                game_name=str(manifest_entry.get("game_name") or ""),
                preserve_native=True,
            )

    if force_rederive or not cleaned_links:
        items = [
            {
                "manifest_entry": manifest_entry,
                "catalog_entry": game_mgr.get_catalog_game(game_id),
                "override_entry": game_mgr._get_overrides(game_id),
            }
        ]
        meta_orch.resolve_links_batch(
            items,
            metadata_sources=getattr(plugin, "metadata_managers", None),
            media_sources=getattr(plugin, "media_managers", None),
            force_rederive=force_rederive,
        )

    event_broker.publish("manifest.updated", {"source_id": clean_src, "game_id": game_id})
    return get_game_detail(clean_src, game_id)
