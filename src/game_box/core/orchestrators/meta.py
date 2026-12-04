import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from game_box.core.base.config import BASE_DIR, MetaPolicyConfig
from game_box.core.base.managers.meta_manager import BaseMetaManager
from game_box.core.base.models import (
    IMAGE_ASSET_SLOTS,
    IMAGES_FOLDER_NAME,
    IMAGES_OVERRIDE_FOLDER_NAME,
    IMAGES_PROCESSED_FOLDER_NAME,
    IMAGES_RAW_FOLDER_NAME,
    MEDIA_FOLDER_NAME,
    MEDIA_INFO_FILENAME,
    METADATA_FIELDS,
    METADATA_FOLDER_NAME,
    METADATA_INFO_FILENAME,
    METADATA_LIST_FIELDS,
    METADATA_SCORE_FIELDS,
    normalize_asset_sources,
    normalize_linked_ids_map,
    normalize_score,
    normalize_source_order,
    normalize_str_list,
    normalize_web_links,
)
from game_box.core.registry import load_meta_providers
from game_box.core.services.image_processor import ImageProcessor
from game_box.core.services.link_service import LinkService
from game_box.core.services.override_service import OverrideService
from game_box.core.utils import (
    get_url_ext,
    make_dir_if_none,
    now_iso,
    read_json,
    remove_dir_if_exists,
    write_json,
)

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp", ".ico")
_IGDB_BRIDGE_PROVIDERS: frozenset[str] = frozenset({"steam", "gog", "epic", "amazon", "xbox", "igdb"})


def _coerce_meta_value(field: str, val: Any) -> Any:
    """Coerce a raw metadata value to its canonical field type."""
    if field in METADATA_LIST_FIELDS:
        return normalize_str_list(val)
    if field == "links":
        return normalize_web_links(val)
    if field in METADATA_SCORE_FIELDS:
        return normalize_score(val)
    if field == "max_players":
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        return None
    return str(val).strip() if val is not None else ""


def _has_meta_value(field: str, val: Any) -> bool:
    """Return True when a metadata value is populated for its typed field kind."""
    if val is None:
        return False
    coerced = _coerce_meta_value(field, val)
    if field in METADATA_LIST_FIELDS or field == "links":
        return bool(coerced)
    if field in METADATA_SCORE_FIELDS or field == "max_players":
        return coerced is not None
    return bool(coerced)


def _normalize_sidecar_metadata(raw_meta: dict[str, Any]) -> dict[str, Any]:
    """Ensure canonical typed fields are present on an imported !metadata.info dict."""
    normalized = dict(raw_meta)
    for field in METADATA_FIELDS:
        if field == "max_players":
            val = _coerce_meta_value(field, normalized.get(field))
            normalized[field] = val if isinstance(val, int) and val > 0 else 1
        elif field in METADATA_LIST_FIELDS:
            normalized[field] = normalize_str_list(normalized.get(field))
        elif field == "links":
            normalized[field] = normalize_web_links(normalized.get(field))
        elif field in METADATA_SCORE_FIELDS:
            normalized[field] = normalize_score(normalized.get(field))
        else:
            normalized[field] = _coerce_meta_value(field, normalized.get(field))
    raw_fs = normalized.get("field_sources")
    fs_map = raw_fs if isinstance(raw_fs, dict) else {}
    normalized["field_sources"] = {f: str(fs_map.get(f) or "") for f in METADATA_FIELDS}
    return normalized


def _build_sidecar_identity_envelope(
    *,
    platform_id: str,
    platform_name: str,
    source_id: str,
    source_name: str,
    game_id: str,
) -> dict[str, str]:
    """Build the ordered identity envelope shared by metadata and media records."""
    envelope: dict[str, str] = {}
    if platform_id:
        envelope["platform_id"] = platform_id
    if platform_name:
        envelope["platform_name"] = platform_name
    envelope["source_id"] = source_id
    if source_name:
        envelope["source_name"] = source_name
    envelope["game_id"] = game_id
    return envelope


def _apply_sidecar_envelope(
    record: dict[str, Any],
    *,
    envelope: dict[str, str],
    dir_key: str,
    dir_value: str,
) -> dict[str, Any]:
    """Return record with the ordered identity envelope and directory field placed first."""
    header: dict[str, Any] = dict(envelope)
    header[dir_key] = dir_value
    for key, val in record.items():
        if key not in header:
            header[key] = val
    return header


