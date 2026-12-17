import asyncio
import contextlib
import html
import logging
import re
import threading
import urllib.parse
from collections import OrderedDict
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from game_box.app.events import event_broker
from game_box.app.executor import _registry, executor, get_meta_orchestrator, get_plugin_managers
from game_box.app.services.games_service import (
    _has_active_overrides,
    build_media_url,
    read_sidecar_json,
    resolve_game_sidecar_dir,
    restore_cleared_overrides_from_sidecars,
)
from game_box.app.services.games_service import (
    resolve_link_summary as _resolve_link_info,
)
from game_box.core.base.config import (
    BASE_DIR,
    META_GROUP_TITLES,
    META_SCOPE_SPECS,
    PLATFORM_META_IMPORT_SCOPES,
    MetaCapabilities,
    resolve_meta_capabilities,
)
from game_box.core.base.models import (
    CONFIG_BAT_FILENAME,
    IMAGE_ASSET_SLOTS,
    MEDIA_INFO_FILENAME,
    METADATA_INFO_FILENAME,
    METADATA_LIST_FIELDS,
    METADATA_SCORE_FIELDS,
    OVERRIDE_BOOL_FIELDS,
    WEB_LINK_KEYS,
    _as_opt_nonneg_int,
    canonicalize_link_key,
    normalize_asset_sources,
    normalize_linked_ids_map,
    normalize_override_media,
    normalize_score,
    normalize_source_order,
    normalize_str_list,
    normalize_web_links,
)
from game_box.core.base.ui import BaseUI, build_meta_options
from game_box.core.mixins.hooks import HookMixin
from game_box.core.plugin import SourcePlugin
from game_box.core.query import get_game_status, normalize_ignores_map
from game_box.core.registry import create_web_ui
from game_box.core.services.ignore_service import IgnoreService
from game_box.core.services.link_service import LinkService
from game_box.core.services.override_service import OverrideService

logger = logging.getLogger(__name__)

pages_router: APIRouter = APIRouter()
templates: Jinja2Templates = Jinja2Templates(directory=Path(__file__).resolve().parents[4] / "web" / "templates")
templates.env.filters["url_segment"] = lambda val: urllib.parse.quote(str(val or ""), safe="")
registry: dict[str, SourcePlugin] = _registry

PAGE_SIZE: int = 24
_MAX_LINK_SERVICE_CACHE: int = 16
_link_service_cache: OrderedDict[Path, LinkService] = OrderedDict()
_link_service_cache_lock: threading.Lock = threading.Lock()


def clear_link_service_cache() -> None:
    """Clear the cached per-base_dir LinkService instances (mainly for test isolation)."""
    with _link_service_cache_lock:
        _link_service_cache.clear()


def _get_link_service(base_dir: Path | None = None) -> LinkService:
    """Return a shared, thread-safe LinkService for base_dir, reusing MetaOrchestrator when on BASE_DIR."""
    resolved = Path(base_dir).resolve() if base_dir is not None else Path(BASE_DIR).resolve()
    if resolved == Path(BASE_DIR).resolve():
        meta_orch = get_meta_orchestrator()
        meta_link_service = getattr(meta_orch, "link_service", None)
        if isinstance(meta_link_service, LinkService) and meta_link_service.base_dir.resolve() == resolved:
            return meta_link_service

    with _link_service_cache_lock:
        cached = _link_service_cache.get(resolved)
        if cached is not None:
            _link_service_cache.move_to_end(resolved)
            return cached
        service = LinkService(resolved)
        _link_service_cache[resolved] = service
        while len(_link_service_cache) > _MAX_LINK_SERVICE_CACHE:
            _link_service_cache.popitem(last=False)
        return service


# -- UTILITIES --


def _flatten_override_entry(raw_ov: dict[str, Any] | None) -> dict[str, Any]:
    """Flatten root override fields and nested metadata/media/linked_ids fields into one lookup dict."""
    if not isinstance(raw_ov, dict):
        return {}
    flat: dict[str, Any] = {}
    for key, val in raw_ov.items():
        if key == "metadata" and isinstance(val, dict):
            for mk, mv in val.items():
                if mv is None:
                    continue
                if mk == "links" and isinstance(mv, dict):
                    for lk, lv in normalize_web_links(mv).items():
                        flat[f"web_link_{lk}"] = lv
                elif mk in METADATA_LIST_FIELDS:
                    items = normalize_str_list(mv)
                    if items:
                        flat[mk] = "; ".join(items)
                else:
                    flat[mk] = mv
        elif key == "media" and isinstance(val, dict):
            norm_media = normalize_override_media(val)
            for slot, path_val in (norm_media.get("image_paths") or {}).items():
                flat[f"media_image_{slot}"] = path_val
            for vkey, path_val in (norm_media.get("video_paths") or {}).items():
                flat[f"media_video_{vkey}"] = path_val
            for scalar_key in ("manual_path", "music_path"):
                if norm_media.get(scalar_key):
                    flat[f"media_{scalar_key}"] = norm_media[scalar_key]
        elif key == "linked_ids" and isinstance(val, dict):
            for prov, pid in normalize_linked_ids_map(val).items():
                flat[f"link_{prov}"] = pid
        elif key in ("metadata_sources", "media_sources") and isinstance(val, list):
            cleaned_order = normalize_source_order(val)
            if cleaned_order:
                flat[key] = cleaned_order
        elif key != "extras" and val is not None:
            flat[key] = val
    return flat


def format_ui_label(label: str) -> str:
    """Strips 'Bulk' prefix and converts BBCode-style tags to HTML safely."""
    cleaned = re.sub(r"(?i)\bbulk\s+", "", str(label or ""))
    escaped = html.escape(cleaned, quote=True)
    escaped = re.sub(r"\[dim\]", '<span class="opacity-50 font-normal">', escaped)
    escaped = re.sub(r"\[/dim\]", "</span>", escaped)
    escaped = re.sub(r"\[b\]", '<strong class="font-semibold">', escaped)
    escaped = re.sub(r"\[/b\]", "</strong>", escaped)
    return escaped


META_SECTION_ORDER: tuple[str, ...] = tuple(META_GROUP_TITLES[scope] for scope, _, _, _ in META_SCOPE_SPECS)


def group_operations(opts: list[dict[str, Any]]) -> dict[str, Any]:
    """Groups a flat option list into standard, meta section groups, and module groups."""
    standard: list[dict[str, Any]] = []
    raw_meta_groups: dict[str, list[dict[str, Any]]] = {}
    modules: dict[str, list[dict[str, Any]]] = {}
    for opt in opts:
        if not opt:
            continue
        group_name = opt.get("group")
        clean_opt: dict[str, Any] = {
            "label": format_ui_label(opt["label"]),
            "id": opt.get("id"),
            "command": opt.get("command"),
            "category": opt.get("category", "sync"),
        }
        if group_name in META_SECTION_ORDER:
            raw_meta_groups.setdefault(group_name, []).append(clean_opt)
        elif group_name:
            modules.setdefault(group_name, []).append(clean_opt)
        else:
            standard.append(clean_opt)
    meta_groups = {name: raw_meta_groups[name] for name in META_SECTION_ORDER if name in raw_meta_groups}
    return {
        "standard": standard,
        "meta_groups": meta_groups,
        "modules": modules,
    }


def _resolve_platform_opt(action_id: str, s_type: str) -> tuple[str, str]:
    """Maps a raw platform option ID to its executor command string and category."""
    mapping = {
        "opt_sync_manifest": (f"sync:{s_type}", "sync"),
        "opt_clear_ignores": (f"clear_ignores:{s_type}", "sync"),
        "opt_update_installed": (f"update:{s_type}", "update"),
        "opt_verify_installed": (f"verify:{s_type}", "verify"),
        "opt_auth": (f"auth:{s_type}", "auth"),
    }
    for scope, _, _, _ in META_SCOPE_SPECS:
        modes = ("download", "import") if scope in PLATFORM_META_IMPORT_SCOPES else ("download",)
        for mode in modes:
            for target in ("missing", "all"):
                mapping[f"opt_{scope}_{mode}_{target}"] = (f"{scope}_{mode}_{target}:{s_type}", "meta")
    return mapping.get(action_id, (f"action_callback:{s_type}:{action_id}", "sync"))


def _resolve_game_opt(action_id: str, s_type: str, g_id: str) -> tuple[str, str]:
    """Maps a raw game option ID to its executor command string and category."""
    mapping = {
        "opt_sync_game": (f"sync_game:{s_type}:{g_id}", "sync"),
        "opt_ignore_game": (f"ignore_game:{s_type}:{g_id}", "sync"),
        "opt_unignore_game": (f"unignore_game:{s_type}:{g_id}", "sync"),
        "opt_verify_game": (f"verify_game:{s_type}:{g_id}", "verify"),
        "opt_remove_game": (f"remove_game:{s_type}:{g_id}", "remove"),
        "opt_install_game": (f"install_game:{s_type}:{g_id}", "install"),
        "opt_launch_game": (f"launch_game:{s_type}:{g_id}", "launch"),
        "opt_move_game": (f"move_game:{s_type}:{g_id}", "move"),
        "opt_update_game": (f"update_game:{s_type}:{g_id}", "update"),
    }
    for scope, _, _, _ in META_SCOPE_SPECS:
        for mode in ("download", "import"):
            mapping[f"opt_{scope}_{mode}_game"] = (f"{scope}_{mode}_game:{s_type}:{g_id}", "meta")
    return mapping.get(action_id, (f"action_callback:{s_type}:{action_id}:{g_id}", "sync"))


# -- UI BUILDERS --


def _create_web_ui() -> HookMixin:
    """Builds a transient WebDashboardUI to run global_options hooks."""
    return create_web_ui(registry)


