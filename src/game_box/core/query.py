from typing import Any

from game_box.core.base.managers.game_manager import BaseGameManager


def normalize_ignores_map(raw_ignores: Any) -> dict[str, Any]:
    """Normalize dict or sequence ignore collections into a {game_id: entry} mapping."""
    if isinstance(raw_ignores, dict):
        return {str(k): v for k, v in raw_ignores.items()}
    if isinstance(raw_ignores, (list, tuple, set, frozenset)):
        return {str(k): {"reason": "Ignored"} for k in raw_ignores}
    return {}


def get_game_status(catalog_game: dict[str, Any] | None, manifest_game: dict[str, Any] | None = None) -> list[str]:
    """Return standardized machine-readable state strings for a game."""
    catalog_game = catalog_game or {}
    manifest_game = manifest_game or {}

    in_manifest = bool(manifest_game)
    has_metadata = bool(manifest_game.get("metadata")) if in_manifest else False
    is_installed = bool(manifest_game.get("is_installed", False)) if in_manifest else False

    is_updated = False
    if is_installed and in_manifest and catalog_game:
        manifest_ver = manifest_game.get("game_version")
        catalog_ver = catalog_game.get("game_version")
        if catalog_ver and manifest_ver != catalog_ver:
            is_updated = True

    states: list[str] = []
    states.append("has_manifest" if in_manifest else "missing_manifest")
    states.append("is_installed" if is_installed else "not_installed")
    states.append("has_update" if is_updated else "no_update")
    states.append("has_metadata" if has_metadata else "missing_metadata")

    if manifest_game.get("is_broken"):
        states.append("is_broken")

    return states


def get_library_status(game_mgr: BaseGameManager, filters: dict[str, bool] | None = None) -> list[dict[str, Any]]:
    """Return a sorted list of status records for all catalog and manifest games."""
    filters = filters or {}

    catalog_data = game_mgr.catalog or {}
    manifest_data = game_mgr.manifest or {}
    ignored_ids = set(normalize_ignores_map(getattr(game_mgr, "ignores", None)).keys())

    all_ids = (set(catalog_data.keys()) | set(manifest_data.keys())) - ignored_ids
    results: list[dict[str, Any]] = []

    for game_id in all_ids:
        catalog_game = catalog_data.get(game_id) or {}
        manifest_game = manifest_data.get(game_id) or {}

        game_name = manifest_game.get("game_name") or catalog_game.get("game_name") or game_id
        states = get_game_status(catalog_game, manifest_game)

        if filters.get("installed") and "is_installed" not in states:
            continue
        if filters.get("not_installed") and "not_installed" not in states:
            continue
        if filters.get("missing_manifest") and "missing_manifest" not in states:
            continue
        if filters.get("missing_meta") and "missing_metadata" not in states:
            continue
        if filters.get("updated") and "has_update" not in states:
            continue

        results.append(
            {
                "game_id": game_id,
                "source_id": game_mgr.source_id,
                "source_name": game_mgr.source_name,
                "platform_id": game_mgr.platform_id,
                "platform_name": game_mgr.platform_name,
                "game_name": game_name,
                "status": states,
            }
        )

    return sorted(results, key=lambda x: (x.get("game_name") or "").lower())