def describe_meta_scope(*, include_metadata: bool = True, include_media: bool = True) -> str:
    """Return a human-readable scope label for metadata/media operations."""
    if include_metadata and include_media:
        return "metadata & media"
    if include_metadata:
        return "metadata"
    if include_media:
        return "media"
    return "metadata/media"


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """Atomically write binary content to path in the same directory."""
    make_dir_if_none(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _find_slot_file(directory: Path, prefix: str, *, exact_stem: bool = False) -> Path | None:
    """Locate the first supported image file matching prefix inside directory."""
    if not directory.is_dir():
        return None
    target = prefix.lower()
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() not in _IMAGE_EXTENSIONS:
            continue
        stem = path.stem.lower()
        if exact_stem:
            if stem == target:
                return path
        elif stem == target or stem.endswith(f"_{target}"):
            return path
    return None


class MetaOrchestrator:
    """Coordinates metadata/media providers, cross-source link matching, backfill, caching, and sidecars."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        providers: dict[str, BaseMetaManager] | None = None,
        link_service: LinkService | None = None,
        policy: MetaPolicyConfig | None = None,
    ) -> None:
        """Initialize MetaOrchestrator with discovered providers, LinkService, and [meta] policy."""
        self.base_dir: Path = Path(base_dir or BASE_DIR)
        self.policy: MetaPolicyConfig = policy or MetaPolicyConfig.load()
        self.link_service: LinkService = link_service or LinkService(self.base_dir)
        if providers is not None:
            self.providers: dict[str, BaseMetaManager] = {k.strip().lower(): v for k, v in providers.items()}
        else:
            discovered = load_meta_providers()
            self.providers = {name: desc.manager_class() for name, desc in discovered.items()}

    # -- Path & Sidecar Resolution --

    @staticmethod
    def resolve_metadata_dir(
        game_id: str,
        *,
        game_dir: str | Path = "",
        metadata_root_dir: str | Path | None = None,
    ) -> Path | None:
        """Resolve the absolute metadata directory for game_id."""
        if metadata_root_dir:
            return Path(metadata_root_dir).resolve() / str(game_id)
        if game_dir:
            return Path(game_dir).resolve() / METADATA_FOLDER_NAME
        return None

    @staticmethod
    def resolve_media_dir(
        game_id: str,
        *,
        game_dir: str | Path = "",
        media_root_dir: str | Path | None = None,
    ) -> Path | None:
        """Resolve the absolute media directory for game_id."""
        if media_root_dir:
            return Path(media_root_dir).resolve() / str(game_id)
        if game_dir:
            return Path(game_dir).resolve() / MEDIA_FOLDER_NAME
        return None

    def relocate_game_sidecars(
        self,
        game_id: str,
        new_game_dir: str | Path,
        *,
        metadata_root_dir: str | Path | None = None,
        media_root_dir: str | Path | None = None,
        manifest_entry: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, Any] | None]:
        """Rewrite co-located !metadata.info / !media.info dir pointers after a game directory move."""
        updated_metadata: dict[str, Any] | None = None
        updated_media: dict[str, Any] | None = None

        if not metadata_root_dir:
            new_metadata_dir = self.resolve_metadata_dir(game_id, game_dir=new_game_dir)
            if new_metadata_dir and (metadata_info_path := new_metadata_dir / METADATA_INFO_FILENAME).is_file():
                metadata_data = read_json(metadata_info_path, default={})
                if isinstance(metadata_data, dict):
                    metadata_data = _normalize_sidecar_metadata(metadata_data)
                    ts = now_iso()
                    metadata_data["metadata_dir"] = str(new_metadata_dir)
                    metadata_data.setdefault("added_at", str(metadata_data.get("updated_at") or ts))
                    metadata_data["updated_at"] = ts
                    write_json(metadata_info_path, metadata_data)
                    updated_metadata = metadata_data
                    if manifest_entry and isinstance(manifest_entry.get("metadata"), dict):
                        manifest_entry["metadata"]["metadata_dir"] = str(new_metadata_dir)
                        manifest_entry["metadata"].setdefault("added_at", metadata_data["added_at"])
                        manifest_entry["metadata"]["updated_at"] = ts

        if not media_root_dir:
            new_media_dir = self.resolve_media_dir(game_id, game_dir=new_game_dir)
            if new_media_dir and (media_info_path := new_media_dir / MEDIA_INFO_FILENAME).is_file():
                media_data = read_json(media_info_path, default={})
                if isinstance(media_data, dict):
                    ts = now_iso()
                    media_data["media_dir"] = str(new_media_dir)
                    media_data.setdefault("added_at", str(media_data.get("updated_at") or ts))
                    media_data["updated_at"] = ts
                    write_json(media_info_path, media_data)
                    updated_media = media_data
                    if manifest_entry and isinstance(manifest_entry.get("media"), dict):
                        manifest_entry["media"]["media_dir"] = str(new_media_dir)
                        manifest_entry["media"].setdefault("added_at", media_data["added_at"])
                        manifest_entry["media"]["updated_at"] = ts

        return {"metadata": updated_metadata, "media": updated_media}

    # -- Provider Selection & Graceful Degradation --

    def _active_provider(self, meta_source: str) -> BaseMetaManager | None:
        """Return configured provider instance, or log a warning and skip cleanly."""
        key = str(meta_source or "").strip().lower()
        if not key:
            return None
        provider = self.providers.get(key)
        if provider is None:
            logger.warning(f"Metadata provider '{key}' is not registered; skipping.")
            return None
        if not provider.is_configured():
            logger.warning(f"Metadata provider '{key}' is disabled or unconfigured; skipping.")
            return None
        return provider

    def _resolve_override_entry(
        self,
        override_entry: dict[str, Any] | None,
        source_id: str,
        game_id: str,
    ) -> dict[str, Any]:
        """Return caller-supplied override_entry, falling back to persisted overrides when omitted."""
        if isinstance(override_entry, dict):
            return override_entry
        if source_id and game_id:
            return OverrideService.get_overrides(source_id, game_id, base_dir=self.base_dir)
        return {}

    def _effective_linked_ids(
        self,
        base_links: dict[str, str],
        override_entry: dict[str, Any] | None = None,
        *,
        source_id: str = "",
        game_id: str = "",
    ) -> dict[str, str]:
        """Overlay manual overrides.linked_ids onto auto-derived links, keeping native ID immutable."""
        merged = dict(base_links)
        clean_src = str(source_id or "").strip().lower()
        clean_id = str(game_id or "").strip()
        if clean_src and clean_src in self.providers and clean_id and clean_src not in merged:
            merged[clean_src] = clean_id
        override_links = normalize_linked_ids_map((override_entry or {}).get("linked_ids"))
        merged.update({prov: pid for prov, pid in override_links.items() if prov != clean_src})
        return merged

    def build_provider_order(
        self,
        base_sources: list[str],
        preferred_meta_source: str = "",
        *,
        override_sources: list[str] | None = None,
        capability: str = "metadata",
    ) -> list[str]:
        """Compute ordered active provider names supporting metadata or media."""
        if not base_sources:
            return []
        cap_attr = "supports_metadata" if capability == "metadata" else "supports_media"
        raw_order: list[str] = []
        if preferred_meta_source:
            raw_order.append(preferred_meta_source)
        if override_sources:
            raw_order.extend(override_sources)
        raw_order.extend(base_sources)

        ordered: list[str] = []
        seen: set[str] = set()
        for name in raw_order:
            key = str(name or "").strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            prov = self._active_provider(key)
            if prov is not None and getattr(prov, cap_attr, False):
                ordered.append(key)
        return ordered

    def get_searchable_providers(self) -> list[BaseMetaManager]:
        """Return all active configured providers supporting free-text search."""
        return [prov for prov in self.providers.values() if prov.is_configured() and prov.supports_search]

    def search(self, meta_source: str, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Execute a live provider title search returning MetaSearchResult items."""
        provider = self._active_provider(meta_source)
        if provider is None or not provider.supports_search:
            return []
        try:
            return provider.search(query, **kwargs)
        except Exception as e:
            logger.warning(f"Search failed on provider '{meta_source}' for '{query}': {e}")
            return []

    # -- 3-Stage Link Resolution --

    def _apply_link_update(
        self,
        wi: dict[str, Any],
        new_links: dict[str, str],
        *,
        match_status: str,
    ) -> None:
        """Merge newly discovered provider links and refresh the work item state."""
        updated = self.link_service.merge_links(
            wi["global_id"],
            new_links,
            source_id=wi["source_id"],
            game_name=wi["game_name"],
            match_status=match_status,
        )
        wi["record"] = updated
        wi["effective_links"] = self._effective_linked_ids(
            updated["linked_ids"],
            wi["override"],
            source_id=wi["source_id"],
            game_id=wi["game_id"],
        )
        wi["missing"] = [p for p in wi["targets"] if p in self.providers and not wi["effective_links"].get(p)]

    def resolve_links_batch(
        self,
        items: list[dict[str, Any]],
        *,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        force_rederive: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Run Stage 1 seeding, Stage 2 IGDB /external_games bridge, and Stage 3 search fallback."""
        if not items:
            return {}

        target_providers: list[str] = list(
            dict.fromkeys(
                str(p).strip().lower() for p in ([*(metadata_sources or []), *(media_sources or [])]) if str(p).strip()
            )
        )

        with self.link_service.batch():
            if force_rederive:
                logger.info(f"Clearing derived links for {len(items)} game(s) before re-deriving...")

            work_items: list[dict[str, Any]] = []
            for item in items:
                entry = item.get("manifest_entry") or item
                catalog = item.get("catalog_entry")
                global_id = str(entry.get("global_id") or "").strip()
                game_id = str(entry.get("game_id") or "").strip()
                source_id = str(entry.get("source_id") or "").strip().lower()
                override = self._resolve_override_entry(item.get("override_entry"), source_id, game_id)
                game_name = str(
                    override.get("game_name") or entry.get("game_name") or (catalog or {}).get("game_name") or ""
                ).strip()
                if not global_id or not source_id or not game_id:
                    continue

                hints = dict((catalog or {}).get("hints") or {})
                if source_id in self.providers and source_id not in hints:
                    hints[source_id] = game_id
                preferred_metadata = str(override.get("metadata_source") or "").strip().lower()
                explicit_metadata_id = str(override.get("metadata_id") or "").strip()
                preferred_media = str(override.get("media_source") or "").strip().lower()
                explicit_media_id = str(override.get("media_id") or "").strip()
                if preferred_metadata and explicit_metadata_id and preferred_metadata not in hints:
                    hints[preferred_metadata] = explicit_metadata_id
                if preferred_media and explicit_media_id and preferred_media not in hints:
                    hints[preferred_media] = explicit_media_id

                if force_rederive:
                    keep = {k for k in (source_id,) if k in self.providers}
                    self.link_service.clear_derived_links(global_id, keep_providers=keep)

                rec = self.link_service.seed_from_game(
                    global_id,
                    source_id,
                    game_id,
                    game_name=game_name,
                    hints=hints,
                )
                override_md_order = normalize_source_order(override.get("metadata_sources"))
                override_me_order = normalize_source_order(override.get("media_sources"))
                pinned = [p for p in (preferred_metadata, preferred_media) if p]
                item_targets = list(
                    dict.fromkeys(pinned + override_md_order + override_me_order + target_providers)
                ) or list(self.providers.keys())
                effective_links = self._effective_linked_ids(
                    rec["linked_ids"],
                    override,
                    source_id=source_id,
                    game_id=game_id,
                )
                missing = [p for p in item_targets if p in self.providers and not effective_links.get(p)]
                work_items.append(
                    {
                        "global_id": global_id,
                        "source_id": source_id,
                        "game_id": game_id,
                        "game_name": game_name,
                        "override": override,
                        "targets": item_targets,
                        "missing": missing,
                        "effective_links": effective_links,
                        "record": rec,
                    }
                )

            missing_initial = sum(1 for wi in work_items if wi["missing"])
            logger.info(
                f"Checking cross-source links for {len(work_items)} game(s) "
                f"({missing_initial} missing target provider link(s))..."
            )

            # Stage 2: Silent or direct IGDB /external_games batch bridge (only when needed)
            bridge = self._active_provider("igdb")
            if bridge is not None:
                bridge_requests: list[dict[str, Any]] = []
                for wi in work_items:
                    if not wi["missing"]:
                        continue
                    needed_bridge = [p for p in wi["missing"] if p in _IGDB_BRIDGE_PROVIDERS]
                    links = wi["effective_links"]
                    if needed_bridge and any(k in _IGDB_BRIDGE_PROVIDERS for k in links):
                        bridge_requests.append(
                            {
                                "global_id": wi["global_id"],
                                "linked_ids": dict(links),
                                "needed_providers": needed_bridge,
                            }
                        )
                if bridge_requests:
                    logger.info(f"  Querying IGDB /external_games bridge for {len(bridge_requests)} game(s)...")
                    discovered_batch = bridge.resolve_links_batch(bridge_requests)
                    bridge_hits = 0
                    for wi in work_items:
                        found = discovered_batch.get(wi["global_id"], {})
                        if found:
                            bridge_hits += 1
                            self._apply_link_update(wi, found, match_status="linked")
                    logger.info(f"  IGDB bridge resolved links for {bridge_hits}/{len(bridge_requests)} game(s).")

            # Stage 3: Ranked Search Fallback (IGDB first -> bridge refresh -> Steam -> other searchable)
            igdb_matched_for_bridge: list[dict[str, Any]] = []
            search_candidate_seen: set[str] = set()

            if bridge is not None and bridge.supports_search:
                igdb_search_items = [
                    wi for wi in work_items if wi["missing"] and wi["game_name"] and "igdb" in wi["missing"]
                ]
                if igdb_search_items:
                    logger.info(f"  Searching IGDB by title for {len(igdb_search_items)} unlinked game(s)...")
                for s_idx, wi in enumerate(igdb_search_items, start=1):
                    logger.info(f"    [{s_idx}/{len(igdb_search_items)}] Searching igdb for '{wi['game_name']}'...")
                    candidates = self.search("igdb", wi["game_name"])
                    self._log_search_match("igdb", wi["game_name"], candidates, self.policy.search_min_confidence)
                    if not candidates:
                        continue
                    search_candidate_seen.add(wi["global_id"])
                    top = candidates[0]
                    if float(top.get("score") or 0.0) >= self.policy.search_min_confidence:
                        self._apply_link_update(wi, {"igdb": str(top["meta_id"])}, match_status="auto_matched")
                        if any(p in ("steam", "gog") for p in wi["missing"]):
                            igdb_matched_for_bridge.append(
                                {
                                    "global_id": wi["global_id"],
                                    "linked_ids": dict(wi["effective_links"]),
                                    "needed_providers": [p for p in wi["missing"] if p in ("steam", "gog")],
                                }
                            )

            # Stage 3b: Expand newly search-matched IGDB IDs via batch /external_games
            if bridge is not None and igdb_matched_for_bridge:
                logger.info(
                    f"  Expanding {len(igdb_matched_for_bridge)} matched IGDB link(s) to store IDs via bridge..."
                )
                expanded = bridge.resolve_links_batch(igdb_matched_for_bridge)
                expanded_hits = 0
                for wi in work_items:
                    found = expanded.get(wi["global_id"], {})
                    if found:
                        expanded_hits += 1
                        self._apply_link_update(wi, found, match_status="auto_matched")
                logger.info(
                    f"  Bridge expansion resolved store links for "
                    f"{expanded_hits}/{len(igdb_matched_for_bridge)} game(s)."
                )

            # Stage 3c: Steam fallback + any remaining searchable missing target providers
            store_search_queue: list[tuple[dict[str, Any], list[str]]] = []
            for wi in work_items:
                if not wi["missing"] or not wi["game_name"]:
                    continue
                search_order = ["steam"] if "steam" in wi["missing"] else []
                search_order.extend(p for p in wi["missing"] if p not in ("steam", "igdb"))
                searchable = [
                    p for p in search_order if (prov := self._active_provider(p)) is not None and prov.supports_search
                ]
                if searchable:
                    store_search_queue.append((wi, searchable))

            if store_search_queue:
                logger.info(
                    f"  Searching store provider(s) by title for {len(store_search_queue)} "
                    "remaining unlinked game(s)..."
                )
            for s_idx, (wi, searchable) in enumerate(store_search_queue, start=1):
                for prov_name in searchable:
                    if prov_name not in wi["missing"]:
                        continue
                    logger.info(
                        f"    [{s_idx}/{len(store_search_queue)}] Searching {prov_name} for '{wi['game_name']}'..."
                    )
                    candidates = self.search(prov_name, wi["game_name"])
                    self._log_search_match(prov_name, wi["game_name"], candidates, self.policy.search_min_confidence)
                    if not candidates:
                        continue
                    search_candidate_seen.add(wi["global_id"])
                    top = candidates[0]
                    if float(top.get("score") or 0.0) >= self.policy.search_min_confidence:
                        self._apply_link_update(wi, {prov_name: str(top["meta_id"])}, match_status="auto_matched")

            # Mark unlinked or low_confidence if still no cross-links and status wasn't already matched
            for wi in work_items:
                current_status = wi["record"].get("match_status", "unlinked")
                if current_status in ("", "unlinked") and wi["global_id"] in search_candidate_seen:
                    wi["record"] = self.link_service.set_match_status(wi["global_id"], "low_confidence") or wi["record"]

            still_missing = sum(1 for wi in work_items if wi["missing"])
            logger.info(
                f"Link resolution complete: {len(work_items) - still_missing}/{len(work_items)} game(s) linked "
                f"({still_missing} still missing target link(s))."
            )
            return {wi["global_id"]: {**wi["record"], "linked_ids": dict(wi["effective_links"])} for wi in work_items}

    # -- Metadata & Media Fetch, Backfill, Raw Caching, Sidecar Writing --

    def download_meta_for_game(
        self,
        manifest_entry: dict[str, Any],
        *,
        catalog_entry: dict[str, Any] | None = None,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        metadata_root_dir: str | Path | None = None,
        media_root_dir: str | Path | None = None,
        override_entry: dict[str, Any] | None = None,
        include_metadata: bool = True,
        include_media: bool = True,
        force_metadata: bool = False,
        force_media: bool = False,
        force_rederive: bool = False,
        resolve_links: bool = True,
        log_header: bool = True,
    ) -> dict[str, Any] | None:
        """Fetch metadata and/or media for a single game, backfill missing slots/fields, and write sidecars."""
        if not include_metadata and not include_media:
            return None

        game_id = str(manifest_entry.get("game_id") or "").strip()
        source_id = str(manifest_entry.get("source_id") or "").strip().lower()
        source_name = str(manifest_entry.get("source_name") or "").strip()
        platform_id = str(manifest_entry.get("platform_id") or "").strip().lower()
        platform_name = str(manifest_entry.get("platform_name") or "").strip()
        global_id = str(manifest_entry.get("global_id") or "").strip()
        game_dir = manifest_entry.get("game_dir") or ""
        override = self._resolve_override_entry(override_entry, source_id, game_id)
        if log_header:
            scope_label = describe_meta_scope(include_metadata=include_metadata, include_media=include_media)
            display_name = self._item_display_name(manifest_entry, catalog_entry, override)
            logger.info(f"Downloading {scope_label} for '{display_name}' ({game_id})...")

        metadata_dir = self.resolve_metadata_dir(game_id, game_dir=game_dir, metadata_root_dir=metadata_root_dir)
        media_dir = self.resolve_media_dir(game_id, game_dir=game_dir, media_root_dir=media_root_dir)
        if include_metadata and not metadata_dir:
            logger.error(f"Cannot resolve metadata directory for {source_id}:{game_id}.")
            return None
        if include_media and not include_metadata and not media_dir:
            logger.error(f"Cannot resolve media directory for {source_id}:{game_id}.")
            return None

        resolved_metadata_sources = list(metadata_sources or [])
        resolved_media_sources = list(resolved_metadata_sources if media_sources is None else media_sources)

        if resolve_links and global_id:
            self.resolve_links_batch(
                [{"manifest_entry": manifest_entry, "catalog_entry": catalog_entry, "override_entry": override}],
                metadata_sources=resolved_metadata_sources if include_metadata else [],
                media_sources=resolved_media_sources if include_media else [],
                force_rederive=force_rederive,
            )

        base_links = self.link_service.get_linked_ids(global_id) if global_id else {}
        linked_ids = self._effective_linked_ids(
            base_links,
            override,
            source_id=source_id,
            game_id=game_id,
        )

        preferred_metadata = str(override.get("metadata_source") or "").strip().lower()
        explicit_metadata_id = str(override.get("metadata_id") or "").strip()
        override_metadata_sources = normalize_source_order(override.get("metadata_sources"))
        preferred_media = str(override.get("media_source") or "").strip().lower()
        explicit_media_id = str(override.get("media_id") or "").strip()
        override_media_sources = normalize_source_order(override.get("media_sources"))

        hints = self._build_provider_hints(manifest_entry, catalog_entry, override)
        cached_payloads: dict[str, dict[str, Any]] = {}
        ts = now_iso()
        result: dict[str, Any] = {}

        if include_metadata and metadata_dir is not None:
            metadata_chain = self.build_provider_order(
                resolved_metadata_sources,
                preferred_metadata,
                override_sources=override_metadata_sources,
                capability="metadata",
            )
            (
                winning_metadata_source,
                winning_metadata_id,
                aggregated_fields,
                field_sources,
            ) = self._resolve_metadata_chain(
                metadata_chain=metadata_chain,
                linked_ids=linked_ids,
                preferred_provider=preferred_metadata,
                explicit_provider_id=explicit_metadata_id,
                metadata_dir=metadata_dir,
                hints=hints,
                force_metadata=force_metadata,
                cached_payloads=cached_payloads,
            )

            # Apply manual metadata overrides without changing winning metadata_source provenance
            override_meta = override.get("metadata")
            if isinstance(override_meta, dict):
                for key, val in override_meta.items():
                    if key == "links":
                        ovr_links = normalize_web_links(val)
                        if ovr_links:
                            merged_links = {**normalize_web_links(aggregated_fields.get("links")), **ovr_links}
                            aggregated_fields["links"] = merged_links
                            field_sources["links"] = "override"
                    elif key in METADATA_FIELDS and _has_meta_value(key, val):
                        aggregated_fields[key] = _coerce_meta_value(key, val)
                        field_sources[key] = "override"

            if winning_metadata_source or aggregated_fields:
                effective_meta_source = winning_metadata_source or "override"
                metadata_added_at = self._resolve_existing_added_at(
                    manifest_entry.get("metadata"),
                    metadata_dir / METADATA_INFO_FILENAME,
                )
                final_metadata = self._finalize_metadata_record(
                    game_id=game_id,
                    source_id=source_id,
                    source_name=source_name,
                    platform_id=platform_id,
                    platform_name=platform_name,
                    metadata_dir=metadata_dir,
                    metadata_source=effective_meta_source,
                    metadata_id=winning_metadata_id,
                    fields=aggregated_fields,
                    field_sources=field_sources,
                    added_at=metadata_added_at,
                    updated_at=ts,
                )
                make_dir_if_none(metadata_dir)
                metadata_sidecar_path = metadata_dir / METADATA_INFO_FILENAME
                write_json(metadata_sidecar_path, final_metadata)
                logger.info(f"  Saved metadata sidecar: {metadata_sidecar_path}")
                result["metadata_source"] = effective_meta_source
                result["metadata_id"] = winning_metadata_id
                result["metadata"] = final_metadata

        if include_media and media_dir is not None:
            media_chain = self.build_provider_order(
                resolved_media_sources,
                preferred_media,
                override_sources=override_media_sources,
                capability="media",
            )
            (
                media_winner_source,
                media_winner_id,
                image_paths,
                video_paths,
                manual_path,
                music_path,
                asset_sources,
            ) = self._resolve_media_chain(
                media_chain=media_chain,
                linked_ids=linked_ids,
                preferred_provider=preferred_media,
                explicit_provider_id=explicit_media_id,
                metadata_dir=metadata_dir,
                media_dir=media_dir,
                hints=hints,
                force_metadata=force_metadata,
                force_media=force_media,
                cached_payloads=cached_payloads,
            )

            if media_winner_source or image_paths:
                resolved_media_source = media_winner_source or "local"
                media_added_at = self._resolve_existing_added_at(
                    manifest_entry.get("media"),
                    media_dir / MEDIA_INFO_FILENAME,
                )
                final_media: dict[str, Any] = _build_sidecar_identity_envelope(
                    platform_id=platform_id,
                    platform_name=platform_name,
                    source_id=source_id,
                    source_name=source_name,
                    game_id=game_id,
                )
                final_media["media_dir"] = str(media_dir)
                final_media["media_source"] = resolved_media_source
                final_media["media_id"] = media_winner_id
                final_media["image_paths"] = image_paths
                final_media["video_paths"] = video_paths
                final_media["manual_path"] = manual_path
                final_media["music_path"] = music_path
                final_media["asset_sources"] = asset_sources
                final_media["added_at"] = media_added_at or ts
                final_media["updated_at"] = ts
                make_dir_if_none(media_dir)
                media_sidecar_path = media_dir / MEDIA_INFO_FILENAME
                write_json(media_sidecar_path, final_media)
                logger.info(f"  Saved media sidecar: {media_sidecar_path}")
                result["media_source"] = resolved_media_source
                result["media_id"] = media_winner_id
                result["media"] = final_media

        if not result:
            logger.warning(f"No metadata or media providers succeeded for {source_id}:{game_id}.")
            return None

        return result

    def download_meta_for_games(
        self,
        items: list[dict[str, Any]],
        *,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        metadata_root_dir: str | Path | None = None,
        media_root_dir: str | Path | None = None,
        include_metadata: bool = True,
        include_media: bool = True,
        force_metadata: bool = False,
        force_media: bool = False,
        force_rederive: bool = False,
    ) -> dict[str, Any]:
        """Batch link-resolve and download metadata & media across multiple games cleanly."""
        if not items or (not include_metadata and not include_media):
            return {"ok": [], "skipped": [], "failed": {}, "results": {}}

        resolved_metadata_sources = list(metadata_sources or [])
        resolved_media_sources = list(resolved_metadata_sources if media_sources is None else media_sources)
        self.resolve_links_batch(
            items,
            metadata_sources=resolved_metadata_sources if include_metadata else [],
            media_sources=resolved_media_sources if include_media else [],
            force_rederive=force_rederive,
        )

        def _download_item(
            manifest_entry: dict[str, Any],
            catalog_entry: dict[str, Any] | None,
            override_entry: dict[str, Any] | None,
            item_metadata_root: str | Path | None,
            item_media_root: str | Path | None,
        ) -> dict[str, Any] | None:
            return self.download_meta_for_game(
                manifest_entry,
                catalog_entry=catalog_entry,
                metadata_sources=metadata_sources,
                media_sources=media_sources,
                metadata_root_dir=item_metadata_root,
                media_root_dir=item_media_root,
                override_entry=override_entry,
                include_metadata=include_metadata,
                include_media=include_media,
                force_metadata=force_metadata,
                force_media=force_media,
                force_rederive=False,
                resolve_links=False,
                log_header=False,
            )

        scope_label = describe_meta_scope(include_metadata=include_metadata, include_media=include_media)
        return self._collect_batch_results(
            items,
            _download_item,
            metadata_root_dir=metadata_root_dir,
            media_root_dir=media_root_dir,
            action_label=f"Downloading {scope_label}",
            error_verb="downloading meta",
        )

    def import_meta_for_game(
        self,
        manifest_entry: dict[str, Any],
        *,
        metadata_root_dir: str | Path | None = None,
        media_root_dir: str | Path | None = None,
        include_metadata: bool = True,
        include_media: bool = True,
        log_header: bool = True,
    ) -> dict[str, Any] | None:
        """Import existing !metadata.info and/or !media.info sidecar records from disk without API calls."""
        if not include_metadata and not include_media:
            return None

        game_id = str(manifest_entry.get("game_id") or "").strip()
        source_id = str(manifest_entry.get("source_id") or "").strip().lower()
        source_name = str(manifest_entry.get("source_name") or "").strip()
        platform_id = str(manifest_entry.get("platform_id") or "").strip().lower()
        platform_name = str(manifest_entry.get("platform_name") or "").strip()
        global_id = str(manifest_entry.get("global_id") or "").strip()
        game_dir = manifest_entry.get("game_dir") or ""
        if log_header:
            scope_label = describe_meta_scope(include_metadata=include_metadata, include_media=include_media)
            display_name = self._item_display_name(manifest_entry)
            logger.info(f"Importing {scope_label} for '{display_name}' ({game_id})...")

        metadata_dir = (
            self.resolve_metadata_dir(game_id, game_dir=game_dir, metadata_root_dir=metadata_root_dir)
            if include_metadata
            else None
        )
        media_dir = (
            self.resolve_media_dir(game_id, game_dir=game_dir, media_root_dir=media_root_dir) if include_media else None
        )

        metadata_info_path = metadata_dir / METADATA_INFO_FILENAME if metadata_dir else None
        media_info_path = media_dir / MEDIA_INFO_FILENAME if media_dir else None
        has_metadata_file = bool(include_metadata and metadata_info_path and metadata_info_path.is_file())
        has_media_file = bool(include_media and media_info_path and media_info_path.is_file())
        if not has_metadata_file and not has_media_file:
            logger.info(f"  No local metadata or media sidecars found for {source_id}:{game_id}.")
            return None

        result: dict[str, Any] = {}
        seed_hints: dict[str, str] = {}
        sidecar_title = ""

        identity_envelope = _build_sidecar_identity_envelope(
            platform_id=platform_id,
            platform_name=platform_name,
            source_id=source_id,
            source_name=source_name,
            game_id=game_id,
        )

        if has_metadata_file and metadata_dir is not None and metadata_info_path is not None:
            logger.info(f"  Found local metadata sidecar: {metadata_info_path}")
            raw_meta = read_json(metadata_info_path, default={})
            if not isinstance(raw_meta, dict):
                raw_meta = {}
            raw_meta = _normalize_sidecar_metadata(raw_meta)
            raw_meta = _apply_sidecar_envelope(
                raw_meta,
                envelope=identity_envelope,
                dir_key="metadata_dir",
                dir_value=str(metadata_dir),
            )
            metadata_source = str(raw_meta.get("metadata_source") or "").strip().lower()
            metadata_id = str(raw_meta.get("metadata_id") or "").strip()
            if metadata_source and metadata_id:
                seed_hints[metadata_source] = metadata_id
            sidecar_title = str(raw_meta.get("title") or "")
            result["metadata_source"] = metadata_source
            result["metadata_id"] = metadata_id
            result["metadata"] = raw_meta

        if has_media_file and media_dir is not None and media_info_path is not None:
            logger.info(f"  Found local media sidecar: {media_info_path}")
            raw_media = read_json(media_info_path, default={})
            if not isinstance(raw_media, dict):
                raw_media = {}
            raw_media = _apply_sidecar_envelope(
                raw_media,
                envelope=identity_envelope,
                dir_key="media_dir",
                dir_value=str(media_dir),
            )
            if "asset_sources" in raw_media:
                raw_media["asset_sources"] = normalize_asset_sources(raw_media.get("asset_sources"))
            media_source = str(raw_media.get("media_source") or "").strip().lower()
            media_id = str(raw_media.get("media_id") or "").strip()
            if (
                media_source
                and media_source not in ("override", "local")
                and media_id
                and media_source not in seed_hints
            ):
                seed_hints[media_source] = media_id
            result["media_source"] = media_source
            result["media_id"] = media_id
            result["media"] = raw_media

        if global_id and source_id and game_id and seed_hints:
            self.link_service.seed_from_game(
                global_id,
                source_id,
                game_id,
                game_name=sidecar_title or str(manifest_entry.get("game_name") or ""),
                hints=seed_hints,
            )

        return result

    def import_meta_for_games(
        self,
        items: list[dict[str, Any]],
        *,
        metadata_root_dir: str | Path | None = None,
        media_root_dir: str | Path | None = None,
        include_metadata: bool = True,
        include_media: bool = True,
    ) -> dict[str, Any]:
        """Batch-import existing !metadata.info and/or !media.info sidecar files for multiple games."""
        if not items or (not include_metadata and not include_media):
            return {"ok": [], "skipped": [], "failed": {}, "results": {}}

        scope_label = describe_meta_scope(include_metadata=include_metadata, include_media=include_media)
        with self.link_service.batch():
            return self._collect_batch_results(
                items,
                lambda man, _cat, _ov, item_metadata_root, item_media_root: self.import_meta_for_game(
                    man,
                    metadata_root_dir=item_metadata_root,
                    media_root_dir=item_media_root,
                    include_metadata=include_metadata,
                    include_media=include_media,
                    log_header=False,
                ),
                metadata_root_dir=metadata_root_dir,
                media_root_dir=media_root_dir,
                action_label=f"Importing {scope_label}",
                error_verb="importing meta",
            )

    def _collect_batch_results(
        self,
        items: list[dict[str, Any]],
        worker: Any,
        *,
        metadata_root_dir: str | Path | None = None,
        media_root_dir: str | Path | None = None,
        action_label: str = "Processing meta",
        error_verb: str = "processing meta",
    ) -> dict[str, Any]:
        """Execute a per-item meta worker with isolated ok/skipped/failed tracking."""
        ok: list[str] = []
        skipped: list[str] = []
        failed: dict[str, str] = {}
        results: dict[str, dict[str, Any]] = {}
        total = len(items)

        for idx, item in enumerate(items, start=1):
            manifest_entry = item.get("manifest_entry") or item
            game_id = str(manifest_entry.get("game_id") or "").strip()
            display_name = self._item_display_name(
                manifest_entry,
                item.get("catalog_entry"),
                item.get("override_entry"),
            )
            logger.info(f"[{idx}/{total}] {action_label}: '{display_name}' ({game_id})...")
            try:
                res = worker(
                    manifest_entry,
                    item.get("catalog_entry"),
                    item.get("override_entry"),
                    item.get("metadata_root_dir", metadata_root_dir),
                    item.get("media_root_dir", media_root_dir),
                )
                if res is not None:
                    ok.append(game_id)
                    results[game_id] = res
                else:
                    skipped.append(game_id)
            except Exception as e:
                logger.exception(f"Unexpected error {error_verb} for '{game_id}': {e}")
                failed[game_id] = str(e)

        return {"ok": ok, "skipped": skipped, "failed": failed, "results": results}

    # -- Internal Pipeline Helpers --

    @staticmethod
    def _item_display_name(
        manifest_entry: dict[str, Any],
        catalog_entry: dict[str, Any] | None = None,
        override_entry: dict[str, Any] | None = None,
    ) -> str:
        """Return the best human-readable game title for progress log messages."""
        return (
            str(
                (override_entry or {}).get("game_name")
                or manifest_entry.get("game_name")
                or (catalog_entry or {}).get("game_name")
                or manifest_entry.get("game_id")
                or ""
            ).strip()
            or "Unknown"
        )

    @staticmethod
    def _log_search_match(
        prov_name: str,
        query: str,
        candidates: list[dict[str, Any]],
        min_confidence: float,
    ) -> None:
        """Log ranked link-search outcome at INFO level without duplicating match formatting."""
        if not candidates:
            logger.info(f"      No {prov_name} search results found for '{query}'.")
            return
        top = candidates[0]
        score = float(top.get("score") or 0.0)
        top_title = str(top.get("title") or "").strip()
        top_id = str(top.get("meta_id") or "").strip()
        if score >= min_confidence:
            logger.info(f"      Matched {prov_name} ({top_id}) '{top_title}' (score={score:.2f})")
            return
        logger.info(
            f"      No confident {prov_name} match (best='{top_title}', score={score:.2f} < {min_confidence:.2f})"
        )

    @staticmethod
    def _build_provider_hints(
        manifest_entry: dict[str, Any],
        catalog_entry: dict[str, Any] | None,
        override_entry: dict[str, Any],
    ) -> dict[str, Any]:
        """Combine non-persistent catalog/manifest extras and game_name hints for providers."""
        hints: dict[str, Any] = {}
        for source in (
            (catalog_entry or {}).get("hints"),
            (catalog_entry or {}).get("extras"),
            manifest_entry.get("extras"),
        ):
            if isinstance(source, dict):
                hints.update(source)
        title = str(
            override_entry.get("game_name")
            or manifest_entry.get("game_name")
            or (catalog_entry or {}).get("game_name")
            or ""
        ).strip()
        if title:
            hints["game_name"] = title
        return hints

    @staticmethod
    def _provider_meta_id(
        prov_name: str,
        linked_ids: dict[str, str],
        preferred_provider: str = "",
        explicit_provider_id: str = "",
    ) -> str:
        """Resolve the target ID to query on prov_name (explicit override ID takes precedence)."""
        if preferred_provider and prov_name == preferred_provider and explicit_provider_id:
            return explicit_provider_id
        if uid := linked_ids.get(prov_name):
            return uid
        return ""

    def _log_chain_resolution(
        self,
        *,
        kind: str,
        chain: list[str],
        primary_provider: str,
        primary_provider_id: str,
        contributor_sources: list[str],
        linked_ids: dict[str, str],
        hints: dict[str, Any],
        preferred_provider: str = "",
        explicit_provider_id: str = "",
        extra_detail: str = "",
        local_override_detail: str = "",
    ) -> None:
        """Emit a single concise INFO summary of primary and backfill providers used."""
        game_label = str(hints.get("game_name") or "").strip()
        label_part = f" '{game_label}'" if game_label else ""
        chain_part = f" [chain: {' -> '.join(chain)}]" if chain else ""

        if primary_provider:
            primary_ref = f"{primary_provider} ({primary_provider_id})" if primary_provider_id else primary_provider
            backfill_refs: list[str] = []
            seen: set[str] = set()
            for src in contributor_sources:
                if not src or src == primary_provider or src in seen:
                    continue
                seen.add(src)
                src_id = self._provider_meta_id(
                    src,
                    linked_ids,
                    preferred_provider=preferred_provider,
                    explicit_provider_id=explicit_provider_id,
                )
                backfill_refs.append(f"{src} ({src_id})" if src_id else src)

            parts = [f"primary: {primary_ref}"]
            if backfill_refs:
                parts.append(f"backfill: {', '.join(backfill_refs)}")
            detail_suffix = f" ({extra_detail})" if extra_detail else ""
            logger.info(f"  {kind} resolved{label_part} — {', '.join(parts)}{detail_suffix}{chain_part}.")
            return

        if local_override_detail:
            logger.info(f"  {kind} resolved{label_part} — {local_override_detail}{chain_part}.")
            return

        logger.info(f"  {kind} unresolved{label_part}{chain_part}.")

    def _resolve_metadata_chain(
        self,
        *,
        metadata_chain: list[str],
        linked_ids: dict[str, str],
        preferred_provider: str = "",
        explicit_provider_id: str = "",
        metadata_dir: Path,
        hints: dict[str, Any],
        force_metadata: bool,
        cached_payloads: dict[str, dict[str, Any]],
    ) -> tuple[str, str, dict[str, Any], dict[str, str]]:
        """Execute ordered metadata fetch and field-by-field backfill."""
        winning_source = ""
        winning_id = ""
        aggregated: dict[str, Any] = {}
        field_sources: dict[str, str] = dict.fromkeys(METADATA_FIELDS, "")
        has_any_link = False

        for prov_name in metadata_chain:
            prov_id = self._provider_meta_id(
                prov_name,
                linked_ids,
                preferred_provider=preferred_provider,
                explicit_provider_id=explicit_provider_id,
            )
            if not prov_id:
                continue
            provider = self.providers.get(prov_name)
            if provider is None:
                continue
            has_any_link = True

            raw_cache_path = metadata_dir / "raw" / f"{prov_name}.json"
            cached_raw = None
            if not force_metadata and raw_cache_path.is_file():
                loaded = read_json(raw_cache_path, default=None)
                if isinstance(loaded, dict) and loaded:
                    cached_raw = loaded

            if cached_raw is not None:
                logger.info(f"  Loading cached raw metadata for {prov_name} ({prov_id})...")
            else:
                logger.info(f"  Fetching metadata from {prov_name} ({prov_id})...")

            try:
                fetch_result = provider.fetch_metadata(prov_id, hints=hints, cached_raw=cached_raw)
            except Exception as e:
                logger.warning(f"Metadata provider '{prov_name}' failed for ID '{prov_id}': {e}")
                continue

            if not isinstance(fetch_result, dict):
                logger.info(f"  Metadata provider '{prov_name}' ({prov_id}) returned no metadata; continuing chain.")
                continue

            raw_payload = fetch_result.get("raw")
            if isinstance(raw_payload, dict) and raw_payload:
                cached_payloads[prov_name] = raw_payload
                if force_metadata or not raw_cache_path.is_file():
                    make_dir_if_none(raw_cache_path.parent)
                    write_json(raw_cache_path, raw_payload)

            prov_fields = fetch_result.get("metadata")
            if not isinstance(prov_fields, dict) or not prov_fields:
                logger.info(f"  Metadata provider '{prov_name}' ({prov_id}) returned no metadata; continuing chain.")
                continue

            if not winning_source:
                winning_source = prov_name
                winning_id = str(fetch_result.get("meta_id") or prov_id).strip()
                for field in METADATA_FIELDS:
                    val = prov_fields.get(field)
                    if _has_meta_value(field, val):
                        aggregated[field] = _coerce_meta_value(field, val)
                        field_sources[field] = prov_name
                if not self.policy.backfill_metadata:
                    break
            elif self.policy.backfill_metadata:
                for field in METADATA_FIELDS:
                    if field == "title":
                        continue
                    val = prov_fields.get(field)
                    if field == "links":
                        incoming_links = normalize_web_links(val)
                        if incoming_links:
                            existing_links = normalize_web_links(aggregated.get("links"))
                            added = False
                            for link_key, link_url in incoming_links.items():
                                if link_key not in existing_links:
                                    existing_links[link_key] = link_url
                                    added = True
                            if added:
                                aggregated["links"] = existing_links
                                if not field_sources.get("links"):
                                    field_sources["links"] = prov_name
                    elif not _has_meta_value(field, aggregated.get(field)) and _has_meta_value(field, val):
                        aggregated[field] = _coerce_meta_value(field, val)
                        field_sources[field] = prov_name

        if not has_any_link:
            logger.info(f"  No linked provider IDs for metadata chain [{' -> '.join(metadata_chain)}].")

        self._log_chain_resolution(
            kind="Metadata",
            chain=metadata_chain,
            primary_provider=winning_source,
            primary_provider_id=winning_id,
            contributor_sources=list(field_sources.values()),
            linked_ids=linked_ids,
            hints=hints,
            preferred_provider=preferred_provider,
            explicit_provider_id=explicit_provider_id,
        )
        return winning_source, winning_id, aggregated, field_sources

    def _resolve_media_chain(
        self,
        *,
        media_chain: list[str],
        linked_ids: dict[str, str],
        preferred_provider: str = "",
        explicit_provider_id: str = "",
        metadata_dir: Path | None,
        media_dir: Path,
        hints: dict[str, Any],
        force_metadata: bool,
        force_media: bool,
        cached_payloads: dict[str, dict[str, Any]],
    ) -> tuple[str, str, dict[str, str], dict[str, str], str, str, dict[str, Any]]:
        """Download per-slot media candidates, backfill missing slots, and process into Images/processed."""
        images_root = media_dir / IMAGES_FOLDER_NAME
        raw_dir = images_root / IMAGES_RAW_FOLDER_NAME
        override_dir = images_root / IMAGES_OVERRIDE_FOLDER_NAME
        processed_dir = images_root / IMAGES_PROCESSED_FOLDER_NAME

        if force_media:
            remove_dir_if_exists(raw_dir)

        override_slots: dict[str, Path] = {}
        if self.policy.use_override_media:
            for slot in IMAGE_ASSET_SLOTS:
                if override_file := _find_slot_file(override_dir, slot, exact_stem=True):
                    override_slots[slot] = override_file
            if override_slots:
                logger.info(
                    f"  Using {len(override_slots)} override image(s) from {override_dir}: {', '.join(override_slots)}."
                )

        slot_raw_files: dict[str, Path] = {}
        image_sources: dict[str, str] = {}
        video_sources: dict[str, str] = {}
        video_paths: dict[str, str] = {}
        manual_path = ""
        manual_source = ""
        music_path = ""
        music_source = ""
        first_media_source = ""
        first_media_id = ""
        has_any_link = False

        for prov_name in media_chain:
            prov_id = self._provider_meta_id(
                prov_name,
                linked_ids,
                preferred_provider=preferred_provider,
                explicit_provider_id=explicit_provider_id,
            )
            if not prov_id:
                continue
            provider = self.providers.get(prov_name)
            if provider is None:
                continue
            has_any_link = True

            cached_raw = cached_payloads.get(prov_name)
            raw_cache_path = metadata_dir / "raw" / f"{prov_name}.json" if metadata_dir is not None else None
            if cached_raw is None and not force_metadata and raw_cache_path is not None and raw_cache_path.is_file():
                loaded = read_json(raw_cache_path, default=None)
                if isinstance(loaded, dict) and loaded:
                    cached_raw = loaded

            if cached_raw is not None:
                logger.info(f"  Using cached media URLs from {prov_name} ({prov_id}) payload...")
            else:
                logger.info(f"  Fetching media URLs from {prov_name} ({prov_id})...")

            try:
                media_result = provider.fetch_media_urls(prov_id, hints=hints, cached_raw=cached_raw)
            except Exception as e:
                logger.warning(f"Media provider '{prov_name}' failed for ID '{prov_id}': {e}")
                continue

            if not isinstance(media_result, dict):
                continue

            if isinstance(media_result.get("raw"), dict) and media_result["raw"]:
                cached_payloads[prov_name] = media_result["raw"]
                if raw_cache_path is not None and (force_metadata or not raw_cache_path.is_file()):
                    make_dir_if_none(raw_cache_path.parent)
                    write_json(raw_cache_path, media_result["raw"])

            image_urls_by_slot = media_result.get("image_urls") or {}
            prov_contributed = False

            pending_slots = [s for s in IMAGE_ASSET_SLOTS if s not in override_slots and s not in slot_raw_files]
            cached_hits: dict[str, Path] = {}
            download_targets: dict[str, list[str]] = {}
            for slot in pending_slots:
                if not force_media and (
                    cached_file := _find_slot_file(raw_dir, f"{prov_name}_{slot}", exact_stem=True)
                ):
                    cached_hits[slot] = cached_file
                elif candidates := (image_urls_by_slot.get(slot) or []):
                    download_targets[slot] = candidates

            if cached_hits:
                logger.info(
                    f"  Reusing {len(cached_hits)} cached raw image(s) from {prov_name} ({', '.join(cached_hits)})."
                )
            if download_targets:
                logger.info(
                    f"  Downloading {len(download_targets)} raw image slot(s) from {prov_name} "
                    f"({', '.join(download_targets)})..."
                )

            for slot in pending_slots:
                if cached_file := cached_hits.get(slot):
                    slot_raw_files[slot] = cached_file
                    image_sources[slot] = prov_name
                    prov_contributed = True
                    continue

                candidates = download_targets.get(slot) or []
                if not candidates:
                    continue
                for url in candidates:
                    raw_bytes = provider.fetch_asset_bytes(url)
                    if not raw_bytes:
                        continue
                    ext = get_url_ext(url) or ".jpg"
                    dest = raw_dir / f"{prov_name}_{slot}{ext}"
                    _write_bytes_atomic(dest, raw_bytes)
                    slot_raw_files[slot] = dest
                    image_sources[slot] = prov_name
                    prov_contributed = True
                    break
                else:
                    logger.warning(
                        f"  Failed downloading '{slot}' image from {prov_name} "
                        f"({len(candidates)} candidate URL(s) failed)."
                    )

            # Non-image media backfill
            raw_videos = media_result.get("video_urls") or {}
            if isinstance(raw_videos, dict) and raw_videos and not video_paths:
                for key, urls in raw_videos.items():
                    if isinstance(urls, list) and urls:
                        video_paths[str(key)] = str(urls[0])
                        video_sources[str(key)] = prov_name
                    elif isinstance(urls, str) and urls:
                        video_paths[str(key)] = urls
                        video_sources[str(key)] = prov_name
                if video_paths:
                    prov_contributed = True

            raw_manuals = media_result.get("manual_urls") or []
            if isinstance(raw_manuals, list) and raw_manuals and not manual_path:
                manual_path = str(raw_manuals[0])
                manual_source = prov_name
                prov_contributed = True

            raw_music = media_result.get("music_urls") or []
            if isinstance(raw_music, list) and raw_music and not music_path:
                music_path = str(raw_music[0])
                music_source = prov_name
                prov_contributed = True

            if prov_contributed and not first_media_source:
                first_media_source = prov_name
                first_media_id = prov_id

            all_slots_ready = all(s in override_slots or s in slot_raw_files for s in IMAGE_ASSET_SLOTS)
            if not self.policy.backfill_media and (prov_contributed or all_slots_ready):
                break

        if not has_any_link and not override_slots:
            logger.info(f"  No linked provider IDs for media chain [{' -> '.join(media_chain)}].")

        # Build processed images from override artwork + winning raw slot downloads
        if override_slots or slot_raw_files:
            remove_dir_if_exists(processed_dir)
            make_dir_if_none(processed_dir)
        elif force_media:
            remove_dir_if_exists(processed_dir)
        processor = ImageProcessor()
        image_paths: dict[str, str] = {}
        processed_image_sources: dict[str, str] = {}

        slots_to_process = [
            (slot, selected_path)
            for slot in IMAGE_ASSET_SLOTS
            if (selected_path := override_slots.get(slot) or slot_raw_files.get(slot))
        ]
        if slots_to_process:
            logger.info(
                f"  Processing {len(slots_to_process)} image slot(s) ({', '.join(s for s, _ in slots_to_process)})..."
            )

        for slot, selected_path in slots_to_process:
            provenance = "local" if slot in override_slots else image_sources.get(slot, first_media_source)
            processed_file = processor.process_image(slot, selected_path, processed_dir, target_name=slot)
            if processed_file:
                rel_path = Path(processed_file).relative_to(media_dir)
                image_paths[slot] = "./" + rel_path.as_posix()
                processed_image_sources[slot] = provenance
            else:
                logger.warning(f"Failed to process image slot '{slot}' from '{selected_path}'.")

        asset_sources: dict[str, Any] = {
            "image_paths": processed_image_sources,
            "video_paths": video_sources,
            "manual_path": manual_source,
            "music_path": music_source,
        }

        image_count = len(image_paths)
        image_detail = f"{image_count} image{'s' if image_count != 1 else ''}" if image_count else ""
        media_contributors = (
            [src for src in processed_image_sources.values() if src and src != "local"]
            + list(video_sources.values())
            + ([manual_source] if manual_source else [])
            + ([music_source] if music_source else [])
        )
        self._log_chain_resolution(
            kind="Media",
            chain=media_chain,
            primary_provider=first_media_source,
            primary_provider_id=first_media_id,
            contributor_sources=media_contributors,
            linked_ids=linked_ids,
            hints=hints,
            preferred_provider=preferred_provider,
            explicit_provider_id=explicit_provider_id,
            extra_detail=image_detail,
            local_override_detail=(f"local override ({image_detail})" if image_detail else ""),
        )

        return (
            first_media_source,
            first_media_id,
            image_paths,
            video_paths,
            manual_path,
            music_path,
            asset_sources,
        )

    @staticmethod
    def _resolve_existing_added_at(manifest_sub: Any, sidecar_path: Path | None) -> str:
        """Return existing added_at timestamp from a manifest sub-record or sidecar JSON."""
        if isinstance(manifest_sub, dict) and manifest_sub.get("added_at"):
            return str(manifest_sub["added_at"]).strip()
        if sidecar_path is not None and sidecar_path.is_file():
            loaded = read_json(sidecar_path, default={})
            if isinstance(loaded, dict) and loaded.get("added_at"):
                return str(loaded["added_at"]).strip()
        return ""

    @staticmethod
    def _finalize_metadata_record(
        *,
        game_id: str,
        source_id: str,
        metadata_dir: Path,
        metadata_source: str,
        metadata_id: str,
        fields: dict[str, Any],
        field_sources: dict[str, str],
        source_name: str = "",
        platform_id: str = "",
        platform_name: str = "",
        added_at: str = "",
        updated_at: str = "",
    ) -> dict[str, Any]:
        """Apply post-backfill defaults cleanly to assemble canonical MetadataRecord."""
        max_players = fields.get("max_players")
        resolved_players = max_players if isinstance(max_players, int) and max_players > 0 else 1
        ts = updated_at or now_iso()

        record: dict[str, Any] = _build_sidecar_identity_envelope(
            platform_id=platform_id,
            platform_name=platform_name,
            source_id=source_id,
            source_name=source_name,
            game_id=game_id,
        )
        record["metadata_dir"] = str(metadata_dir)
        record["metadata_source"] = metadata_source
        record["metadata_id"] = metadata_id
        for field in METADATA_FIELDS:
            if field == "max_players":
                record[field] = resolved_players
            elif field in METADATA_LIST_FIELDS:
                record[field] = normalize_str_list(fields.get(field))
            elif field == "links":
                record[field] = normalize_web_links(fields.get(field))
            elif field in METADATA_SCORE_FIELDS:
                record[field] = normalize_score(fields.get(field))
            else:
                val = fields.get(field)
                record[field] = str(val) if val is not None else ""
        record["field_sources"] = {f: str(field_sources.get(f) or "") for f in METADATA_FIELDS}
        record["added_at"] = added_at or ts
        record["updated_at"] = ts
        return record
