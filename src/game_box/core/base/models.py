import logging
import math
from typing import Any, NotRequired, TypedDict

logger = logging.getLogger(__name__)


# --- Shared Filename & Directory Constants ---

GAME_INFO_FILENAME = "!game.info"
METADATA_INFO_FILENAME = "!metadata.info"
MEDIA_INFO_FILENAME = "!media.info"
METADATA_FOLDER_NAME = "!metadata"
MEDIA_FOLDER_NAME = "!media"
IMAGES_FOLDER_NAME = "Images"
IMAGES_RAW_FOLDER_NAME = "raw"
IMAGES_OVERRIDE_FOLDER_NAME = "override"
IMAGES_PROCESSED_FOLDER_NAME = "processed"
CONFIG_BAT_FILENAME = "!config.bat"

PRESERVED_SIDECAR_NAMES: tuple[str, ...] = (
    GAME_INFO_FILENAME,
    METADATA_INFO_FILENAME,
    METADATA_FOLDER_NAME,
    MEDIA_INFO_FILENAME,
    MEDIA_FOLDER_NAME,
    CONFIG_BAT_FILENAME,
)

METADATA_LIST_FIELDS: tuple[str, ...] = (
    "developers",
    "publishers",
    "regions",
    "genres",
    "play_modes",
    "features",
    "tags",
    "series",
    "age_ratings",
)

METADATA_SCORE_FIELDS: tuple[str, ...] = (
    "critic_score",
    "community_score",
)

METADATA_INT_FIELDS: tuple[str, ...] = (
    "max_players",
    "critic_score",
    "community_score",
)

METADATA_FIELDS: tuple[str, ...] = (
    "title",
    "release_date",
    "release_type",
    "developers",
    "publishers",
    "regions",
    "genres",
    "play_modes",
    "features",
    "tags",
    "series",
    "age_ratings",
    "max_players",
    "critic_score",
    "community_score",
    "video_url",
    "links",
    "description",
)

LINK_KEY_ALIASES: dict[str, str] = {
    "official": "official_website",
    "website": "official_website",
    "homepage": "official_website",
    "official_website": "official_website",
    "wikipedia": "wikipedia",
    "wiki": "community_wiki",
    "wikia": "community_wiki",
    "fandom": "community_wiki",
    "community_wiki": "community_wiki",
    "steam": "steam",
    "gog": "gog",
    "epic": "epic",
    "epicgames": "epic",
    "xbox": "xbox",
    "discord": "discord",
    "youtube": "youtube",
    "twitch": "twitch",
    "reddit": "subreddit",
    "subreddit": "subreddit",
    "twitter": "twitter",
    "x": "twitter",
    "facebook": "facebook",
    "instagram": "instagram",
    "bluesky": "bluesky",
    "itch": "itch",
    "manual": "manual",
}

WEB_LINK_KEYS: tuple[str, ...] = tuple(dict.fromkeys(LINK_KEY_ALIASES.values()))
OVERRIDE_BOOL_FIELDS: tuple[str, ...] = ("is_favorite", "is_broken", "is_portable", "is_hidden")
OVERRIDE_BOOL_ALL_FIELDS: tuple[str, ...] = (*OVERRIDE_BOOL_FIELDS, "use_dosbox")

IMAGE_ASSET_SLOTS: tuple[str, ...] = ("cover", "hero", "logo", "icon", "background")


# --- Coercion Helpers ---


def _as_str(value: Any, default: str = "") -> str:
    """Coerce value to str, falling back to default when missing."""
    return str(value) if value is not None else default


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce value to int, falling back to default when missing or unparseable."""
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    """Coerce value to bool, falling back to default when missing."""
    if value is not None:
        if isinstance(value, bool):
            return value
        return str(value).lower() in ("true", "1", "yes", "on")
    return default


# --- Catalog (data/sources/<source_id>/catalog.json) ---


class CatalogGame(TypedDict):
    """A single discovered game entry in a source's catalog.json file."""

    game_id: str
    source_id: str
    game_name: str
    game_folder: NotRequired[str]
    game_version: NotRequired[str]
    hints: NotRequired[dict[str, str]]
    extras: NotRequired[dict[str, Any]]


