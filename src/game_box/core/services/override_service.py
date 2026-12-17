import logging
from pathlib import Path
from typing import Any

from game_box.core.base.config import BASE_DIR
from game_box.core.base.models import (
    LINK_KEY_ALIASES,
    METADATA_FIELDS,
    normalize_linked_ids_map,
    normalize_override_entry,
    normalize_override_media,
    normalize_override_metadata,
    normalize_overrides_data,
    normalize_source_order,
    normalize_web_links,
)
from game_box.core.utils import read_json, write_json

logger = logging.getLogger(__name__)


def _merge_override_media(existing: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge OverrideMedia subkeys, treating None as field removal."""
    merged = normalize_override_media(existing)
    for dict_key in ("image_paths", "video_paths"):
        sub_updates = updates.get(dict_key)
        if not isinstance(sub_updates, dict):
            continue
        sub_merged = dict(merged.get(dict_key) or {})
        for slot, val in sub_updates.items():
            clean_slot = str(slot).strip().lower() if dict_key == "image_paths" else str(slot).strip()
            if not clean_slot:
                continue
            if val is not None and str(val).strip():
                sub_merged[clean_slot] = str(val).strip()
            else:
                sub_merged.pop(clean_slot, None)
        if sub_merged:
            merged[dict_key] = sub_merged
        else:
            merged.pop(dict_key, None)
    for str_key in ("manual_path", "music_path"):
        if str_key in updates:
            val = updates.get(str_key)
            if val is not None and str(val).strip():
                merged[str_key] = str(val).strip()
            else:
                merged.pop(str_key, None)
    return normalize_override_media(merged)


def _strip_override_media_fields(media: dict[str, Any], field_name: str) -> dict[str, Any]:
    """Remove a media override field (dot-path, top-level media key, or image/video slot) cleanly."""
    key = field_name[6:] if field_name.startswith("media.") else field_name
    cleaned = dict(media)
    if key in ("manual_path", "music_path", "image_paths", "video_paths"):
        cleaned.pop(key, None)
        return normalize_override_media(cleaned)
    if "." in key:
        prefix, subkey = key.split(".", 1)
        if prefix in ("image_paths", "video_paths") and isinstance(cleaned.get(prefix), dict):
            target_sub = subkey.strip().lower() if prefix == "image_paths" else subkey.strip()
            sub = dict(cleaned[prefix])
            sub.pop(target_sub, None)
            cleaned[prefix] = sub
        return normalize_override_media(cleaned)
    for dict_key in ("image_paths", "video_paths"):
        if isinstance(cleaned.get(dict_key), dict):
            target_key = key.strip().lower() if dict_key == "image_paths" else key.strip()
            if target_key in cleaned[dict_key]:
                sub = dict(cleaned[dict_key])
                sub.pop(target_key, None)
                cleaned[dict_key] = sub
    return normalize_override_media(cleaned)


class OverrideService:
    """Service for managing flat per-game overrides in overrides/<source_id>.json."""

    METADATA_FIELDS = frozenset(METADATA_FIELDS)

    @staticmethod
    def get_overrides_path(source_id: str, base_dir: Path | None = None) -> Path:
        """Return the path to overrides/<source_id>.json."""
        base = Path(base_dir or BASE_DIR)
        return base / "overrides" / f"{source_id}.json"

    @classmethod
    def get_overrides(
        cls,
        source_id: str,
        game_id: str | None = None,
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Return all flat overrides for source_id, or the entry keyed strictly by game_id."""
        path = cls.get_overrides_path(source_id, base_dir=base_dir)
        raw = read_json(path, default={}) if path.is_file() else {}
        data = normalize_overrides_data(raw)

        if game_id is not None:
            return data.get(str(game_id).strip(), {})

        return data

    @classmethod
    def set_override(
        cls,
        source_id: str,
        game_id: str,
        overrides_dict: dict[str, Any],
        game_mgr: Any = None,
        base_dir: Path | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Set or update flat override fields keyed strictly by game_id."""
        path = cls.get_overrides_path(source_id, base_dir=base_dir)
        path.parent.mkdir(parents=True, exist_ok=True)

        raw = read_json(path, default={}) if path.is_file() else {}
        data = normalize_overrides_data(raw)

        gid = str(game_id).strip()
        entry: dict[str, Any] = {} if replace else dict(data.get(gid) or {})
        existing_meta: dict[str, Any] = dict(entry.get("metadata") or {}) if not replace else {}
        existing_media: dict[str, Any] = dict(entry.get("media") or {}) if not replace else {}
        existing_links: dict[str, str] = dict(entry.get("linked_ids") or {}) if not replace else {}
        existing_extras: dict[str, Any] = dict(entry.get("extras") or {}) if not replace else {}

        for k, v in overrides_dict.items():
            if k == "metadata":
                if isinstance(v, dict):
                    for mk, mv in v.items():
                        if mk == "links":
                            if mv is None:
                                existing_meta.pop("links", None)
                            elif isinstance(mv, dict):
                                merged_links = normalize_web_links(existing_meta.get("links"))
                                for raw_lk, raw_lv in mv.items():
                                    norm_pair = normalize_web_links({raw_lk: raw_lv})
                                    if norm_pair:
                                        merged_links.update(norm_pair)
                                        continue
                                    clean_lk = str(raw_lk or "").strip().lower()
                                    canonical_lk = LINK_KEY_ALIASES.get(clean_lk, clean_lk)
                                    if canonical_lk and (raw_lv is None or not str(raw_lv).strip()):
                                        merged_links.pop(canonical_lk, None)
                                if merged_links:
                                    existing_meta["links"] = merged_links
                                else:
                                    existing_meta.pop("links", None)
                        elif mv is not None:
                            existing_meta[mk] = mv
                        else:
                            existing_meta.pop(mk, None)
                elif v is None:
                    existing_meta = {}
            elif k == "media":
                if isinstance(v, dict):
                    existing_media = _merge_override_media(existing_media, v)
                elif v is None:
                    existing_media = {}
            elif k == "linked_ids":
                if isinstance(v, dict):
                    for pk, pv in v.items():
                        clean_prov = str(pk or "").strip().lower()
                        clean_id = "" if pv is None else str(pv).strip()
                        if not clean_prov:
                            continue
                        if clean_id:
                            existing_links[clean_prov] = clean_id
                        else:
                            existing_links.pop(clean_prov, None)
                elif v is None:
                    existing_links = {}
            elif k in ("metadata_sources", "media_sources"):
                if isinstance(v, (list, tuple)):
                    cleaned_order = normalize_source_order(v)
                    if cleaned_order:
                        entry[k] = cleaned_order
                    else:
                        entry.pop(k, None)
                else:
                    entry.pop(k, None)
            elif k == "extras":
                if isinstance(v, dict):
                    for ek, ev in v.items():
                        if ev is not None:
                            existing_extras[ek] = ev
                        else:
                            existing_extras.pop(ek, None)
                elif v is None:
                    existing_extras = {}
            elif k in cls.METADATA_FIELDS:
                if v is not None:
                    existing_meta[k] = v
                else:
                    existing_meta.pop(k, None)
            elif v is not None:
                entry[k] = v
            else:
                entry.pop(k, None)

        existing_meta = normalize_override_metadata(existing_meta)
        if existing_meta:
            entry["metadata"] = existing_meta
        else:
            entry.pop("metadata", None)

        if existing_media:
            entry["media"] = existing_media
        else:
            entry.pop("media", None)

        cleaned_links = normalize_linked_ids_map(existing_links)
        if cleaned_links:
            entry["linked_ids"] = cleaned_links
        else:
            entry.pop("linked_ids", None)

        if existing_extras:
            entry["extras"] = existing_extras
        else:
            entry.pop("extras", None)

        entry = normalize_override_entry(entry)
        if entry:
            data[gid] = entry
        else:
            data.pop(gid, None)

        write_json(path, data)
        logger.info(f"Set overrides for {source_id}:{gid} -> {path}")

        if game_mgr:
            game_mgr._overrides_data = None
            game_mgr.sync_game(gid)

        return data.get(gid, {})

    @classmethod
    def remove_override(
        cls,
        source_id: str,
        game_id: str,
        fields: list[str] | str | None = None,
        game_mgr: Any = None,
        base_dir: Path | None = None,
    ) -> bool:
        """Remove an override entry or specific overridden fields keyed strictly by game_id."""
        path = cls.get_overrides_path(source_id, base_dir=base_dir)
        if not path.is_file():
            return False

        data = normalize_overrides_data(read_json(path, default={}))
        gid = str(game_id).strip()
        if gid not in data:
            return False

        if fields is None:
            del data[gid]
        else:
            field_list = [fields] if isinstance(fields, str) else list(fields)
            entry = dict(data[gid])
            meta = dict(entry.get("metadata") or {}) if isinstance(entry.get("metadata"), dict) else {}
            media = dict(entry.get("media") or {}) if isinstance(entry.get("media"), dict) else {}
            linked_ids = dict(entry.get("linked_ids") or {}) if isinstance(entry.get("linked_ids"), dict) else {}
            extras = dict(entry.get("extras") or {}) if isinstance(entry.get("extras"), dict) else {}

            for f in field_list:
                entry.pop(f, None)
                meta.pop(f, None)
                extras.pop(f, None)
                if f == "metadata":
                    meta = {}
                elif f.startswith("links.") and isinstance(meta.get("links"), dict):
                    meta["links"].pop(f.split(".", 1)[1].strip().lower(), None)
                    if not meta["links"]:
                        meta.pop("links", None)
                elif f.startswith("metadata.") and meta:
                    sub = f.split(".", 1)[1].strip()
                    if sub.startswith("links.") and isinstance(meta.get("links"), dict):
                        meta["links"].pop(sub.split(".", 1)[1].strip().lower(), None)
                        if not meta["links"]:
                            meta.pop("links", None)
                    else:
                        meta.pop(sub, None)
                elif f == "extras":
                    extras = {}
                elif f.startswith("extras.") and extras:
                    extras.pop(f.split(".", 1)[1].strip(), None)
                elif f == "linked_ids":
                    linked_ids = {}
                elif f.startswith("linked_ids.") and linked_ids:
                    linked_ids.pop(f.split(".", 1)[1].strip().lower(), None)
                if f == "media":
                    media = {}
                elif media:
                    media = _strip_override_media_fields(media, f)

            if meta:
                entry["metadata"] = meta
            else:
                entry.pop("metadata", None)

            if media:
                entry["media"] = media
            else:
                entry.pop("media", None)

            cleaned_links = normalize_linked_ids_map(linked_ids)
            if cleaned_links:
                entry["linked_ids"] = cleaned_links
            else:
                entry.pop("linked_ids", None)

            if extras:
                entry["extras"] = extras
            else:
                entry.pop("extras", None)

            if entry:
                data[gid] = entry
            else:
                del data[gid]

        write_json(path, data)
        logger.info(f"Removed override for {source_id}:{gid} (fields={fields}) -> {path}")

        if game_mgr:
            game_mgr._overrides_data = None
            game_mgr.sync_game(gid)

        return True
