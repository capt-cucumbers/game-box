"""Canonical machine command builders and human-readable task titles."""

from collections.abc import Callable, Mapping
from typing import Any

_ACTION_LABELS: dict[str, str] = {
    "startup_auto_sync": "Startup Auto-Sync",
    "sync": "Sync",
    "sync_game": "Sync",
    "install": "Install",
    "install_game": "Install",
    "update": "Update",
    "update_game": "Update",
    "verify": "Verify",
    "verify_game": "Verify",
    "move": "Move",
    "move_game": "Move",
    "remove": "Remove",
    "remove_game": "Remove",
    "auth": "Authenticate",
    "import": "Import",
    "ignore": "Ignore",
    "clear_ignores": "Clear Ignores",
    "link": "Link IDs",
    "download_meta": "Download Meta",
    "download_metadata": "Download Metadata",
    "download_media": "Download Media",
    "import_meta": "Import Meta",
    "import_metadata": "Import Metadata",
    "import_media": "Import Media",
}

_DOTTED_ACTION_MAP: dict[str, str] = {
    "startup.auto_sync": "Startup Auto-Sync",
    "operations.sync": "Sync",
    "operations.update": "Update",
    "operations.verify": "Verify",
    "operations.ignores.add": "Ignore",
    "operations.ignores.clear": "Clear Ignores",
    "meta.links": "Link IDs",
}

_QUALIFIER_LABELS: dict[str, str] = {
    "missing": "Missing",
    "all": "All",
    "updated": "Updated",
    "duplicates_only": "Duplicates Only",
    "single": "Single",
}

_FALLBACK_SOURCE_NAMES: dict[str, str] = {
    "steam": "Steam",
    "epic": "Epic Games",
    "gog": "GOG.com",
    "gog_games": "GOG-games.to",
    "amazon": "Amazon Games",
    "grabbed": "Grabbed",
    "local": "Local",
    "xbox": "Xbox",
    "depot": "Depot",
}

_MODULE_LABELS: dict[str, str] = {
    "ignoresgenerator": "Ignores Generator",
    "launchboxupdater": "LaunchBox Updater",
    "playniteupdater": "Playnite Updater",
    "nonsteamupdater": "Non-Steam Updater",
    "backuphandler": "Backup Handler",
}

_MODULE_ACTION_PREFIXES: tuple[tuple[str, str], ...] = (
    ("ignores_", "Ignores Generator"),
    ("launchbox_", "LaunchBox Updater"),
    ("playnite_", "Playnite Updater"),
    ("nonsteam_", "Non-Steam Updater"),
    ("backuphandler_", "Backup Handler"),
)


def _humanize_slug(raw: str) -> str:
    """Convert snake_case or hyphenated identifiers into Title Case words."""
    return " ".join(part.capitalize() for part in raw.replace("-", "_").split("_") if part)


def resolve_source_display_name(source_id: str | None, registry: Mapping[str, Any] | None = None) -> str:
    """Resolve a human-readable source name from registry plugins or known storefront defaults."""
    key = (source_id or "").strip().lower()
    if not key:
        return "All Sources"
    if key == "all":
        return "All Sources"
    if registry and key in registry:
        name = str(getattr(registry[key], "source_name", "") or "").strip()
        if name:
            return name
    return _FALLBACK_SOURCE_NAMES.get(key) or _humanize_slug(key)


def resolve_game_display_name(app: Any, game_id: str | None) -> str:
    """Resolve a human-readable game title from cached manifest/catalog data if available."""
    gid = (game_id or "").strip()
    if not gid or app is None:
        return gid
    gm = getattr(app, "game_manager", None)
    if gm is None:
        return gid
    for source_map in (getattr(gm, "manifest", None), getattr(gm, "catalog", None)):
        if isinstance(source_map, Mapping):
            entry = source_map.get(gid)
            if isinstance(entry, Mapping):
                name = str(entry.get("game_name") or "").strip()
                if name:
                    return name
    return gid