def build_global_options() -> list[dict[str, Any]]:
    """Constructs the full global operations list including hook-injected entries."""
    raw: list[dict[str, Any]] = [
        {
            "label": "Bulk Sync Games (All)",
            "id": "opt_bulk_sync_manifest",
            "command": "bulk_sync_all",
            "category": "sync",
        },
        {
            "label": "Bulk Update Games (Has Update)",
            "id": "opt_bulk_update_all",
            "command": "bulk_update_all",
            "category": "update",
        },
        {
            "label": "Bulk Verify Games (Installed)",
            "id": "opt_bulk_verify_installed",
            "command": "bulk_verify_all",
            "category": "verify",
        },
    ]

    caps_list = [resolve_meta_capabilities(p) for p in registry.values()]
    global_caps = MetaCapabilities(
        has_metadata=any(c.has_metadata for c in caps_list),
        has_media=any(c.has_media for c in caps_list),
    )
    if global_caps.has_any_meta:
        raw.extend(
            build_meta_options(
                global_caps,
                targets=(("_missing", " (Missing)"), ("_all", " (All)")),
                id_prefix="opt_bulk_",
                label_prefix="Bulk ",
                include_command=True,
                import_scopes=PLATFORM_META_IMPORT_SCOPES,
            )
        )

    ui = _create_web_ui()
    ui._fire_hooks("global_options", raw, ui)

    return [
        {
            "label": opt["label"],
            "id": opt.get("id"),
            "command": opt.get("command") or f"global_action:{opt.get('id')}",
            "category": opt.get("category", "sync"),
            "group": opt.get("group"),
        }
        for opt in raw
        if opt
    ]


def build_platform_options(s_type: str) -> list[dict[str, Any]]:
    """Builds command-resolved platform-level options for a given source type."""
    try:
        app = get_plugin_managers(s_type)
        if not app or not app.ui:
            return []
        source_ui = app.ui

        raw_opts = (
            source_ui.capture_platform_options()[0]
            if isinstance(source_ui, BaseUI)
            else source_ui.get_platform_options()
        )
        opts: list[dict[str, Any]] = []
        for opt in raw_opts:
            if not opt:
                continue
            action_id = opt.get("id")
            command, category = _resolve_platform_opt(action_id, s_type)
            opts.append(
                {
                    "label": opt["label"],
                    "id": action_id,
                    "command": command,
                    "category": category,
                    "group": opt.get("group"),
                }
            )
        return opts
    except Exception as e:
        logger.error(f"Error loading platform options for {s_type}: {e}")
        return []


def build_game_options(game: dict[str, Any]) -> list[dict[str, Any]]:
    """Builds command-resolved per-game options for the given game dict."""
    app = get_plugin_managers(game["source_id"])
    if not app or not app.ui:
        return []
    source_ui = app.ui
    raw_opts = (
        source_ui.capture_game_options(game)[0] if isinstance(source_ui, BaseUI) else source_ui.get_game_options(game)
    )
    opts: list[dict[str, Any]] = []
    for opt in raw_opts:
        if not opt:
            continue
        action_id = opt["id"]
        command, category = _resolve_game_opt(action_id, game["source_id"], game["game_id"])
        opts.append(
            {
                "label": opt["label"],
                "id": action_id,
                "command": command,
                "category": category,
                "group": opt.get("group"),
            }
        )
    return opts


# -- GAME DATA --


def _empty_stats_counts() -> dict[str, int]:
    """Return zero-initialized dashboard status counters."""
    return {
        "total_games": 0,
        "is_installed_games": 0,
        "has_update_games": 0,
        "missing_metadata_games": 0,
        "missing_manifest_games": 0,
    }


def _accumulate_game_stats(stats: dict[str, int], states: list[str]) -> None:
    """Increment dashboard status counters for a single non-ignored game's state list."""
    stats["total_games"] += 1
    if "is_installed" in states:
        stats["is_installed_games"] += 1
    if "has_update" in states:
        stats["has_update_games"] += 1
    if "missing_metadata" in states:
        stats["missing_metadata_games"] += 1
    if "missing_manifest" in states:
        stats["missing_manifest_games"] += 1


def _compute_stats_counts(games: list[dict[str, Any]]) -> dict[str, int]:
    """Aggregate dashboard status card counts from an already-materialized list of game dicts."""
    stats = _empty_stats_counts()
    for game in games:
        _accumulate_game_stats(stats, game.get("states", []))
    return stats


def _format_size_bytes(raw_bytes: Any) -> str:
    """Format an optional byte count into a compact human-readable string."""
    size = _as_opt_nonneg_int(raw_bytes)
    if size is None:
        return ""
    if size >= 1024**3:
        return f"{size / 1024**3:.1f} GB"
    if size >= 1024**2:
        return f"{size / 1024**2:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


def _sort_games(games: list[dict[str, Any]], sort: str) -> None:
    """Sort collected game dicts in-place according to the requested dashboard sort key."""
    if sort == "game_name_desc":
        games.sort(key=lambda x: x["game_name"].lower(), reverse=True)
    elif sort == "developers":
        games.sort(
            key=lambda x: (
                x["developers_display"].lower() if x["developers_display"] else "\xff",
                x["game_name"].lower(),
            )
        )
    elif sort == "developers_desc":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["developers_display"].lower() if x["developers_display"] else "", reverse=True)
    elif sort == "publishers":
        games.sort(
            key=lambda x: (
                x["publishers_display"].lower() if x["publishers_display"] else "\xff",
                x["game_name"].lower(),
            )
        )
    elif sort == "publishers_desc":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["publishers_display"].lower() if x["publishers_display"] else "", reverse=True)
    elif sort == "source":
        games.sort(key=lambda x: (x["source_name"].lower(), x["game_name"].lower()))
    elif sort == "source_desc":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["source_name"].lower(), reverse=True)
    elif sort == "release_date":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["release_date"] or "0000-00-00", reverse=True)
    elif sort == "release_date_asc":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["release_date"] or "9999-12-31")
    elif sort == "added_date":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["added_at"] or "0000-00-00", reverse=True)
    elif sort == "added_date_asc":
        games.sort(key=lambda x: x["game_name"].lower())
        games.sort(key=lambda x: x["added_at"] or "9999-12-31")
    else:
        games.sort(key=lambda x: x["game_name"].lower())


def _collect_ignored_games(
    source_id: str,
    plugin: SourcePlugin,
    raw_ignores: Any,
    query: str | None,
    all_games: list[dict[str, Any]],
) -> None:
    """Append matching ignored entries for one source into all_games."""
    ignores_dict = normalize_ignores_map(raw_ignores)

    q_lower = query.lower() if query else ""
    for g_id, ign_entry in ignores_dict.items():
        reason = ign_entry.get("reason", "Ignored") if isinstance(ign_entry, dict) else str(ign_entry)
        game_name = ign_entry.get("game_name") if isinstance(ign_entry, dict) and ign_entry.get("game_name") else g_id
        if q_lower and (
            q_lower not in game_name.lower() and q_lower not in str(g_id).lower() and q_lower not in reason.lower()
        ):
            continue

        all_games.append(
            {
                "platform_id": plugin.platform_id,
                "platform_name": plugin.platform_name,
                "source_id": source_id,
                "source_name": plugin.source_name,
                "game_id": g_id,
                "global_id": "",
                "match_status": "unlinked",
                "game_name": game_name,
                "is_installed": False,
                "is_broken": False,
                "has_metadata": False,
                "has_overrides": False,
                "states": ["ignored"],
                "ignore_reason": reason,
                "developers": [],
                "publishers": [],
                "developers_display": "",
                "publishers_display": "",
                "install_size_bytes": None,
                "release_date": "",
                "added_at": "",
                "cover_url": build_media_url(source_id, g_id, "cover"),
            }
        )