_CATALOG_STRING_FIELDS = ("game_id", "source_id", "game_name", "game_folder", "game_version")


def normalize_catalog_game(entry: dict[str, Any]) -> dict[str, Any]:
    """Coerce known fields of a catalog game entry loaded from JSON."""
    normalized = dict(entry)
    for field in _CATALOG_STRING_FIELDS:
        if field in normalized:
            normalized[field] = _as_str(normalized[field])
    if "hints" in normalized:
        raw_hints = normalized["hints"]
        if isinstance(raw_hints, dict):
            normalized["hints"] = {
                _as_str(k).strip().lower(): _as_str(v).strip()
                for k, v in raw_hints.items()
                if k is not None and v is not None and str(k).strip() and str(v).strip()
            }
        else:
            normalized["hints"] = {}
    if "extras" in normalized and not isinstance(normalized["extras"], dict):
        normalized["extras"] = {}
    return normalized


def normalize_catalog_data(raw: Any) -> dict[str, Any]:
    """Coerce raw catalog.json data into a catalog mapping, skipping invalid entries."""
    if not isinstance(raw, dict):
        logger.warning("Catalog data is not a JSON object; treating as empty.")
        return {}
    return {str(key): normalize_catalog_game(entry) for key, entry in raw.items() if isinstance(entry, dict)}


# --- Manifest & Metadata / Media Schemas (data/sources/<source_id>/manifest.json) ---


class AdditionalApp(TypedDict):
    """An additional application or launch helper associated with a manifest game."""

    app_name: str
    app_path: str
    app_arguments: NotRequired[str]
    auto_run_before: NotRequired[bool]
    auto_run_after: NotRequired[bool]
    wait_for_exit: NotRequired[bool]


class MetadataRecord(TypedDict, total=False):
    """Normalized metadata payload stored in manifest.metadata and !metadata.info."""

    platform_id: str
    platform_name: str
    source_id: str
    source_name: str
    game_id: str
    metadata_dir: str
    metadata_source: str
    metadata_id: str
    title: str
    release_date: str
    release_type: str
    developers: list[str]
    publishers: list[str]
    regions: list[str]
    genres: list[str]
    play_modes: list[str]
    features: list[str]
    tags: list[str]
    series: list[str]
    age_ratings: list[str]
    max_players: int | None
    critic_score: int | None
    community_score: int | None
    video_url: str
    links: dict[str, str]
    description: str
    field_sources: dict[str, str]
    added_at: str
    updated_at: str


class AssetSources(TypedDict):
    """Provenance mapping for resolved media paths stored in manifest.media and !media.info."""

    image_paths: dict[str, str]
    video_paths: dict[str, str]
    manual_path: str
    music_path: str


def normalize_asset_sources(raw: Any) -> dict[str, Any]:
    """Normalize asset_sources into {image_paths, video_paths, manual_path, music_path}."""
    if not isinstance(raw, dict):
        return {"image_paths": {}, "video_paths": {}, "manual_path": "", "music_path": ""}

    raw_images = raw.get("image_paths")
    image_sources = (
        {_as_str(k): _as_str(v) for k, v in raw_images.items() if k is not None and _as_str(v)}
        if isinstance(raw_images, dict)
        else {}
    )
    raw_videos = raw.get("video_paths")
    video_sources = (
        {_as_str(k): _as_str(v) for k, v in raw_videos.items() if k is not None and _as_str(v)}
        if isinstance(raw_videos, dict)
        else {}
    )
    return {
        "image_paths": image_sources,
        "video_paths": video_sources,
        "manual_path": _as_str(raw.get("manual_path")),
        "music_path": _as_str(raw.get("music_path")),
    }