def format_scope_title(action: str, scope: str | None = None, qualifier: str | None = None) -> str:
    """Format a uniform '<Action> · <Scope> (<Qualifier>)' task title."""
    base = f"{action} · {scope}" if scope else action
    if qualifier:
        return f"{base} ({qualifier})"
    return base


def format_bulk_task(
    action_key: str,
    *,
    targets: list[dict[str, str]] | None = None,
    source_id: str | None = None,
    selection: str | None = None,
    registry: Mapping[str, Any] | None = None,
    resolve_game: Callable[[str, str], str] | None = None,
) -> tuple[str, str]:
    """Build canonical (command, title) for library, meta, or link bulk/targeted operations."""
    action_label = _ACTION_LABELS.get(action_key, _humanize_slug(action_key))
    if targets:
        if len(targets) == 1:
            clean_src = str(targets[0].get("source_id") or "").strip().lower()
            gid = str(targets[0].get("game_id") or "").strip()
            src_label = resolve_source_display_name(clean_src, registry)
            game_label = resolve_game(clean_src, gid) if resolve_game and gid else gid
            parts = [p for p in (action_label, src_label, game_label) if p]
            cmd_parts = [p for p in (action_key, clean_src, gid) if p]
            return ":".join(cmd_parts), " · ".join(parts)
        return f"{action_key}:selected:{len(targets)}", f"{action_label} · {len(targets)} Selected"

    clean_src = (source_id or "").strip().lower() or "all"
    src_label = resolve_source_display_name(clean_src, registry)
    if selection:
        qual = _QUALIFIER_LABELS.get(selection, _humanize_slug(selection))
        return f"{action_key}:{clean_src}:{selection}", format_scope_title(action_label, src_label, qual)
    return f"{action_key}:{clean_src}", format_scope_title(action_label, src_label)


def format_source_or_game_task(
    action_key: str,
    *,
    source_id: str,
    plugin: Any = None,
    app: Any = None,
    game_id: str | None = None,
    selection: str | None = None,
    game_name_override: str | None = None,
    keep_action_on_single: bool = False,
) -> tuple[str, str]:
    """Build canonical (command, title) for a single-source or single-game operation."""
    clean_src = source_id.strip().lower()
    src_label = str(getattr(plugin, "source_name", "") or "").strip() or resolve_source_display_name(clean_src)
    action_label = _ACTION_LABELS.get(action_key, _humanize_slug(action_key))
    gid = (game_id or "").strip()

    if gid:
        cmd_action = action_key if keep_action_on_single or action_key.endswith("_game") else f"{action_key}_game"
        game_label = (game_name_override or "").strip() or resolve_game_display_name(app, gid)
        return f"{cmd_action}:{clean_src}:{gid}", f"{action_label} · {src_label} · {game_label}"
    if selection:
        qual = _QUALIFIER_LABELS.get(selection, _humanize_slug(selection))
        return f"{action_key}:{clean_src}:{selection}", format_scope_title(action_label, src_label, qual)
    if game_name_override and game_name_override.strip():
        return f"{action_key}:{clean_src}", f"{action_label} · {src_label} · {game_name_override.strip()}"
    return f"{action_key}:{clean_src}", format_scope_title(action_label, src_label)