def _collect_manifest_games_and_stats(
    source_filter: str | None = None,
    query: str | None = None,
    active_status: str | None = None,
    sort: str = "game_name",
    *,
    collect_stats: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Collect filtered/sorted games and optionally unfiltered status counts in a single pass."""
    all_games: list[dict[str, Any]] = []
    stats = _empty_stats_counts()
    q_lower = query.lower() if query else ""

    for source_id, plugin in registry.items():
        if source_filter and source_filter != source_id:
            continue

        app = get_plugin_managers(source_id)
        if not app:
            continue
        game_mgr = app.game_manager
        base_dir = getattr(game_mgr, "base_dir", None)
        link_service = _get_link_service(base_dir)
        ignores_dict = normalize_ignores_map(game_mgr.ignores)
        ignored_ids = set(ignores_dict.keys())

        if active_status == "ignored":
            _collect_ignored_games(source_id, plugin, ignores_dict, query, all_games)
            if not collect_stats:
                continue

        catalog_data = game_mgr.catalog or {}
        manifest_data = game_mgr.manifest or {}
        all_ids = (set(catalog_data.keys()) | set(manifest_data.keys())) - ignored_ids

        if active_status == "ignored":
            for g_id in all_ids:
                states = get_game_status(catalog_data.get(g_id) or {}, manifest_data.get(g_id) or {})
                _accumulate_game_stats(stats, states)
            continue

        for g_id in all_ids:
            catalog_game = catalog_data.get(g_id) or {}
            manifest_game = manifest_data.get(g_id) or {}

            game_name = manifest_game.get("game_name") or catalog_game.get("game_name") or g_id
            matches_query = not q_lower or (q_lower in game_name.lower() or q_lower in str(g_id).lower())
            if not matches_query and not collect_stats:
                continue

            states = get_game_status(catalog_game, manifest_game)
            if collect_stats:
                _accumulate_game_stats(stats, states)
            if not matches_query:
                continue

            raw_ov = game_mgr._get_overrides(g_id)
            has_overrides = _has_active_overrides(raw_ov)
            if has_overrides:
                states.append("has_overrides")

            global_id, _links, match_status = _resolve_link_info(link_service, source_id, g_id, manifest_game)
            if "missing_metadata" in states or match_status in ("unlinked", "low_confidence"):
                states.append("missing_unlinked")

            if active_status and active_status not in states:
                continue

            metadata = manifest_game.get("metadata") or {}
            devs = normalize_str_list(metadata.get("developers"))
            pubs = normalize_str_list(metadata.get("publishers"))

            all_games.append(
                {
                    "platform_id": plugin.platform_id,
                    "platform_name": plugin.platform_name,
                    "source_id": source_id,
                    "source_name": plugin.source_name,
                    "game_id": g_id,
                    "global_id": global_id,
                    "match_status": match_status,
                    "game_name": game_name,
                    "is_installed": "is_installed" in states,
                    "is_broken": "is_broken" in states,
                    "has_metadata": "has_metadata" in states,
                    "has_overrides": has_overrides,
                    "states": states,
                    "developers": devs,
                    "publishers": pubs,
                    "developers_display": ", ".join(devs),
                    "publishers_display": ", ".join(pubs),
                    "install_size_bytes": manifest_game.get("install_size_bytes"),
                    "release_date": metadata.get("release_date") or "",
                    "added_at": manifest_game.get("added_at") or "",
                    "cover_url": build_media_url(source_id, g_id, "cover"),
                }
            )

    _sort_games(all_games, sort)
    return all_games, stats


def get_all_manifest_games(
    source_filter: str | None = None,
    query: str | None = None,
    active_status: str | None = None,
    sort: str = "game_name",
) -> list[dict[str, Any]]:
    """Loads all games across all sources, applying optional filter and sort."""
    all_games, _stats = _collect_manifest_games_and_stats(
        source_filter=source_filter,
        query=query,
        active_status=active_status,
        sort=sort,
        collect_stats=False,
    )
    return all_games


_DEFAULT_GET_ALL_MANIFEST_GAMES = get_all_manifest_games


# -- ROUTES --


def _command_to_api_descriptor(
    opt: dict[str, Any],
    *,
    targets_payload: list[dict[str, str]] | None = None,
    target_game_name: str | None = None,
) -> dict[str, Any]:
    """Attach canonical (api_method, api_url, api_body) REST descriptor to a UI operation dict."""
    cmd = str(opt.get("command") or "").strip()
    enriched = dict(opt)
    method = "POST"
    url = ""
    body: dict[str, Any] = {}

    if cmd == "bulk_sync_all":
        url, body = "/api/v1/operations/sync", {"scope": "all"}
    elif cmd == "bulk_update_all":
        url, body = "/api/v1/operations/update", {"scope": "all"}
    elif cmd == "bulk_verify_all":
        url, body = "/api/v1/operations/verify", {"scope": "all"}
    elif cmd == "bulk_sync_games":
        url, body = "/api/v1/operations/sync", {"scope": "targets", "targets": targets_payload or []}
    elif cmd == "bulk_update_games":
        url, body = "/api/v1/operations/update", {"scope": "targets", "targets": targets_payload or []}
    elif cmd == "bulk_verify_games":
        url, body = "/api/v1/operations/verify", {"scope": "targets", "targets": targets_payload or []}
    elif cmd == "bulk_ignore_games":
        url, body = "/api/v1/operations/ignores", {"targets": targets_payload or []}
    elif cmd.startswith("global_action:"):
        action_id = cmd.split(":", 1)[1]
        url, body = "/api/v1/modules/run", {"action": action_id}
    elif cmd.startswith("bulk_") and cmd.endswith("_games"):
        # bulk_<scope>_<mode>_games
        middle = cmd[len("bulk_") : -len("_games")].rsplit("_", 1)
        if len(middle) == 2:
            scope, mode = middle
            url = "/api/v1/meta/jobs"
            body = {"mode": mode, "scope": scope, "selection": "targets", "targets": targets_payload or []}
    elif cmd.startswith("bulk_") and (cmd.endswith("_missing") or cmd.endswith("_all")):
        selection = "missing" if cmd.endswith("_missing") else "all"
        middle = cmd[len("bulk_") : -(len(selection) + 1)].rsplit("_", 1)
        if len(middle) == 2:
            scope, mode = middle
            url = "/api/v1/meta/jobs"
            body = {"mode": mode, "scope": scope, "selection": selection}
    elif cmd.startswith("action_callback:"):
        cb_parts = cmd.split(":", 3)
        src = cb_parts[1] if len(cb_parts) > 1 else ""
        opt_id = cb_parts[2] if len(cb_parts) > 2 else ""
        gid = cb_parts[3] if len(cb_parts) > 3 else None
        url = "/api/v1/modules/run"
        body = {"action": opt_id, "source_id": src, **({"game_id": gid} if gid else {})}
    elif ":" in cmd:
        action, rest = cmd.split(":", 1)
        src_part = rest.strip()
        src_q = urllib.parse.quote(src_part, safe="")
        if action == "auth":
            url, body = f"/api/v1/sources/{src_q}/auth", {}
        elif action in ("sync", "sync_manifest"):
            url, body = f"/api/v1/sources/{src_q}/sync", {"force": True}
        elif action in ("update", "update_installed"):
            url, body = f"/api/v1/sources/{src_q}/update", {"selection": "updated"}
        elif action in ("verify", "verify_installed"):
            url, body = f"/api/v1/sources/{src_q}/verify", {}
        elif action == "clear_ignores":
            method, url, body = "DELETE", f"/api/v1/sources/{src_q}/ignores", {}
        elif (
            action in ("meta_download_missing", "meta_download_all", "meta_import_missing", "meta_import_all")
            or any(action.endswith(s) for s in ("_missing", "_all"))
        ) and ":" not in rest:
            selection = "missing" if action.endswith("_missing") else "all"
            middle = action[: -(len(selection) + 1)].rsplit("_", 1)
            if len(middle) == 2:
                scope, mode = middle
                url = "/api/v1/meta/jobs"
                body = {"mode": mode, "scope": scope, "selection": selection, "source_id": src_part}
        elif ":" in rest:
            src, gid = rest.split(":", 1)
            src_game_q = urllib.parse.quote(src, safe="")
            gid_q = urllib.parse.quote(gid, safe="")
            if action == "ignore_game":
                url = f"/api/v1/games/{src_game_q}/{gid_q}/ignore"
                body = {}
                enriched["source_id"] = src
                enriched["game_id"] = gid
                enriched["game_name"] = target_game_name or gid
            elif action == "unignore_game":
                method = "DELETE"
                url = f"/api/v1/games/{src_game_q}/{gid_q}/ignore"
                body = {}
            elif action in (
                "sync_game",
                "launch_game",
                "install_game",
                "update_game",
                "verify_game",
                "move_game",
                "remove_game",
            ):
                verb = action.removesuffix("_game")
                url = f"/api/v1/games/{src_game_q}/{gid_q}/{verb}"
                body = {}
            elif action.endswith("_game"):
                middle = action[: -len("_game")].rsplit("_", 1)
                if len(middle) == 2:
                    scope, mode = middle
                    url = "/api/v1/meta/jobs"
                    body = {
                        "mode": mode,
                        "scope": scope,
                        "selection": "targets",
                        "targets": [{"source_id": src, "game_id": gid}],
                    }

    if not url:
        logger.warning(f"Unmapped UI operation command encountered: {cmd!r}")

    enriched["api_method"] = method
    enriched["api_url"] = url
    enriched["api_body"] = body
    return enriched


def _enrich_grouped_operations(
    grouped: dict[str, Any],
    *,
    targets_payload: list[dict[str, str]] | None = None,
    target_game_name: str | None = None,
) -> dict[str, Any]:
    """Attach REST API descriptors to all grouped operation entries for template rendering."""
    return {
        "standard": [
            _command_to_api_descriptor(opt, targets_payload=targets_payload, target_game_name=target_game_name)
            for opt in grouped.get("standard", [])
        ],
        "meta_groups": {
            sec: [
                _command_to_api_descriptor(opt, targets_payload=targets_payload, target_game_name=target_game_name)
                for opt in sec_opts
            ]
            for sec, sec_opts in (grouped.get("meta_groups") or {}).items()
        },
        "modules": {
            grp: [
                _command_to_api_descriptor(opt, targets_payload=targets_payload, target_game_name=target_game_name)
                for opt in grp_opts
            ]
            for grp, grp_opts in (grouped.get("modules") or {}).items()
        },
    }


def _build_dashboard_context(
    source_id: str | None,
    q: str | None,
    page: int,
    view: str,
    status: str | None,
    sort: str,
    is_hx: bool,
) -> dict[str, Any]:
    """Collect manifest games, stats, and options off the asyncio event loop."""
    need_stats = not (is_hx and page > 1)

    if get_all_manifest_games is _DEFAULT_GET_ALL_MANIFEST_GAMES:
        all_games, stats = _collect_manifest_games_and_stats(
            source_filter=source_id,
            query=q,
            active_status=status,
            sort=sort,
            collect_stats=need_stats,
        )
    else:
        all_games = get_all_manifest_games(source_filter=source_id, query=q, active_status=status, sort=sort)
        if not need_stats:
            stats = _empty_stats_counts()
        elif not q and not status:
            stats = _compute_stats_counts(all_games)
        else:
            stats = _compute_stats_counts(get_all_manifest_games(source_filter=source_id))

    games_slice = all_games[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]

    for game in games_slice:
        game["operations"] = _enrich_grouped_operations(group_operations(build_game_options(game)))

    if not need_stats:
        current_operations: dict[str, Any] = {"standard": [], "meta_groups": {}, "modules": {}}
    elif source_id:
        platform_opts = build_platform_options(source_id)
        current_operations = _enrich_grouped_operations(group_operations(platform_opts))
    else:
        current_operations = _enrich_grouped_operations(group_operations(build_global_options()))

    sources = [
        {
            "source_id": s,
            "source_name": p.source_name,
            "platform_id": p.platform_id,
            "platform_name": p.platform_name,
        }
        for s, p in registry.items()
    ]

    return {
        "games": games_slice,
        "sources": sources,
        "active_source_id": source_id or "",
        "active_source_name": registry[source_id].source_name if source_id and source_id in registry else "",
        "query": q or "",
        "page": page,
        "has_more": len(all_games) > page * PAGE_SIZE,
        "next_page": page + 1,
        "view": view,
        "total_games": stats["total_games"],
        "is_installed_games": stats["is_installed_games"],
        "has_update_games": stats["has_update_games"],
        "missing_metadata_games": stats["missing_metadata_games"],
        "missing_manifest_games": stats["missing_manifest_games"],
        "current_operations": current_operations,
        "active_status": status or "",
        "sort": sort,
        "startup_sync_job_id": getattr(executor, "startup_sync_job_id", None),
    }


@pages_router.get("/", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    source_id: str | None = None,
    q: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    view: str = "card",
    status: str | None = None,
    sort: str = "game_name",
) -> HTMLResponse:
    """Renders the main dashboard page, responding with sliced grids for HTMX requests."""
    is_hx = bool(request.headers.get("HX-Request"))
    context = await asyncio.to_thread(_build_dashboard_context, source_id, q, page, view, status, sort, is_hx)
    context["request"] = request

    template = "fragments/games_response.html" if is_hx else "dashboard.html"
    return templates.TemplateResponse(request=request, name=template, context=context)


def _build_operations_dropdown_context(targets: str | None, source_id: str | None) -> dict[str, Any]:
    """Resolve operations dropdown options and target metadata off the event loop."""
    target_list: list[dict[str, str]] = []
    if targets:
        for t in targets.split(","):
            if ":" in t:
                g_src, g_id = t.split(":", 1)
                target_list.append({"source_id": g_src, "game_id": g_id})

    if not target_list:
        if source_id and source_id in registry:
            platform_opts = build_platform_options(source_id)
            current_operations = _enrich_grouped_operations(group_operations(platform_opts))
            dropdown_title: str = f"{registry[source_id].source_name} Operations"
        else:
            current_operations = _enrich_grouped_operations(group_operations(build_global_options()))
            dropdown_title = "Global Operations"

    elif len(target_list) == 1:
        target = target_list[0]
        g_src, g_id = target["source_id"], target["game_id"]

        app = get_plugin_managers(g_src)
        game_data: dict[str, Any] = {
            "source_id": g_src,
            "game_id": g_id,
            "game_name": g_id,
            "is_installed": False,
            "states": [],
        }

        if app and app.game_manager:
            game_mgr = app.game_manager
            ignores_dict = normalize_ignores_map(getattr(game_mgr, "ignores", None))
            catalog_game = (game_mgr.catalog or {}).get(g_id) or {}
            manifest_game = (game_mgr.manifest or {}).get(g_id) or {}
            game_folder = catalog_game.get("game_folder") or manifest_game.get("game_folder") or ""
            is_ignored = g_id in ignores_dict or (bool(game_folder) and str(game_folder) in ignores_dict)
            states = ["ignored"] if is_ignored else get_game_status(catalog_game, manifest_game)
            ign_entry = ignores_dict.get(g_id) or (ignores_dict.get(str(game_folder)) if game_folder else None) or {}
            ign_name = ign_entry.get("game_name") if isinstance(ign_entry, dict) else None
            game_data = {
                "source_id": g_src,
                "game_id": g_id,
                "game_name": manifest_game.get("game_name") or catalog_game.get("game_name") or ign_name or g_id,
                "is_installed": False if is_ignored else ("is_installed" in states),
                "states": states,
            }

        current_operations = _enrich_grouped_operations(
            group_operations(build_game_options(game_data)),
            target_game_name=game_data["game_name"],
        )
        dropdown_title = "Selected Game Operations"

    else:
        common_opts: list[dict[str, Any]] = [
            {"label": "Sync Games", "id": "bulk_sync_games", "command": "bulk_sync_games", "category": "sync"},
            {"label": "Update Games", "id": "bulk_update_games", "command": "bulk_update_games", "category": "update"},
            {"label": "Verify Games", "id": "bulk_verify_games", "command": "bulk_verify_games", "category": "verify"},
            {"label": "Ignore Games", "id": "bulk_ignore_games", "command": "bulk_ignore_games", "category": "sync"},
        ]
        sel_caps_list = [
            resolve_meta_capabilities(p) for t in target_list if (p := registry.get(t["source_id"])) is not None
        ]
        selected_caps = MetaCapabilities(
            has_metadata=any(c.has_metadata for c in sel_caps_list),
            has_media=any(c.has_media for c in sel_caps_list),
        )
        if selected_caps.has_any_meta:
            common_opts.extend(
                build_meta_options(
                    selected_caps,
                    targets=(("_games", ""),),
                    id_prefix="bulk_",
                    label_prefix="",
                    include_command=True,
                )
            )
        current_operations = _enrich_grouped_operations(group_operations(common_opts), targets_payload=target_list)
        dropdown_title = f"Selected Game Operations ({len(target_list)})"

    return {
        "dropdown_title": dropdown_title,
        "current_operations": current_operations,
        "targets": target_list or None,
    }


@pages_router.get("/ui/operations/dropdown", response_class=HTMLResponse)
async def operations_dropdown_endpoint(
    request: Request, targets: str | None = None, source_id: str | None = None
) -> HTMLResponse:
    """Dynamically resolves the operations dropdown based on selected games."""
    context = await asyncio.to_thread(_build_operations_dropdown_context, targets, source_id)
    context["request"] = request
    return templates.TemplateResponse(request=request, name="components/operations_dropdown.html", context=context)


# -- GAME PROPERTIES & OVERRIDES --

MEDIA_IMAGE_LABELS: dict[str, str] = {
    "cover": "Cover",
    "hero": "Hero",
    "logo": "Logo",
    "icon": "Icon",
    "background": "Background",
}

DRAWER_META_ALL_FIELDS: tuple[str, ...] = (
    "developers",
    "publishers",
    "release_date",
    "release_type",
    "series",
    "age_ratings",
    "regions",
    "genres",
    "play_modes",
    "features",
    "tags",
    "max_players",
    "critic_score",
    "community_score",
    "video_url",
    "description",
)

_DRAWER_COMMA_SPLIT_FIELDS: frozenset[str] = frozenset(
    {"genres", "play_modes", "features", "tags", "regions", "age_ratings"}
)
_DRAWER_WEB_LINK_KEYS: tuple[str, ...] = ("official_website", "wikipedia")
_WEB_LINK_LABELS: dict[str, str] = {
    "official_website": "Official Website",
    "wikipedia": "Wikipedia URL",
    "community_wiki": "Community Wiki",
    "gog": "GOG",
    "xbox": "Xbox",
    "youtube": "YouTube",
    "itch": "itch.io",
}


def _web_link_label(link_key: str) -> str:
    """Return a clean human-readable label for a canonical metadata web link key."""
    return _WEB_LINK_LABELS.get(link_key, link_key.replace("_", " ").title())


def _collect_web_link_keys(
    manifest_meta: dict[str, Any],
    metadata_sidecar: dict[str, Any],
    flat_overrides: dict[str, Any],
) -> list[str]:
    """Collect ordered web link keys across defaults, sidecars, and flat overrides."""
    discovered: set[str] = set(_DRAWER_WEB_LINK_KEYS)
    for src in (manifest_meta.get("links"), metadata_sidecar.get("links")):
        discovered.update(normalize_web_links(src).keys())
    for k in flat_overrides:
        if isinstance(k, str) and k.startswith("web_link_"):
            canon = canonicalize_link_key(k[len("web_link_") :])
            if canon:
                discovered.add(canon)

    ordered: list[str] = [k for k in WEB_LINK_KEYS if k in discovered]
    extras = sorted(k for k in discovered if k not in WEB_LINK_KEYS)
    ordered.extend(extras)
    return ordered


def _collect_video_keys(
    manifest_media: dict[str, Any],
    media_sidecar: dict[str, Any],
    media_overrides: dict[str, Any],
    asset_sources: dict[str, Any] | None = None,
) -> list[str]:
    """Collect ordered video slot keys across manifest, sidecar, overrides, and provenance."""
    keys: set[str] = set()
    for src in (
        manifest_media.get("video_paths"),
        media_sidecar.get("video_paths"),
        media_overrides.get("video_paths"),
        (asset_sources or {}).get("video_paths"),
    ):
        if isinstance(src, dict):
            keys.update(str(k).strip() for k in src if k is not None and str(k).strip())
    if not keys:
        return ["trailer"]
    ordered = ["trailer"] if "trailer" in keys else []
    ordered.extend(sorted(k for k in keys if k != "trailer"))
    return ordered


def _media_baseline_map_val(
    flat_key: str,
    group_key: str,
    slot_key: str,
    manifest_media: dict[str, Any],
    media_sidecar: dict[str, Any],
    flat_overrides: dict[str, Any],
) -> str:
    """Resolve baseline image or video path, ignoring manifest when flat_key is overridden."""
    side_map = media_sidecar.get(group_key) if isinstance(media_sidecar.get(group_key), dict) else {}
    man_map = manifest_media.get(group_key) if isinstance(manifest_media.get(group_key), dict) else {}
    raw: Any = (
        side_map.get(slot_key) if flat_key in flat_overrides else (man_map.get(slot_key) or side_map.get(slot_key))
    )
    return "" if raw in (None, "") else str(raw)


def _media_baseline_scalar_val(
    flat_key: str,
    scalar_key: str,
    manifest_media: dict[str, Any],
    media_sidecar: dict[str, Any],
    flat_overrides: dict[str, Any],
) -> str:
    """Resolve baseline manual_path or music_path, ignoring manifest when flat_key is overridden."""
    raw: Any = (
        media_sidecar.get(scalar_key)
        if flat_key in flat_overrides
        else (manifest_media.get(scalar_key) or media_sidecar.get(scalar_key))
    )
    return "" if raw in (None, "") else str(raw)


def get_game_defaults(
    game_mgr: Any,
    game_id: str,
    meta_orchestrator: Any = None,
    *,
    catalog_game: dict[str, Any] | None = None,
    manifest_game: dict[str, Any] | None = None,
    metadata_sidecar: dict[str, Any] | None = None,
    media_sidecar: dict[str, Any] | None = None,
    raw_overrides: dict[str, Any] | None = None,
    flat_overrides: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve the un-overridden library baseline defaults for a game."""
    cat = (game_mgr.get_catalog_game(game_id) or {}) if catalog_game is None else catalog_game
    man = (game_mgr.get_manifest_game(game_id) or {}) if manifest_game is None else manifest_game
    meta_orch = meta_orchestrator or get_meta_orchestrator()
    if metadata_sidecar is None:
        metadata_dir = resolve_game_sidecar_dir(game_mgr, game_id, man, cat, "metadata", meta_orch=meta_orch)
        meta_sidecar = read_sidecar_json(metadata_dir, METADATA_INFO_FILENAME)
    else:
        meta_sidecar = metadata_sidecar

    if media_sidecar is None:
        media_dir = resolve_game_sidecar_dir(game_mgr, game_id, man, cat, "media", meta_orch=meta_orch)
        med_sidecar = read_sidecar_json(media_dir, MEDIA_INFO_FILENAME)
    else:
        med_sidecar = media_sidecar

    catalog_game = cat
    manifest_game = man
    metadata_sidecar = meta_sidecar
    media_sidecar = med_sidecar

    metadata = manifest_game.get("metadata") or {}
    manifest_media = manifest_game.get("media") if isinstance(manifest_game.get("media"), dict) else {}
    asset_sources = normalize_asset_sources(manifest_media.get("asset_sources"))
    source_id = getattr(game_mgr, "source_id", "")
    base_dir = getattr(game_mgr, "base_dir", None)
    if raw_overrides is None:
        raw_overrides = (
            (OverrideService.get_overrides(source_id, game_id, base_dir=base_dir) or {}) if source_id else {}
        )
    if flat_overrides is None:
        flat_overrides = _flatten_override_entry(raw_overrides)
    media_overrides = normalize_override_media(raw_overrides.get("media") if isinstance(raw_overrides, dict) else None)

    # 1. game_name: if overridden, un-overridden default comes from metadata title or catalog_game
    if "game_name" in flat_overrides:
        default_name = (
            metadata.get("title") or metadata_sidecar.get("title") or catalog_game.get("game_name") or game_id
        )
    else:
        default_name = manifest_game.get("game_name") or catalog_game.get("game_name") or game_id

    # 2. metadata fields: if overridden, un-overridden default is in meta_sidecar or catalog_game
    def _meta_default(key: str) -> str:
        raw: Any = None
        if key not in flat_overrides:
            raw = metadata.get(key)
        if key in METADATA_LIST_FIELDS:
            items = normalize_str_list(raw)
            if not items:
                items = normalize_str_list(metadata_sidecar.get(key))
            if not items:
                items = normalize_str_list(catalog_game.get(key))
            return "; ".join(items)
        if key in METADATA_SCORE_FIELDS:
            score = normalize_score(raw)
            if score is None:
                score = normalize_score(metadata_sidecar.get(key))
            if score is None:
                score = normalize_score(catalog_game.get(key))
            return "" if score is None else str(score)
        if raw in (None, ""):
            raw = metadata_sidecar.get(key)
        if raw in (None, ""):
            raw = catalog_game.get(key)
        return "" if raw in (None, "") else str(raw)

    def _web_link_default(link_key: str) -> str:
        flat_key = f"web_link_{link_key}"
        man_links = normalize_web_links(metadata.get("links"))
        side_links = normalize_web_links(metadata_sidecar.get("links"))
        if flat_key not in flat_overrides and man_links.get(link_key):
            return man_links[link_key]
        return side_links.get(link_key, "")

    # 3. execution fields:
    manager_path, manager_args = "", ""
    if hasattr(game_mgr, "_get_manager_info"):
        with contextlib.suppress(Exception):
            manager_path, manager_args = game_mgr._get_manager_info(game_id)

    is_installed = bool(manifest_game.get("is_installed", False))
    game_dir = str(manifest_game.get("game_dir") or catalog_game.get("game_dir") or "")
    config_bat_name = str(getattr(game_mgr, "config_bat_filename", CONFIG_BAT_FILENAME) or CONFIG_BAT_FILENAME)
    if is_installed:
        if "application_path" in flat_overrides:
            if hasattr(game_mgr, "_get_launcher_uri"):
                default_path = game_mgr._get_launcher_uri(game_id)
            else:
                default_path = catalog_game.get("application_path") or ""
        else:
            default_path = manifest_game.get("application_path") or ""

        if "application_arguments" in flat_overrides:
            default_args = catalog_game.get("application_arguments") or ""
        else:
            default_args = manifest_game.get("application_arguments") or ""

        if "config_app_path" in flat_overrides:
            default_cfg_path = (
                str(Path(game_dir, config_bat_name))
                if game_dir
                else (catalog_game.get("config_app_path") or manager_path or "")
            )
        else:
            default_cfg_path = manifest_game.get("config_app_path") or ""

        if "config_app_arguments" in flat_overrides:
            default_cfg_args = catalog_game.get("config_app_arguments") or manager_args or ""
        else:
            default_cfg_args = manifest_game.get("config_app_arguments") or ""
    else:
        if "application_path" in flat_overrides:
            default_path = manager_path or ""
        else:
            default_path = manifest_game.get("application_path") or manager_path or ""

        if "application_arguments" in flat_overrides:
            default_args = manager_args or ""
        else:
            default_args = manifest_game.get("application_arguments") or manager_args or ""

        default_cfg_path = (
            (catalog_game.get("config_app_path") or "")
            if "config_app_path" in flat_overrides
            else (manifest_game.get("config_app_path") or "")
        )
        default_cfg_args = (
            (catalog_game.get("config_app_arguments") or "")
            if "config_app_arguments" in flat_overrides
            else (manifest_game.get("config_app_arguments") or "")
        )

    defaults: dict[str, str] = {
        "game_name": str(default_name or ""),
        "application_path": str(default_path or ""),
        "application_arguments": str(default_args or ""),
        "config_app_path": str(default_cfg_path or ""),
        "config_app_arguments": str(default_cfg_args or ""),
    }
    raw_ov_map = raw_overrides if isinstance(raw_overrides, dict) else {}
    for flag_key in OVERRIDE_BOOL_FIELDS:
        baseline_bool = (
            bool(catalog_game.get(flag_key, False))
            if flag_key in raw_ov_map
            else bool(manifest_game.get(flag_key, catalog_game.get(flag_key, False)))
        )
        defaults[flag_key] = "true" if baseline_bool else ""
    for key in DRAWER_META_ALL_FIELDS:
        defaults[key] = _meta_default(key)
    for lk in _collect_web_link_keys(metadata, metadata_sidecar, flat_overrides):
        defaults[f"web_link_{lk}"] = _web_link_default(lk)

    for slot in IMAGE_ASSET_SLOTS:
        flat_key = f"media_image_{slot}"
        defaults[flat_key] = _media_baseline_map_val(
            flat_key, "image_paths", slot, manifest_media, media_sidecar, flat_overrides
        )

    for vkey in _collect_video_keys(manifest_media, media_sidecar, media_overrides, asset_sources=asset_sources):
        flat_key = f"media_video_{vkey}"
        defaults[flat_key] = _media_baseline_map_val(
            flat_key, "video_paths", vkey, manifest_media, media_sidecar, flat_overrides
        )

    defaults["media_manual_path"] = _media_baseline_scalar_val(
        "media_manual_path", "manual_path", manifest_media, media_sidecar, flat_overrides
    )
    defaults["media_music_path"] = _media_baseline_scalar_val(
        "media_music_path", "music_path", manifest_media, media_sidecar, flat_overrides
    )
    return defaults


def _resolve_source_chains(plugin: SourcePlugin | None, config: Any) -> tuple[list[str], list[str]]:
    """Resolve configured metadata_managers and media_managers chains for a game source."""
    if plugin is not None:
        return list(plugin.metadata_managers or []), list(plugin.media_managers or [])
    cfg_meta = getattr(config, "metadata_managers", None)
    cfg_media = getattr(config, "media_managers", None)
    metadata_managers = list(cfg_meta) if isinstance(cfg_meta, (list, tuple)) else []
    media_managers = list(cfg_media) if isinstance(cfg_media, (list, tuple)) else list(metadata_managers)
    return metadata_managers, media_managers


_PROVIDER_SEARCH_URLS: dict[str, str] = {
    "steam": "https://store.steampowered.com/search/?term={query}",
    "igdb": "https://www.igdb.com/search?type=1&q={query}",
    "gog": "https://www.gogdb.org/products?search={query}",
    "epic": "https://store.epicgames.com/en-US/browse?q={query}",
    "xbox": "https://www.xbox.com/en-US/search?q={query}",
}


def _build_provider_search_url(provider: str, game_name: str) -> str:
    """Build an external website search URL for a provider pre-filled with game_name."""
    template = _PROVIDER_SEARCH_URLS.get(str(provider or "").strip().lower(), "")
    if not template:
        return ""
    encoded = urllib.parse.quote_plus(str(game_name or "").strip())
    return template.replace("{query}", encoded)


def _is_provider_active_for_capability(
    meta_orch: Any,
    prov_key: str,
    cap_attr: str,
    *,
    allow_unregistered: bool,
) -> bool:
    """Return True when prov_key is active/configured and does not disable cap_attr."""
    providers = getattr(meta_orch, "providers", None) or {}
    prov = providers.get(prov_key)
    if prov is None:
        return allow_unregistered
    checker = getattr(prov, "is_configured", None)
    if callable(checker) and not checker():
        return False
    cap_val = getattr(prov, cap_attr, True)
    return not (isinstance(cap_val, bool) and not cap_val)


def _collect_active_registry_providers(meta_orch: Any) -> list[str]:
    """Collect active provider keys declared across loaded plugins that exist in meta_orch."""
    providers = getattr(meta_orch, "providers", None) or {}
    discovered: list[str] = []
    for src_key, src_plugin in registry.items():
        for raw_name in (
            src_key,
            *(getattr(src_plugin, "metadata_managers", None) or []),
            *(getattr(src_plugin, "media_managers", None) or []),
        ):
            key = str(raw_name or "").strip().lower()
            if key and key in providers and key not in discovered:
                discovered.append(key)
    return discovered


def _build_capability_priority_state(
    *,
    configured_chain: list[str],
    active_registry_providers: list[str],
    meta_orch: Any,
    cap_attr: str,
    source_id: str,
    game_id: str,
    game_name: str,
    derived_links: dict[str, str],
    override_links: dict[str, str],
    override_order: list[str],
    pinned_source: str,
) -> tuple[list[str], list[dict[str, Any]], bool]:
    """Build (default_order, ui_items, is_overridden) for metadata or media source priority."""
    configured_norm = normalize_source_order(configured_chain)
    configured_set = set(configured_norm)
    providers_map = getattr(meta_orch, "providers", None) or {}

    raw_candidates = [
        *configured_norm,
        *active_registry_providers,
        *(k for k in override_order if k in configured_set or k in providers_map),
        *(k for k in derived_links if k in configured_set or k in providers_map),
        *(k for k in override_links if k in configured_set or k in providers_map),
    ]
    default_order: list[str] = []
    seen_default: set[str] = set()
    for name in raw_candidates:
        key = str(name or "").strip().lower()
        if not key or key in seen_default:
            continue
        if _is_provider_active_for_capability(
            meta_orch,
            key,
            cap_attr,
            allow_unregistered=(key in configured_set),
        ):
            seen_default.add(key)
            default_order.append(key)

    default_set = set(default_order)
    current_order: list[str] = []
    seen_cur: set[str] = set()
    if override_order or pinned_source:
        seed_order = [*([pinned_source] if pinned_source else []), *override_order]
        for key in [*seed_order, *default_order]:
            if key in default_set and key not in seen_cur:
                seen_cur.add(key)
                current_order.append(key)
    else:
        current_order = list(default_order)

    is_overridden = current_order != default_order
    clean_src = source_id.strip().lower()
    items: list[dict[str, Any]] = []
    for prov in current_order:
        is_native = prov == clean_src
        default_val = str(game_id) if is_native else str(derived_links.get(prov) or "")
        effective_val = str(game_id) if is_native else str(override_links.get(prov) or default_val)
        is_id_overridden = (not is_native) and (prov in override_links)
        items.append(
            {
                "provider": prov,
                "label": prov.upper(),
                "value": effective_val,
                "default_value": default_val,
                "is_native": is_native,
                "is_overridden": is_id_overridden,
                "field_key": f"link_{prov}",
                "search_url": _build_provider_search_url(prov, game_name),
                "is_default_chain": prov in configured_set,
            }
        )
    return default_order, items, is_overridden


def _collect_meta_source_priority_contexts(
    *,
    plugin: SourcePlugin | None,
    meta_orch: Any,
    source_id: str,
    game_id: str,
    game_name: str,
    derived_links: dict[str, str],
    overrides_data: dict[str, Any],
    caps: MetaCapabilities,
    config: Any = None,
) -> dict[str, Any]:
    """Build default priority orders and UI item lists for Metadata Source Priority and Media Source Priority."""
    configured_metadata, configured_media = _resolve_source_chains(plugin, config)
    active_registry_providers = _collect_active_registry_providers(meta_orch)
    clean_src = source_id.strip().lower()
    providers_map = getattr(meta_orch, "providers", None) or {}
    base_derived = dict(derived_links)
    if clean_src and clean_src in providers_map and clean_src not in base_derived and game_id:
        base_derived[clean_src] = str(game_id)
    override_links = {
        k: v for k, v in normalize_linked_ids_map(overrides_data.get("linked_ids")).items() if k != clean_src
    }

    md_default: list[str] = []
    md_items: list[dict[str, Any]] = []
    md_overridden = False
    if caps.has_metadata:
        md_default, md_items, md_overridden = _build_capability_priority_state(
            configured_chain=configured_metadata,
            active_registry_providers=active_registry_providers,
            meta_orch=meta_orch,
            cap_attr="supports_metadata",
            source_id=source_id,
            game_id=game_id,
            game_name=game_name,
            derived_links=base_derived,
            override_links=override_links,
            override_order=normalize_source_order(overrides_data.get("metadata_sources")),
            pinned_source=str(overrides_data.get("metadata_source") or "").strip().lower(),
        )

    me_default: list[str] = []
    me_items: list[dict[str, Any]] = []
    me_overridden = False
    if caps.has_media:
        me_default, me_items, me_overridden = _build_capability_priority_state(
            configured_chain=configured_media,
            active_registry_providers=active_registry_providers,
            meta_orch=meta_orch,
            cap_attr="supports_media",
            source_id=source_id,
            game_id=game_id,
            game_name=game_name,
            derived_links=base_derived,
            override_links=override_links,
            override_order=normalize_source_order(overrides_data.get("media_sources")),
            pinned_source=str(overrides_data.get("media_source") or "").strip().lower(),
        )

    effective_links = {**base_derived, **override_links}
    return {
        "effective_links": effective_links,
        "derived_links": base_derived,
        "override_links": override_links,
        "metadata_default_order": md_default,
        "metadata_priority_items": md_items,
        "metadata_priority_overridden": md_overridden,
        "media_default_order": me_default,
        "media_priority_items": me_items,
        "media_priority_overridden": me_overridden,
    }


def _build_game_properties_context(
    source_id: str,
    game_id: str,
) -> dict[str, Any]:
    """Assemble all metadata, links, provenance, paths, ignores, and overrides for a game."""
    app = get_plugin_managers(source_id)
    if not app or not app.game_manager:
        raise HTTPException(status_code=404, detail="Platform source not found.")

    game_mgr = app.game_manager
    meta_orch = app.meta_orchestrator or get_meta_orchestrator()
    plugin = registry.get(source_id)
    base_dir = getattr(game_mgr, "base_dir", None)

    manifest_game = game_mgr.get_manifest_game(game_id) or {}
    catalog_game = game_mgr.get_catalog_game(game_id) or {}

    # Check ignores
    ignores = IgnoreService.get_ignores(source_id, base_dir=base_dir)
    is_ignored = str(game_id) in ignores or (
        bool(manifest_game.get("game_folder")) and manifest_game.get("game_folder") in ignores
    )
    ign_entry = (
        ignores.get(str(game_id))
        or (ignores.get(manifest_game.get("game_folder")) if manifest_game.get("game_folder") else None)
        or {}
    )
    ignore_reason = ign_entry.get("reason", "Manual ignore") if isinstance(ign_entry, dict) else str(ign_entry)

    # Preload overrides & sidecars once and share them with get_game_defaults
    overrides_data = OverrideService.get_overrides(source_id, game_id, base_dir=base_dir) or {}
    active_overrides = _flatten_override_entry(overrides_data)
    resolved_metadata_dir = resolve_game_sidecar_dir(
        game_mgr, game_id, manifest_game, catalog_game, "metadata", meta_orch=meta_orch
    )
    metadata_sidecar = read_sidecar_json(resolved_metadata_dir, METADATA_INFO_FILENAME)
    resolved_media_dir = resolve_game_sidecar_dir(
        game_mgr, game_id, manifest_game, catalog_game, "media", meta_orch=meta_orch
    )
    media_sidecar = read_sidecar_json(resolved_media_dir, MEDIA_INFO_FILENAME)

    defaults = get_game_defaults(
        game_mgr,
        game_id,
        meta_orchestrator=meta_orch,
        catalog_game=catalog_game,
        manifest_game=manifest_game,
        metadata_sidecar=metadata_sidecar,
        media_sidecar=media_sidecar,
        raw_overrides=overrides_data,
        flat_overrides=active_overrides,
    )
    override_folder = overrides_data.get("game_folder") if isinstance(overrides_data, dict) else None

    game_name = active_overrides.get("game_name") if "game_name" in active_overrides else defaults["game_name"]
    game_folder = manifest_game.get("game_folder") or catalog_game.get("game_folder") or override_folder or ""
    game_dir = manifest_game.get("game_dir") or catalog_game.get("game_dir") or ""
    application_path = (
        active_overrides.get("application_path")
        if "application_path" in active_overrides
        else defaults["application_path"]
    )
    application_arguments = (
        active_overrides.get("application_arguments")
        if "application_arguments" in active_overrides
        else defaults["application_arguments"]
    )
    config_app_path = (
        active_overrides.get("config_app_path")
        if "config_app_path" in active_overrides
        else defaults["config_app_path"]
    )
    config_app_arguments = (
        active_overrides.get("config_app_arguments")
        if "config_app_arguments" in active_overrides
        else defaults["config_app_arguments"]
    )

    states = ["ignored"] if is_ignored else get_game_status(catalog_game, manifest_game)

    addl_apps = manifest_game.get("addl_apps") or []
    pre_apps = [a for a in addl_apps if isinstance(a, dict) and a.get("auto_run_before")]
    post_apps = [a for a in addl_apps if isinstance(a, dict) and a.get("auto_run_after")]

    # Links & provider provenance
    link_service = _get_link_service(base_dir)
    global_id, linked_ids, match_status = _resolve_link_info(link_service, source_id, game_id, manifest_game)

    manifest_meta = manifest_game.get("metadata") if isinstance(manifest_game.get("metadata"), dict) else {}
    metadata_dir_str = str(
        resolved_metadata_dir or manifest_meta.get("metadata_dir") or metadata_sidecar.get("metadata_dir") or ""
    )
    raw_field_sources = manifest_meta.get("field_sources") or metadata_sidecar.get("field_sources") or {}
    field_sources: dict[str, str] = (
        {str(k): str(v) for k, v in raw_field_sources.items()} if isinstance(raw_field_sources, dict) else {}
    )
    if "game_name" not in field_sources and "title" in field_sources:
        field_sources["game_name"] = field_sources["title"]
    for overridden_key in (
        "game_name",
        *DRAWER_META_ALL_FIELDS,
        "application_path",
        "application_arguments",
        "config_app_path",
        "config_app_arguments",
    ):
        if overridden_key in active_overrides:
            field_sources[overridden_key] = "override"
    web_link_keys = _collect_web_link_keys(manifest_meta, metadata_sidecar, active_overrides)
    for lk in web_link_keys:
        wk = f"web_link_{lk}"
        if wk in active_overrides:
            field_sources[wk] = "override"
        elif field_sources.get("links"):
            field_sources[wk] = field_sources["links"]

    manifest_media = manifest_game.get("media") if isinstance(manifest_game.get("media"), dict) else {}
    media_dir_str = str(resolved_media_dir or manifest_media.get("media_dir") or media_sidecar.get("media_dir") or "")

    media_overrides = normalize_override_media(
        overrides_data.get("media") if isinstance(overrides_data, dict) else None
    )
    raw_asset_sources = manifest_media.get("asset_sources") or media_sidecar.get("asset_sources") or {}
    asset_sources = normalize_asset_sources(raw_asset_sources)
    for group in ("image_paths", "video_paths"):
        for slot_k, src_v in list(asset_sources[group].items()):
            if src_v == "override":
                asset_sources[group][slot_k] = "local"
    for scalar_k in ("manual_path", "music_path"):
        if asset_sources.get(scalar_k) == "override":
            asset_sources[scalar_k] = "local"

    for slot in media_overrides.get("image_paths") or {}:
        asset_sources["image_paths"][slot] = "override"
    for vkey in media_overrides.get("video_paths") or {}:
        asset_sources["video_paths"][vkey] = "override"
    if media_overrides.get("manual_path"):
        asset_sources["manual_path"] = "override"
    if media_overrides.get("music_path"):
        asset_sources["music_path"] = "override"

    media_image_fields: list[dict[str, Any]] = []
    for slot in IMAGE_ASSET_SLOTS:
        field_key = f"media_image_{slot}"
        src_val = asset_sources["image_paths"].get(slot, "")
        if src_val:
            field_sources[field_key] = src_val
        orig_val = defaults.get(field_key, "")
        val = active_overrides.get(field_key, orig_val)
        media_image_fields.append(
            {
                "slot": slot,
                "label": MEDIA_IMAGE_LABELS.get(slot, slot.title()),
                "field_key": field_key,
                "value": "" if val is None else str(val),
                "original": orig_val,
            }
        )

    video_keys = _collect_video_keys(manifest_media, media_sidecar, media_overrides, asset_sources=asset_sources)
    media_video_fields: list[dict[str, Any]] = []
    for vkey in video_keys:
        field_key = f"media_video_{vkey}"
        src_val = asset_sources["video_paths"].get(vkey, "")
        if src_val:
            field_sources[field_key] = src_val
        orig_val = defaults.get(field_key, "")
        val = active_overrides.get(field_key, orig_val)
        media_video_fields.append(
            {
                "slot": vkey,
                "label": f"Video ({vkey})",
                "field_key": field_key,
                "value": "" if val is None else str(val),
                "original": orig_val,
            }
        )

    for scalar_key in ("manual_path", "music_path"):
        field_key = f"media_{scalar_key}"
        src_val = asset_sources.get(scalar_key, "")
        if src_val:
            field_sources[field_key] = src_val

    caps = resolve_meta_capabilities(plugin if plugin is not None else game_mgr.config)
    priority_ctx = _collect_meta_source_priority_contexts(
        plugin=plugin,
        meta_orch=meta_orch,
        source_id=source_id,
        game_id=game_id,
        game_name=str(game_name or ""),
        derived_links=linked_ids,
        overrides_data=overrides_data if isinstance(overrides_data, dict) else {},
        caps=caps,
        config=game_mgr.config,
    )

    has_overrides = _has_active_overrides(overrides_data)

    media_manual_path = (
        active_overrides["media_manual_path"]
        if "media_manual_path" in active_overrides
        else defaults["media_manual_path"]
    )
    media_music_path = (
        active_overrides["media_music_path"] if "media_music_path" in active_overrides else defaults["media_music_path"]
    )

    meta_field_ctx: dict[str, Any] = {}
    for key in DRAWER_META_ALL_FIELDS:
        raw_val = active_overrides.get(key) if key in active_overrides else defaults[key]
        meta_field_ctx[key] = "" if raw_val is None else str(raw_val)
        meta_field_ctx[f"original_{key}"] = defaults[key]
    for lk in _DRAWER_WEB_LINK_KEYS:
        wk = f"web_link_{lk}"
        raw_url = active_overrides.get(wk) if wk in active_overrides else defaults[wk]
        meta_field_ctx[wk] = "" if raw_url is None else str(raw_url)
        meta_field_ctx[f"original_{wk}"] = defaults[wk]

    extra_web_link_fields = [
        {
            "key": lk,
            "field_key": f"web_link_{lk}",
            "label": _web_link_label(lk),
            "value": ""
            if (
                val := (
                    active_overrides.get(f"web_link_{lk}")
                    if f"web_link_{lk}" in active_overrides
                    else defaults.get(f"web_link_{lk}", "")
                )
            )
            is None
            else str(val),
            "original": defaults.get(f"web_link_{lk}", ""),
        }
        for lk in web_link_keys
        if lk not in _DRAWER_WEB_LINK_KEYS
    ]
    available_web_link_choices = [
        {"key": lk, "label": _web_link_label(lk)} for lk in WEB_LINK_KEYS if lk not in web_link_keys
    ]

    effective_web_links = {
        **normalize_web_links(metadata_sidecar.get("links")),
        **normalize_web_links(manifest_meta.get("links")),
        **normalize_web_links(
            (overrides_data.get("metadata") or {}).get("links") if isinstance(overrides_data, dict) else {}
        ),
    }
    web_links_items = [{"key": lk, "label": _web_link_label(lk), "url": url} for lk, url in effective_web_links.items()]
    install_size_bytes = manifest_game.get("install_size_bytes")

    return {
        "has_metadata": caps.has_metadata,
        "has_media": caps.has_media,
        "has_meta": caps.has_meta,
        "has_any_meta": caps.has_any_meta,
        "platform_id": plugin.platform_id if plugin else "",
        "platform_name": plugin.platform_name if plugin else "",
        "source_id": source_id,
        "source_name": plugin.source_name if plugin else source_id.title(),
        "game_id": game_id,
        "global_id": global_id,
        "match_status": match_status,
        "linked_ids": priority_ctx["effective_links"],
        "derived_linked_ids": priority_ctx["derived_links"],
        "metadata_default_order": priority_ctx["metadata_default_order"],
        "metadata_priority_items": priority_ctx["metadata_priority_items"],
        "metadata_priority_overridden": priority_ctx["metadata_priority_overridden"],
        "media_default_order": priority_ctx["media_default_order"],
        "media_priority_items": priority_ctx["media_priority_items"],
        "media_priority_overridden": priority_ctx["media_priority_overridden"],
        "web_links": web_links_items,
        "extra_web_link_fields": extra_web_link_fields,
        "available_web_link_choices": available_web_link_choices,
        "install_size_bytes": install_size_bytes,
        "install_size_label": _format_size_bytes(install_size_bytes),
        "field_sources": field_sources,
        "asset_sources": asset_sources,
        "metadata_dir": metadata_dir_str,
        "media_dir": media_dir_str,
        "media_image_fields": media_image_fields,
        "media_video_fields": media_video_fields,
        "media_manual_path": "" if media_manual_path is None else str(media_manual_path),
        "original_media_manual_path": defaults["media_manual_path"],
        "media_music_path": "" if media_music_path is None else str(media_music_path),
        "original_media_music_path": defaults["media_music_path"],
        "has_overrides": has_overrides,
        "game_name": game_name,
        "original_game_name": defaults["game_name"],
        **meta_field_ctx,
        "game_folder": game_folder,
        "game_dir": game_dir,
        "application_path": application_path,
        "original_application_path": defaults["application_path"],
        "application_arguments": application_arguments,
        "original_application_arguments": defaults["application_arguments"],
        "config_app_path": config_app_path,
        "original_config_app_path": defaults["config_app_path"],
        "config_app_arguments": config_app_arguments,
        "original_config_app_arguments": defaults["config_app_arguments"],
        "game_version": manifest_game.get("game_version") or catalog_game.get("game_version") or "",
        "is_installed": "is_installed" in states,
        "states": states,
        "addl_apps": addl_apps,
        "pre_apps": pre_apps,
        "post_apps": post_apps,
        "is_ignored": is_ignored,
        "ignore_reason": ignore_reason,
        "active_overrides": active_overrides,
        "cover_url": build_media_url(source_id, game_id, "cover"),
        "hero_url": build_media_url(source_id, game_id, "hero"),
    }


async def _extract_form_data(request: Request) -> dict[str, Any]:
    """Parse form data from x-www-form-urlencoded or json body without external multipart dependencies."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            return await request.json()
        except Exception:
            return {}
    body = await request.body()
    if not body:
        return {}

    parsed = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True)
    return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}


@pages_router.get("/ui/games/{source_id}/{game_id}/properties", response_class=HTMLResponse)
async def game_properties_endpoint(request: Request, source_id: str, game_id: str) -> HTMLResponse:
    """Return the Game Properties & Overrides side panel fragment."""
    game_ctx = await asyncio.to_thread(_build_game_properties_context, source_id, game_id)
    return templates.TemplateResponse(
        request=request,
        name="fragments/game_properties_panel.html",
        context={"request": request, "game": game_ctx},
    )


def _str_lists_case_equal(left: list[str], right: list[str]) -> bool:
    """Compare two normalized string lists case-insensitively."""
    return [item.casefold() for item in left] == [item.casefold() for item in right]


def _update_media_overrides_from_form(
    form: dict[str, Any],
    defaults: dict[str, str],
    existing_media: dict[str, Any],
) -> dict[str, Any]:
    """Merge drawer Media Paths form fields into an OverrideMedia dictionary."""
    media_overrides = normalize_override_media(existing_media)
    img_map = dict(media_overrides.get("image_paths") or {})
    vid_map = dict(media_overrides.get("video_paths") or {})

    for slot in IMAGE_ASSET_SLOTS:
        form_key = f"media_image_{slot}"
        if form_key not in form:
            continue
        submitted = str(form.get(form_key) or "").strip()
        default_val = str(defaults.get(form_key) or "").strip()
        if submitted and submitted != default_val:
            img_map[slot] = submitted
        else:
            img_map.pop(slot, None)

    for form_key, raw_val in form.items():
        if not isinstance(form_key, str) or not form_key.startswith("media_video_"):
            continue
        vkey = form_key[len("media_video_") :].strip()
        if not vkey:
            continue
        submitted = str(raw_val or "").strip()
        default_val = str(defaults.get(form_key) or "").strip()
        if submitted and submitted != default_val:
            vid_map[vkey] = submitted
        else:
            vid_map.pop(vkey, None)

    if img_map:
        media_overrides["image_paths"] = img_map
    else:
        media_overrides.pop("image_paths", None)

    if vid_map:
        media_overrides["video_paths"] = vid_map
    else:
        media_overrides.pop("video_paths", None)

    for scalar_key in ("manual_path", "music_path"):
        form_key = f"media_{scalar_key}"
        if form_key not in form:
            continue
        submitted = str(form.get(form_key) or "").strip()
        default_val = str(defaults.get(form_key) or "").strip()
        if submitted and submitted != default_val:
            media_overrides[scalar_key] = submitted
        else:
            media_overrides.pop(scalar_key, None)

    return normalize_override_media(media_overrides)


def _extract_ordered_list(raw: Any) -> list[str]:
    """Extract an ordered list of normalized provider keys from form scalar or list values."""
    if isinstance(raw, (list, tuple)):
        return normalize_source_order(list(raw))
    if isinstance(raw, str) and raw.strip():
        return normalize_source_order([raw])
    return []


def _resolve_submitted_link_value(raw_val: Any, current_effective: str) -> str:
    """Resolve one submitted provider ID from scalar or duplicate form inputs across priority sections."""
    if isinstance(raw_val, (list, tuple)):
        vals = [str(v or "").strip() for v in raw_val]
        for candidate in vals:
            if candidate != current_effective:
                return candidate
        return vals[-1] if vals else ""
    return str(raw_val or "").strip()


def _apply_drawer_edits(
    source_id: str,
    game_id: str,
    game_mgr: Any,
    form: dict[str, Any],
    meta_orch: Any = None,
) -> None:
    """Persist flat overrides (including priority & manual linked IDs) submitted from Game Properties."""
    base_dir = getattr(game_mgr, "base_dir", None)
    manifest_game = game_mgr.get_manifest_game(game_id) or {}
    catalog_game = game_mgr.get_catalog_game(game_id) or {}
    existing_overrides = OverrideService.get_overrides(source_id, game_id, base_dir=base_dir) or {}
    plugin = registry.get(source_id)
    if meta_orch is None:
        app = get_plugin_managers(source_id)
        meta_orch = (
            app.meta_orchestrator if (app and getattr(app, "meta_orchestrator", None)) else get_meta_orchestrator()
        )
    defaults = get_game_defaults(
        game_mgr,
        game_id,
        meta_orchestrator=meta_orch,
        catalog_game=catalog_game,
        manifest_game=manifest_game,
        raw_overrides=existing_overrides,
    )

    root_overrides: dict[str, Any] = {
        k: v
        for k, v in existing_overrides.items()
        if k not in ("metadata", "media", "linked_ids", "extras") and v is not None
    }
    meta_overrides: dict[str, Any] = dict(existing_overrides.get("metadata") or {})
    media_overrides = _update_media_overrides_from_form(form, defaults, existing_overrides.get("media") or {})
    link_overrides: dict[str, str] = normalize_linked_ids_map(existing_overrides.get("linked_ids"))

    # 1. Root / execution options
    for key in ("game_name", "application_path", "application_arguments", "config_app_path", "config_app_arguments"):
        if key not in form:
            continue
        raw_val = form.get(key)
        submitted = str(raw_val).strip() if raw_val is not None else ""
        default_val = str(defaults.get(key) or "").strip()
        if submitted != default_val and (submitted or key in ("application_arguments", "config_app_arguments")):
            root_overrides[key] = submitted
        else:
            root_overrides.pop(key, None)

    for prov_key in ("metadata_source", "media_source"):
        if prov_key not in form:
            continue
        submitted_src = str(form.get(prov_key) or "").strip().lower()
        if submitted_src:
            root_overrides[prov_key] = submitted_src
        else:
            root_overrides.pop(prov_key, None)

    # 2. Metadata & Media source priority ordering overrides (compared against source defaults)
    link_service = _get_link_service(base_dir)
    global_id, derived_links, _match_status = _resolve_link_info(link_service, source_id, game_id, manifest_game)
    caps = resolve_meta_capabilities(plugin if plugin is not None else game_mgr.config)
    priority_ctx = _collect_meta_source_priority_contexts(
        plugin=plugin,
        meta_orch=meta_orch,
        source_id=source_id,
        game_id=game_id,
        game_name=str(manifest_game.get("game_name") or catalog_game.get("game_name") or ""),
        derived_links=derived_links,
        overrides_data=existing_overrides,
        caps=caps,
        config=game_mgr.config,
    )
    for priority_field, ov_key, pin_key, default_key, items_key in (
        (
            "metadata_priority",
            "metadata_sources",
            "metadata_source",
            "metadata_default_order",
            "metadata_priority_items",
        ),
        ("media_priority", "media_sources", "media_source", "media_default_order", "media_priority_items"),
    ):
        if priority_field not in form:
            continue
        submitted_order = _extract_ordered_list(form.get(priority_field))
        default_order = list(priority_ctx[default_key])
        rendered_order = [str(item["provider"]) for item in priority_ctx[items_key]]
        if submitted_order == rendered_order:
            continue
        if submitted_order and submitted_order != default_order:
            root_overrides[ov_key] = submitted_order
        else:
            root_overrides.pop(ov_key, None)
        root_overrides.pop(pin_key, None)

    # 3. Manual provider ID edits -> overrides.linked_ids (removing auto-derived link only if explicitly cleared)
    link_updates: dict[str, str] = {}
    clean_src = source_id.strip().lower()
    raw_linked_dict = form.get("linked_ids")
    if isinstance(raw_linked_dict, dict):
        for prov, val in raw_linked_dict.items():
            key = str(prov).strip().lower()
            if key and key != clean_src:
                link_updates[key] = str(val or "").strip()

    for form_key, form_val in form.items():
        if isinstance(form_key, str) and form_key.startswith("link_") and len(form_key) > 5:
            prov = form_key[5:].strip().lower()
            if prov and prov != clean_src:
                cur_eff = str(priority_ctx["effective_links"].get(prov) or "")
                link_updates[prov] = _resolve_submitted_link_value(form_val, cur_eff)

    if link_updates:
        updated_derived = dict(derived_links)
        derived_changed = False
        for prov, val in link_updates.items():
            derived_val = str(derived_links.get(prov) or "").strip()
            if val:
                if val != derived_val:
                    link_overrides[prov] = val
                else:
                    link_overrides.pop(prov, None)
            else:
                link_overrides.pop(prov, None)
                if prov in updated_derived:
                    updated_derived.pop(prov, None)
                    derived_changed = True

        if derived_changed and global_id and link_service.get_record(global_id) is not None:
            link_service.set_links(
                global_id,
                updated_derived,
                source_id=source_id,
                game_name=str(manifest_game.get("game_name") or catalog_game.get("game_name") or game_id),
                preserve_native=True,
            )

    # 4. Metadata fields
    for key in DRAWER_META_ALL_FIELDS:
        if key not in form:
            continue
        raw_val = form.get(key)
        submitted = str(raw_val).strip() if raw_val is not None else ""
        default_val = str(defaults.get(key) or "").strip()
        if key in METADATA_LIST_FIELDS:
            allow_comma = key in _DRAWER_COMMA_SPLIT_FIELDS
            submitted_list = normalize_str_list(submitted, allow_comma=allow_comma)
            default_list = normalize_str_list(default_val, allow_comma=allow_comma)
            if submitted_list and not _str_lists_case_equal(submitted_list, default_list):
                meta_overrides[key] = submitted_list
            else:
                meta_overrides.pop(key, None)
        elif key in METADATA_SCORE_FIELDS:
            score = normalize_score(submitted)
            if score is not None and str(score) != default_val:
                meta_overrides[key] = score
            else:
                meta_overrides.pop(key, None)
        elif key == "max_players":
            if submitted.isdigit() and int(submitted) > 0 and str(int(submitted)) != default_val:
                meta_overrides["max_players"] = int(submitted)
            else:
                meta_overrides.pop("max_players", None)
        else:
            if submitted and submitted != default_val:
                meta_overrides[key] = submitted
            else:
                meta_overrides.pop(key, None)

    links_ov = normalize_web_links(meta_overrides.get("links"))
    submitted_link_keys: dict[str, Any] = {}
    for form_key, raw_url in form.items():
        if isinstance(form_key, str) and form_key.startswith("web_link_"):
            canon_lk = canonicalize_link_key(form_key[len("web_link_") :])
            if canon_lk:
                submitted_link_keys[canon_lk] = raw_url
    if submitted_link_keys:
        for lk, raw_url in submitted_link_keys.items():
            submitted_url = str(raw_url).strip() if raw_url is not None else ""
            default_url = str(defaults.get(f"web_link_{lk}") or "").strip()
            if (
                submitted_url
                and submitted_url.lower().startswith(("http://", "https://"))
                and submitted_url != default_url
            ):
                links_ov[lk] = submitted_url
            else:
                links_ov.pop(lk, None)
        if links_ov:
            meta_overrides["links"] = links_ov
        else:
            meta_overrides.pop("links", None)

    # Combine into override structure preserving unedited CLI/JSON fields
    combined_overrides: dict[str, Any] = dict(root_overrides)
    if meta_overrides:
        combined_overrides["metadata"] = meta_overrides
    if media_overrides:
        combined_overrides["media"] = media_overrides
    cleaned_link_overrides = normalize_linked_ids_map(link_overrides)
    if cleaned_link_overrides:
        combined_overrides["linked_ids"] = cleaned_link_overrides
    if isinstance(existing_overrides.get("extras"), dict) and existing_overrides["extras"]:
        combined_overrides["extras"] = dict(existing_overrides["extras"])

    if combined_overrides:
        OverrideService.set_override(
            source_id=source_id,
            game_id=game_id,
            overrides_dict=combined_overrides,
            game_mgr=game_mgr,
            base_dir=base_dir,
            replace=True,
        )
    else:
        OverrideService.remove_override(
            source_id=source_id,
            game_id=game_id,
            fields=None,
            game_mgr=game_mgr,
            base_dir=base_dir,
        )

    restore_cleared_overrides_from_sidecars(
        game_mgr, game_id, existing_overrides, combined_overrides, meta_orch=meta_orch
    )
    event_broker.publish("overrides.updated", {"source_id": source_id, "game_id": game_id})


def _save_game_override_sync(source_id: str, game_id: str, form: dict[str, Any]) -> dict[str, Any] | None:
    """Persist drawer edits and rebuild properties context off the event loop."""
    app = get_plugin_managers(source_id)
    if not app or not app.game_manager:
        return None
    _apply_drawer_edits(source_id, game_id, app.game_manager, form, meta_orch=app.meta_orchestrator)
    return _build_game_properties_context(source_id, game_id)


def _remove_game_override_sync(source_id: str, game_id: str) -> dict[str, Any] | None:
    """Clear game overrides, restore sidecar values, and rebuild properties context off the event loop."""
    app = get_plugin_managers(source_id)
    if not app or not app.game_manager:
        return None
    base_dir = getattr(app.game_manager, "base_dir", None)
    existing_overrides = OverrideService.get_overrides(source_id, game_id, base_dir=base_dir) or {}
    OverrideService.remove_override(
        source_id=source_id,
        game_id=game_id,
        fields=None,
        game_mgr=app.game_manager,
        base_dir=base_dir,
    )
    restore_cleared_overrides_from_sidecars(
        app.game_manager,
        game_id,
        existing_overrides,
        {},
        meta_orch=app.meta_orchestrator,
    )
    event_broker.publish("overrides.updated", {"source_id": source_id, "game_id": game_id})
    return _build_game_properties_context(source_id, game_id)


@pages_router.post("/ui/games/{source_id}/{game_id}/override", response_class=HTMLResponse)
async def save_game_override_endpoint(request: Request, source_id: str, game_id: str) -> HTMLResponse:
    """Save metadata, execution path overrides, and provider link edits for a game and re-render panel."""
    form = await _extract_form_data(request)
    game_ctx = await asyncio.to_thread(_save_game_override_sync, source_id, game_id, form)
    if game_ctx is None:
        raise HTTPException(status_code=404, detail="Platform source not found.")

    response = templates.TemplateResponse(
        request=request,
        name="fragments/game_properties_panel.html",
        context={"request": request, "game": game_ctx},
    )
    response.headers["HX-Trigger"] = "gameUpdated"
    return response


@pages_router.post("/ui/games/{source_id}/{game_id}/override/remove", response_class=HTMLResponse)
async def remove_game_override_endpoint(request: Request, source_id: str, game_id: str) -> HTMLResponse:
    """Clear overrides for a game and re-render panel."""
    game_ctx = await asyncio.to_thread(_remove_game_override_sync, source_id, game_id)
    if game_ctx is None:
        raise HTTPException(status_code=404, detail="Platform source not found.")

    response = templates.TemplateResponse(
        request=request,
        name="fragments/game_properties_panel.html",
        context={"request": request, "game": game_ctx},
    )
    response.headers["HX-Trigger"] = "gameUpdated"
    return response