def _as_opt_nonneg_int(value: Any) -> int | None:
    """Coerce value to a non-negative int, returning None when absent or invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        parsed = int(value)
        return parsed if parsed >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = int(float(stripped))
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def normalize_str_list(raw: Any, *, allow_comma: bool = False) -> list[str]:
    """Normalize a list or delimited string into unique trimmed strings preserving order."""
    if raw is None:
        return []
    candidates: list[str] = []
    if isinstance(raw, str):
        text = raw.replace(",", ";") if allow_comma else raw
        candidates.extend(part.strip() for part in text.split(";"))
    elif isinstance(raw, list | tuple | set):
        for item in raw:
            if isinstance(item, dict):
                text = _as_str(item.get("name") or item.get("title") or item.get("value")).strip()
            else:
                text = _as_str(item).strip()
            if text:
                candidates.append(text)
    else:
        text = _as_str(raw).strip()
        if text:
            candidates.append(text)

    seen: set[str] = set()
    result: list[str] = []
    for candidate in candidates:
        if not candidate:
            continue
        key = candidate.casefold()
        if key not in seen:
            seen.add(key)
            result.append(candidate)
    return result


def normalize_score(raw: Any) -> int | None:
    """Coerce a review score into an integer percentage on 0-100, or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = raw.strip().rstrip("%").strip()
        if not raw:
            return None
    if not isinstance(raw, int | float | str):
        return None
    try:
        num = float(raw)
    except ValueError:
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return min(100, round(num))