def format_module_task(
    *,
    action_id: str,
    module_name: str | None = None,
    source_id: str | None = None,
    source_name: str | None = None,
    game_id: str | None = None,
    game_name: str | None = None,
) -> tuple[str, str]:
    """Build canonical (command, title) for a registered module action."""
    slug = action_id.removeprefix("opt_")
    clean_src = (source_id or "").strip().lower()
    if not clean_src:
        for known_src in sorted(_FALLBACK_SOURCE_NAMES, key=len, reverse=True):
            if slug.endswith(f"_{known_src}"):
                clean_src = known_src
                break
    if clean_src and slug.endswith(f"_{clean_src}"):
        slug = slug[: -(len(clean_src) + 1)]

    mod_key = (module_name or "").strip().lower().replace(" ", "")
    mod_label = _MODULE_LABELS.get(mod_key) or (module_name.strip() if module_name and module_name.strip() else None)
    action_slug = slug
    for prefix, mapped_label in _MODULE_ACTION_PREFIXES:
        if slug.startswith(prefix):
            mod_label = mod_label or mapped_label
            action_slug = slug[len(prefix) :]
            break

    clean_gid = (game_id or "").strip()
    cmd_parts = ["module", slug]
    if clean_src:
        cmd_parts.append(clean_src)
    if clean_gid:
        cmd_parts.append(clean_gid)

    action_label = _humanize_slug(action_slug)
    title_parts = [mod_label] if mod_label else ["Module"]
    title_parts.append(action_label or _humanize_slug(slug))
    if source_name or clean_src:
        title_parts.append(source_name or resolve_source_display_name(clean_src))
    game_label = (game_name or clean_gid).strip()
    if game_label:
        title_parts.append(game_label)
    return ":".join(cmd_parts), " · ".join(title_parts)


def format_scheduled_task_title(task_id: str) -> str:
    """Build a short, user-friendly title for a scheduled task (e.g. 'Scheduled · Source Sync')."""
    label = _humanize_slug(str(task_id or "").strip()) or "Task"
    return f"Scheduled · {label}"


def format_legacy_job_title(command: str | None, operation: str | None = None) -> str:
    """Format a raw or historical job command/operation string into a standardized task title."""
    cmd = str(command or "").strip()
    if not cmd:
        return _DOTTED_ACTION_MAP.get(operation or "", _humanize_slug(operation or "task"))

    if cmd in _ACTION_LABELS:
        return _ACTION_LABELS[cmd]
    if cmd in _DOTTED_ACTION_MAP:
        scope = "All Sources" if cmd.startswith("operations.") or cmd == "meta.links" else None
        return format_scope_title(_DOTTED_ACTION_MAP[cmd], scope)

    if cmd.startswith("schedule:"):
        return format_scheduled_task_title(cmd.split(":", 1)[1])

    if cmd.startswith(("module:", "global_action:")):
        raw = cmd.split(":", 1)[1]
        parts = raw.split(":")
        src = parts[1] if len(parts) > 1 else None
        gid = parts[2] if len(parts) > 2 else None
        _, title = format_module_task(action_id=parts[0], source_id=src, game_id=gid)
        return title

    if cmd.startswith("meta.download:") or cmd.startswith("meta.import:"):
        head, *rest = cmd.split(":")
        mode = head.split(".", 1)[1]
        scope = rest[0] if rest else "meta"
        selection = rest[1] if len(rest) > 1 else None
        action_label = _ACTION_LABELS.get(f"{mode}_{scope}", f"{_humanize_slug(mode)} {_humanize_slug(scope)}")
        qual = _QUALIFIER_LABELS.get(selection or "", _humanize_slug(selection or "")) if selection else None
        return format_scope_title(action_label, "All Sources", qual)

    if ":" not in cmd:
        return _humanize_slug(cmd.replace(".", "_"))

    parts = cmd.split(":")
    head = parts[0]
    rest = parts[1:]

    if head in _DOTTED_ACTION_MAP:
        action_label = _DOTTED_ACTION_MAP[head]
        qual = _QUALIFIER_LABELS.get(rest[0], _humanize_slug(rest[0])) if rest else None
        return format_scope_title(action_label, "All Sources", qual)

    action_label = _ACTION_LABELS.get(head, _humanize_slug(head))
    if not rest:
        return action_label

    if rest[0] == "selected" and len(rest) >= 2:
        scope_label = f"{rest[1]} Selected"
        extra = rest[2:]
    else:
        scope_label = resolve_source_display_name(rest[0])
        extra = rest[1:]

    if not extra:
        return format_scope_title(action_label, scope_label)
    if len(extra) == 1 and extra[0] in _QUALIFIER_LABELS:
        return format_scope_title(action_label, scope_label, _QUALIFIER_LABELS[extra[0]])
    return " · ".join([action_label, scope_label, *extra])