def canonicalize_link_key(key: str) -> str:
    """Normalize a web link label into a canonical Playnite-aligned lowercase key."""
    raw_key = str(key or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not raw_key:
        return ""
    return LINK_KEY_ALIASES.get(raw_key, raw_key)


def normalize_web_links(raw: Any) -> dict[str, str]:
    """Normalize a web links mapping to canonical keys with valid HTTP(S) URLs."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        canon = canonicalize_link_key(_as_str(k))
        url = _as_str(v)
        if not canon or not url:
            continue
        if not url.lower().startswith(("http://", "https://")):
            continue
        cleaned.setdefault(canon, url)
    return cleaned


def normalize_override_metadata(raw: Any) -> dict[str, Any]:
    """Normalize a sparse override metadata dictionary according to typed field rules."""
    if not isinstance(raw, dict):
        return {}
    meta: dict[str, Any] = {}
    for field in METADATA_FIELDS:
        if field not in raw:
            continue
        val = raw.get(field)
        if field in METADATA_LIST_FIELDS:
            items = normalize_str_list(val)
            if items:
                meta[field] = items
        elif field == "links":
            links = normalize_web_links(val)
            if links:
                meta[field] = links
        elif field in METADATA_SCORE_FIELDS:
            score = normalize_score(val)
            if score is not None:
                meta[field] = score
        elif field == "max_players":
            players = _as_opt_nonneg_int(val)
            if players is not None and players > 0:
                meta[field] = players
        else:
            text = _as_str(val).strip()
            if text:
                meta[field] = text
    return meta


class MediaRecord(TypedDict, total=False):
    """Normalized media payload stored in manifest.media and !media.info."""

    platform_id: str
    platform_name: str
    source_id: str
    source_name: str
    game_id: str
    media_dir: str
    media_source: str
    media_id: str
    image_paths: dict[str, str]
    video_paths: dict[str, str]
    manual_path: str
    music_path: str
    asset_sources: AssetSources
    added_at: str
    updated_at: str


class ManifestGame(TypedDict):
    """A single managed game record in a source's manifest.json file."""

    global_id: NotRequired[str]
    platform_id: NotRequired[str]
    platform_name: NotRequired[str]
    source_id: NotRequired[str]
    source_name: NotRequired[str]
    game_id: str
    game_name: str
    game_folder: NotRequired[str]
    game_dir: NotRequired[str]
    game_version: NotRequired[str]
    application_path: NotRequired[str]
    application_arguments: NotRequired[str]
    config_app_path: NotRequired[str]
    config_app_arguments: NotRequired[str]
    is_installed: NotRequired[bool]
    is_favorite: NotRequired[bool]
    is_broken: NotRequired[bool]
    is_portable: NotRequired[bool]
    is_hidden: NotRequired[bool]
    use_dosbox: NotRequired[bool]
    dosbox_config_path: NotRequired[str]
    dosbox_version_path: NotRequired[str]
    install_size_bytes: NotRequired[int | None]
    status: NotRequired[str]
    progress: NotRequired[str]
    metadata_source: NotRequired[str]
    metadata_id: NotRequired[str]
    media_source: NotRequired[str]
    media_id: NotRequired[str]
    metadata: NotRequired[MetadataRecord]
    media: NotRequired[MediaRecord]
    addl_apps: NotRequired[list[AdditionalApp]]
    extras: NotRequired[dict[str, Any]]
    added_at: NotRequired[str]
    updated_at: NotRequired[str]


MANIFEST_KEY_ORDER: tuple[str, ...] = (
    "global_id",
    "platform_id",
    "platform_name",
    "source_id",
    "source_name",
    "game_id",
    "game_name",
    "game_folder",
    "game_dir",
    "game_version",
    "application_path",
    "application_arguments",
    "config_app_path",
    "config_app_arguments",
    "is_installed",
    "is_favorite",
    "is_broken",
    "is_portable",
    "is_hidden",
    "use_dosbox",
    "dosbox_config_path",
    "dosbox_version_path",
    "install_size_bytes",
    "status",
    "progress",
    "metadata_source",
    "metadata_id",
    "media_source",
    "media_id",
    "metadata",
    "media",
    "addl_apps",
    "custom_fields",
    "extras",
    "added_at",
    "updated_at",
)

_MANIFEST_STRING_FIELDS = (
    "global_id",
    "platform_id",
    "platform_name",
    "source_id",
    "source_name",
    "game_id",
    "game_name",
    "game_folder",
    "game_dir",
    "game_version",
    "application_path",
    "application_arguments",
    "config_app_path",
    "config_app_arguments",
    "dosbox_config_path",
    "dosbox_version_path",
    "status",
    "progress",
    "metadata_source",
    "metadata_id",
    "media_source",
    "media_id",
    "added_at",
    "updated_at",
)

_MANIFEST_BOOL_FIELDS = ("is_installed", "is_favorite", "is_broken", "is_portable", "is_hidden", "use_dosbox")


def reorder_manifest_game_keys(entry: dict[str, Any]) -> dict[str, Any]:
    """Return entry with canonical MANIFEST_KEY_ORDER first and any unknown keys preserved after."""
    ordered: dict[str, Any] = {key: entry[key] for key in MANIFEST_KEY_ORDER if key in entry}
    for key, val in entry.items():
        if key not in ordered:
            ordered[key] = val
    return ordered


def normalize_manifest_game(entry: dict[str, Any]) -> dict[str, Any]:
    """Coerce known scalar fields of a manifest game entry loaded from JSON."""
    normalized = dict(entry)
    for field in _MANIFEST_STRING_FIELDS:
        if field in normalized:
            normalized[field] = _as_str(normalized[field])
    for field in _MANIFEST_BOOL_FIELDS:
        if field in normalized:
            normalized[field] = _as_bool(normalized[field])
    if "install_size_bytes" in normalized:
        normalized["install_size_bytes"] = _as_opt_nonneg_int(normalized["install_size_bytes"])
    if "extras" in normalized and not isinstance(normalized["extras"], dict):
        normalized["extras"] = {}
    return normalized


def normalize_manifest_data(raw: Any) -> dict[str, Any]:
    """Coerce raw manifest.json data into a manifest mapping, skipping invalid entries."""
    if not isinstance(raw, dict):
        logger.warning("Manifest data is not a JSON object; treating as empty.")
        return {}
    return {str(key): normalize_manifest_game(entry) for key, entry in raw.items() if isinstance(entry, dict)}


# --- Provider Fetch & Search Contracts (managers/meta/ -> MetaOrchestrator) ---


class MetaSearchResult(TypedDict):
    """Normalized candidate returned by a MetaManager search() call."""

    meta_source: str
    meta_id: str
    title: str
    release_year: NotRequired[str]
    developer: NotRequired[str]
    cover_url: NotRequired[str]
    score: NotRequired[float]
    raw: NotRequired[dict[str, Any]]


class MediaAssetUrls(TypedDict, total=False):
    """Provider-discovered media download URLs partitioned by slot."""

    image_urls: dict[str, list[str]]
    video_urls: dict[str, list[str]]
    manual_urls: list[str]
    music_urls: list[str]
    raw: dict[str, Any]


class MetaFetchResult(TypedDict):
    """Normalized metadata payload + raw API snapshot returned by fetch_metadata()."""

    meta_source: str
    meta_id: str
    metadata: dict[str, Any]
    raw: NotRequired[dict[str, Any]]


# --- Linked IDs (data/linked_ids.json) ---


class LinkedRecord(TypedDict):
    """Centralized cross-source link registry entry keyed by global_id."""

    global_id: str
    source_id: str
    game_name: str
    match_status: str
    linked_ids: dict[str, str]
    added_at: NotRequired[str]
    updated_at: NotRequired[str]


def normalize_linked_ids_map(raw: Any) -> dict[str, str]:
    """Coerce a provider-to-ID mapping to trimmed lowercase keys and non-empty strings."""
    if not isinstance(raw, dict):
        return {}
    return {
        _as_str(k).strip().lower(): _as_str(v).strip()
        for k, v in raw.items()
        if k is not None and v is not None and _as_str(k).strip() and _as_str(v).strip()
    }


def normalize_source_order(raw: Any) -> list[str]:
    """Coerce a sequence of provider keys to a deduplicated lowercase list preserving order."""
    if not isinstance(raw, (list, tuple)):
        return []
    ordered: list[str] = []
    seen: set[str] = set()
    for item in raw:
        key = _as_str(item).strip().lower()
        if key and key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered


def normalize_linked_record(entry: Any) -> dict[str, Any]:
    """Coerce a single entry in data/linked_ids.json."""
    if not isinstance(entry, dict):
        return {}
    normalized = dict(entry)
    for field in ("global_id", "source_id", "game_name", "match_status", "added_at", "updated_at"):
        if field in normalized:
            normalized[field] = _as_str(normalized[field])
    normalized["linked_ids"] = normalize_linked_ids_map(normalized.get("linked_ids"))
    return normalized


def normalize_linked_ids_data(raw: Any) -> dict[str, Any]:
    """Coerce raw linked_ids.json data into a dict keyed by global_id."""
    if not isinstance(raw, dict):
        logger.warning("Linked IDs data is not a JSON object; treating as empty.")
        return {}
    return {str(key): normalize_linked_record(entry) for key, entry in raw.items() if isinstance(entry, dict)}


# --- Jobs (data/app/jobs.db) ---


class JobRecord(TypedDict):
    """A single background job execution record persisted in the jobs database."""

    id: str
    command: str
    category: str
    status: str
    exit_code: int | None
    created_at: float
    finished_at: float | None
    title: NotRequired[str | None]
    operation: NotRequired[str | None]
    lock_group: NotRequired[str | None]
    started_at: NotRequired[float | None]
    result: NotRequired[dict[str, Any] | None]
    error: NotRequired[str | None]


# --- Ignores (ignores/<source_id>.json) ---


class IgnoreEntry(TypedDict, total=False):
    """A single ignored game entry in a source's ignores file, keyed by game_id."""

    game_name: str
    reason: str
    ignored_at: str


def normalize_ignore_entry(entry: Any) -> dict[str, Any]:
    """Coerce a hand-edited ignore entry, requiring a JSON object."""
    if not isinstance(entry, dict):
        return {}
    normalized = dict(entry)
    for field in ("game_name", "reason", "ignored_at"):
        if field in normalized:
            normalized[field] = _as_str(normalized[field])
    return normalized


def normalize_ignores_data(raw: Any) -> dict[str, Any]:
    """Coerce raw ignores file data into a mapping keyed by game_id."""
    if not isinstance(raw, dict):
        logger.warning("Ignores data is not a JSON object; treating as empty.")
        return {}
    return {str(key): normalize_ignore_entry(entry) for key, entry in raw.items() if isinstance(entry, dict)}


# --- Overrides (overrides/<source_id>.json) ---


class OverrideMedia(TypedDict, total=False):
    """Per-game media path overrides nested under OverrideEntry['media']."""

    image_paths: dict[str, str]
    video_paths: dict[str, str]
    manual_path: str
    music_path: str


def normalize_override_media(raw: Any) -> dict[str, Any]:
    """Coerce an OverrideMedia dictionary into normalized image_paths, video_paths, manual_path, music_path."""
    if not isinstance(raw, dict):
        return {}
    normalized: dict[str, Any] = {}
    for dict_key in ("image_paths", "video_paths"):
        if dict_key in raw:
            sub = raw.get(dict_key)
            if isinstance(sub, dict):
                cleaned = {
                    _as_str(k).strip().lower() if dict_key == "image_paths" else _as_str(k).strip(): _as_str(v).strip()
                    for k, v in sub.items()
                    if k is not None and v is not None and _as_str(k).strip() and _as_str(v).strip()
                }
                if cleaned:
                    normalized[dict_key] = cleaned
    for str_key in ("manual_path", "music_path"):
        if str_key in raw and raw.get(str_key) is not None:
            val = _as_str(raw.get(str_key)).strip()
            if val:
                normalized[str_key] = val
    return normalized


class OverrideEntry(TypedDict, total=False):
    """Flat manual overrides for a game, keyed strictly by game_id."""

    game_name: str
    metadata_source: str
    metadata_id: str
    media_source: str
    media_id: str
    metadata_sources: list[str]
    media_sources: list[str]
    linked_ids: dict[str, str]
    application_path: str
    application_arguments: str
    config_app_path: str
    config_app_arguments: str
    dosbox_config_path: str
    dosbox_version_path: str
    is_favorite: bool
    is_broken: bool
    is_portable: bool
    is_hidden: bool
    use_dosbox: bool
    status: str
    progress: str
    metadata: dict[str, Any]
    media: OverrideMedia
    extras: dict[str, Any]


_OVERRIDE_STRING_FIELDS = (
    "game_name",
    "metadata_source",
    "metadata_id",
    "media_source",
    "media_id",
    "application_path",
    "application_arguments",
    "config_app_path",
    "config_app_arguments",
    "dosbox_config_path",
    "dosbox_version_path",
    "status",
    "progress",
)


def normalize_override_entry(entry: Any) -> dict[str, Any]:
    """Coerce an override entry loaded from JSON."""
    if not isinstance(entry, dict):
        return {}
    normalized = dict(entry)
    for field in _OVERRIDE_STRING_FIELDS:
        if field in normalized:
            normalized[field] = _as_str(normalized[field])
    for field in OVERRIDE_BOOL_ALL_FIELDS:
        if field in normalized:
            normalized[field] = _as_bool(normalized[field])
    for list_field in ("metadata_sources", "media_sources"):
        if list_field in normalized:
            cleaned_list = normalize_source_order(normalized[list_field])
            if cleaned_list:
                normalized[list_field] = cleaned_list
            else:
                normalized.pop(list_field, None)
    if "linked_ids" in normalized:
        cleaned_links = normalize_linked_ids_map(normalized["linked_ids"])
        if cleaned_links:
            normalized["linked_ids"] = cleaned_links
        else:
            normalized.pop("linked_ids", None)
    if "metadata" in normalized:
        if isinstance(normalized["metadata"], dict):
            cleaned_meta = normalize_override_metadata(normalized["metadata"])
            if cleaned_meta:
                normalized["metadata"] = cleaned_meta
            else:
                normalized.pop("metadata", None)
        else:
            normalized["metadata"] = {}
    if "extras" in normalized:
        if isinstance(normalized["extras"], dict):
            if not normalized["extras"]:
                normalized.pop("extras", None)
        else:
            normalized.pop("extras", None)
    if "media" in normalized:
        cleaned_media = normalize_override_media(normalized["media"])
        if cleaned_media:
            normalized["media"] = cleaned_media
        else:
            normalized.pop("media", None)
    return normalized


def normalize_overrides_data(raw: Any) -> dict[str, Any]:
    """Coerce raw overrides file data into a flat mapping keyed by game_id."""
    if not isinstance(raw, dict):
        logger.warning("Overrides data is not a JSON object; treating as empty.")
        return {}
    return {str(key): normalize_override_entry(entry) for key, entry in raw.items() if isinstance(entry, dict)}
