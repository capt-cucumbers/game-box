import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from game_box.core.base.config import BASE_DIR
from game_box.core.base.models import normalize_linked_ids_data, normalize_linked_record
from game_box.core.utils import make_dir_if_none, now_iso, read_json, write_json

LINKED_IDS_FILENAME = "linked_ids.json"
VALID_MATCH_STATUSES: tuple[str, ...] = ("linked", "auto_matched", "low_confidence", "unlinked")


def normalize_links_dict(raw: dict[str, Any] | None) -> dict[str, str]:
    """Normalize provider link mappings to trimmed lowercase keys and non-empty strings."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip().lower(): str(v).strip()
        for k, v in raw.items()
        if k is not None and v is not None and str(k).strip() and str(v).strip()
    }


def _derive_match_status(source_id: str, linked_ids: dict[str, str], requested: str | None = None) -> str:
    """Compute a valid match_status from an explicit override or available cross-links."""
    if requested is not None:
        if requested not in VALID_MATCH_STATUSES:
            raise ValueError(f"Invalid match_status {requested!r}; expected one of {VALID_MATCH_STATUSES}.")
        return requested
    src = source_id.strip().lower()
    has_cross_link = any(k != src and bool(v) for k, v in linked_ids.items())
    return "linked" if has_cross_link else "unlinked"


class LinkService:
    """Centralized registry service managing cross-provider links in data/linked_ids.json."""

    def __init__(self, base_dir: Path | None = None) -> None:
        """Initialize a LinkService scoped to base_dir/data/linked_ids.json."""
        self.base_dir: Path = Path(base_dir or BASE_DIR)
        self.path: Path = self.base_dir / "data" / LINKED_IDS_FILENAME
        self._lock: threading.RLock = threading.RLock()
        self._data: dict[str, dict[str, Any]] = {}
        self._source_index: dict[tuple[str, str], str] = {}
        self._loaded: bool = False
        self._loaded_stat: tuple[int, int] | None = None
        self._batch_depth: int = 0
        self._dirty: bool = False

    @staticmethod
    def _record_source_key(rec: dict[str, Any]) -> tuple[str, str] | None:
        """Extract normalized (source_id, native_game_id) key from a link record."""
        rec_src = str(rec.get("source_id", "")).strip().lower()
        links = rec.get("linked_ids")
        if not rec_src or not isinstance(links, dict):
            return None
        gid = str(links.get(rec_src) or "").strip()
        if not gid:
            return None
        return (rec_src, gid)

    def _rebuild_source_index(self) -> None:
        """Rebuild the O(1) (source_id, native_id) -> global_id index from _data."""
        index: dict[tuple[str, str], str] = {}
        for gid_key, rec in self._data.items():
            key = self._record_source_key(rec)
            if key is not None:
                index.setdefault(key, gid_key)
        self._source_index = index

    def _update_source_index(
        self,
        gid_key: str,
        old_key: tuple[str, str] | None,
        new_rec: dict[str, Any],
    ) -> None:
        """Update _source_index incrementally when a single record is inserted or modified."""
        new_key = self._record_source_key(new_rec)
        if old_key == new_key:
            if new_key is not None:
                self._source_index.setdefault(new_key, gid_key)
            return
        if old_key is not None and self._source_index.get(old_key) == gid_key:
            del self._source_index[old_key]
        if new_key is not None:
            self._source_index.setdefault(new_key, gid_key)

    def _current_file_stat(self) -> tuple[int, int] | None:
        """Return (mtime_ns, st_size) for the registry file if it exists on disk."""
        if not self.path.is_file():
            return None
        st = self.path.stat()
        return (st.st_mtime_ns, st.st_size)

    def _ensure_loaded(self, force: bool = False) -> dict[str, dict[str, Any]]:
        """Load linked_ids.json lazily or refresh when externally modified on disk."""
        with self._lock:
            if self._batch_depth > 0 and self._loaded and not force:
                return self._data
            stat = self._current_file_stat()
            if force or not self._loaded or stat != self._loaded_stat:
                raw = read_json(self.path, default={}) if stat is not None else {}
                self._data = normalize_linked_ids_data(raw)
                self._rebuild_source_index()
                self._loaded = True
                self._loaded_stat = stat
                self._dirty = False
            return self._data

    def reload(self) -> dict[str, dict[str, Any]]:
        """Force reload of linked_ids.json from disk."""
        with self._lock:
            return self._ensure_loaded(force=True)

    def save(self) -> None:
        """Atomically persist the in-memory link registry to data/linked_ids.json."""
        with self._lock:
            make_dir_if_none(self.path.parent)
            write_json(self.path, self._data)
            self._loaded = True
            self._loaded_stat = self._current_file_stat()
            self._dirty = False

    def _maybe_commit(self) -> None:
        """Persist immediately unless inside a batch() transaction."""
        with self._lock:
            if self._batch_depth > 0:
                self._dirty = True
                return
            self.save()

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Defer disk writes across multiple updates and flush once on exit."""
        with self._lock:
            self._ensure_loaded()
            self._batch_depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._batch_depth -= 1
                if self._batch_depth == 0 and self._dirty:
                    self.save()

    # -- Queries --

    def all_records(self) -> dict[str, dict[str, Any]]:
        """Return a deep copy of all records keyed by global_id."""
        with self._lock:
            data = self._ensure_loaded()
            return {gid: {**rec, "linked_ids": dict(rec.get("linked_ids", {}))} for gid, rec in data.items()}

    def get_record(self, global_id: str) -> dict[str, Any] | None:
        """Return the link record for global_id, or None if not registered."""
        with self._lock:
            rec = self._ensure_loaded().get(str(global_id).strip())
            if not rec:
                return None
            return {**rec, "linked_ids": dict(rec.get("linked_ids", {}))}

    def get_linked_ids(self, global_id: str) -> dict[str, str]:
        """Return a normalized copy of linked_ids for global_id."""
        with self._lock:
            rec = self._ensure_loaded().get(str(global_id).strip())
            if not rec:
                return {}
            return dict(rec.get("linked_ids", {}))

    def get_linked_id(self, global_id: str, provider: str) -> str | None:
        """Return the linked ID for a specific provider (case-insensitive), or None."""
        prov = str(provider).strip().lower()
        if not prov:
            return None
        return self.get_linked_ids(global_id).get(prov) or None

    def get_match_status(self, global_id: str) -> str:
        """Return the match_status for global_id, defaulting to 'unlinked' when absent."""
        with self._lock:
            rec = self._ensure_loaded().get(str(global_id).strip())
            if not rec:
                return "unlinked"
            status = str(rec.get("match_status", "")).strip()
            if status in VALID_MATCH_STATUSES:
                return status
            return _derive_match_status(rec.get("source_id", ""), rec.get("linked_ids", {}))

    def find_by_source_game(self, source_id: str, game_id: str) -> dict[str, Any] | None:
        """Locate the link record matching (source_id, game_id)."""
        src = str(source_id).strip().lower()
        gid = str(game_id).strip()
        if not src or not gid:
            return None
        with self._lock:
            data = self._ensure_loaded()
            global_id = self._source_index.get((src, gid))
            if not global_id:
                return None
            rec = data.get(global_id)
            if not rec:
                return None
            return {**rec, "linked_ids": dict(rec.get("linked_ids", {}))}

    def find_by_provider_id(self, provider: str, provider_id: str) -> list[dict[str, Any]]:
        """Return all link records containing provider -> provider_id."""
        prov = str(provider).strip().lower()
        pid = str(provider_id).strip()
        if not prov or not pid:
            return []
        with self._lock:
            matches: list[dict[str, Any]] = []
            for rec in self._ensure_loaded().values():
                links = rec.get("linked_ids", {})
                if links.get(prov) == pid:
                    matches.append({**rec, "linked_ids": dict(links)})
            return matches

    # -- Mutations --

    def seed_from_game(
        self,
        global_id: str,
        source_id: str,
        game_id: str,
        game_name: str = "",
        hints: dict[str, str] | None = None,
        *,
        match_status: str | None = None,
    ) -> dict[str, Any]:
        """Seed native identity and optional hints offline without overwriting existing keys."""
        gid_key = str(global_id).strip()
        if not gid_key:
            raise ValueError("global_id must be a non-empty string.")
        src = str(source_id).strip().lower()
        native_id = str(game_id).strip()
        if not src or not native_id:
            raise ValueError("source_id and game_id must be non-empty strings.")

        seed_links = {src: native_id}
        seed_links.update(normalize_links_dict(hints))

        with self._lock:
            data = self._ensure_loaded()
            existing = data.get(gid_key)
            if existing is None:
                ts = now_iso()
                resolved_status = _derive_match_status(src, seed_links, match_status)
                record = normalize_linked_record(
                    {
                        "global_id": gid_key,
                        "source_id": src,
                        "game_name": game_name.strip(),
                        "match_status": resolved_status,
                        "linked_ids": seed_links,
                        "added_at": ts,
                        "updated_at": ts,
                    }
                )
                data[gid_key] = record
                self._update_source_index(gid_key, None, record)
                self._maybe_commit()
                return {**record, "linked_ids": dict(record["linked_ids"])}

            old_key = self._record_source_key(existing)
            changed = False
            links = dict(existing.get("linked_ids", {}))
            for k, v in seed_links.items():
                if not links.get(k):
                    links[k] = v
                    changed = True

            clean_name = game_name.strip()
            if clean_name and existing.get("game_name") != clean_name:
                existing["game_name"] = clean_name
                changed = True

            if not existing.get("source_id"):
                existing["source_id"] = src
                changed = True

            current_status = existing.get("match_status", "")
            if match_status is not None:
                new_status = _derive_match_status(src, links, match_status)
                if new_status != current_status:
                    existing["match_status"] = new_status
                    changed = True
            elif current_status in ("", "unlinked") and _derive_match_status(src, links) == "linked":
                existing["match_status"] = "linked"
                changed = True

            if changed:
                ts = now_iso()
                existing["linked_ids"] = links
                if not existing.get("added_at"):
                    existing["added_at"] = str(existing.get("updated_at") or ts)
                existing["updated_at"] = ts
                normalized = normalize_linked_record(existing)
                data[gid_key] = normalized
                self._update_source_index(gid_key, old_key, normalized)
                self._maybe_commit()

            saved = data[gid_key]
            return {**saved, "linked_ids": dict(saved["linked_ids"])}

    def merge_links(
        self,
        global_id: str,
        new_links: dict[str, str],
        *,
        source_id: str = "",
        game_name: str = "",
        match_status: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Merge additional provider IDs into an entry, creating it if missing."""
        gid_key = str(global_id).strip()
        if not gid_key:
            raise ValueError("global_id must be a non-empty string.")
        cleaned = normalize_links_dict(new_links)
        with self._lock:
            data = self._ensure_loaded()
            existing = data.get(gid_key)

            if existing is None:
                ts = now_iso()
                src = source_id.strip().lower()
                resolved_status = _derive_match_status(src, cleaned, match_status)
                record = normalize_linked_record(
                    {
                        "global_id": gid_key,
                        "source_id": src,
                        "game_name": game_name.strip(),
                        "match_status": resolved_status,
                        "linked_ids": cleaned,
                        "added_at": ts,
                        "updated_at": ts,
                    }
                )
                data[gid_key] = record
                self._update_source_index(gid_key, None, record)
                self._maybe_commit()
                return {**record, "linked_ids": dict(record["linked_ids"])}

            old_key = self._record_source_key(existing)
            changed = False
            links = dict(existing.get("linked_ids", {}))
            for k, v in cleaned.items():
                if overwrite:
                    if links.get(k) != v:
                        links[k] = v
                        changed = True
                elif not links.get(k):
                    links[k] = v
                    changed = True

            src = existing.get("source_id") or source_id.strip().lower()
            if src != existing.get("source_id"):
                existing["source_id"] = src
                changed = True

            clean_name = game_name.strip()
            if clean_name and existing.get("game_name") != clean_name:
                existing["game_name"] = clean_name
                changed = True

            if match_status is not None:
                validated = _derive_match_status(src, links, match_status)
                current_status = str(existing.get("match_status") or "").strip()
                # Never downgrade an explicitly confirmed "linked" record back to auto_matched/unlinked
                if current_status != "linked" and current_status != validated:
                    existing["match_status"] = validated
                    changed = True
            elif existing.get("match_status", "") in ("", "unlinked") and _derive_match_status(src, links) == "linked":
                existing["match_status"] = "linked"
                changed = True

            if changed:
                ts = now_iso()
                existing["linked_ids"] = links
                if not existing.get("added_at"):
                    existing["added_at"] = str(existing.get("updated_at") or ts)
                existing["updated_at"] = ts
                normalized = normalize_linked_record(existing)
                data[gid_key] = normalized
                self._update_source_index(gid_key, old_key, normalized)
                self._maybe_commit()

            saved = data[gid_key]
            return {**saved, "linked_ids": dict(saved["linked_ids"])}

    def set_links(
        self,
        global_id: str,
        linked_ids: dict[str, str],
        *,
        source_id: str = "",
        game_name: str = "",
        match_status: str | None = None,
        preserve_native: bool = True,
    ) -> dict[str, Any]:
        """Replace linked_ids for global_id while optionally preserving the native source key."""
        gid_key = str(global_id).strip()
        if not gid_key:
            raise ValueError("global_id must be a non-empty string.")
        with self._lock:
            data = self._ensure_loaded()
            existing = data.get(gid_key)
            old_key = self._record_source_key(existing) if existing is not None else None

            src = (source_id or (existing.get("source_id", "") if existing else "")).strip().lower()
            name = game_name.strip() if game_name else (existing.get("game_name", "") if existing else "")

            new_links = normalize_links_dict(linked_ids)
            if preserve_native and src and existing:
                native_val = existing.get("linked_ids", {}).get(src)
                if native_val and not new_links.get(src):
                    new_links[src] = native_val

            resolved_status = _derive_match_status(src, new_links, match_status)
            if existing is not None and (
                existing.get("linked_ids") == new_links
                and existing.get("source_id") == src
                and existing.get("game_name") == name
                and existing.get("match_status") == resolved_status
            ):
                return {**existing, "linked_ids": dict(existing["linked_ids"])}

            ts = now_iso()
            added_at = str(existing.get("added_at") or existing.get("updated_at") or ts) if existing else ts
            record = normalize_linked_record(
                {
                    "global_id": gid_key,
                    "source_id": src,
                    "game_name": name,
                    "match_status": resolved_status,
                    "linked_ids": new_links,
                    "added_at": added_at,
                    "updated_at": ts,
                }
            )
            data[gid_key] = record
            self._update_source_index(gid_key, old_key, record)
            self._maybe_commit()
            return {**record, "linked_ids": dict(record["linked_ids"])}

    def set_match_status(self, global_id: str, match_status: str) -> dict[str, Any] | None:
        """Update match_status for an existing record."""
        if match_status not in VALID_MATCH_STATUSES:
            raise ValueError(f"Invalid match_status {match_status!r}; expected one of {VALID_MATCH_STATUSES}.")
        gid_key = str(global_id).strip()
        with self._lock:
            data = self._ensure_loaded()
            existing = data.get(gid_key)
            if existing is None:
                return None
            if existing.get("match_status") == match_status:
                return {**existing, "linked_ids": dict(existing["linked_ids"])}
            old_key = self._record_source_key(existing)
            ts = now_iso()
            existing["match_status"] = match_status
            if not existing.get("added_at"):
                existing["added_at"] = str(existing.get("updated_at") or ts)
            existing["updated_at"] = ts
            normalized = normalize_linked_record(existing)
            data[gid_key] = normalized
            self._update_source_index(gid_key, old_key, normalized)
            self._maybe_commit()
            return {**normalized, "linked_ids": dict(normalized["linked_ids"])}

    def clear_derived_links(self, global_id: str, keep_providers: set[str] | None = None) -> dict[str, Any] | None:
        """Strip derived provider links while keeping native source_id and any keep_providers keys."""
        gid_key = str(global_id).strip()
        with self._lock:
            data = self._ensure_loaded()
            existing = data.get(gid_key)
            if existing is None:
                return None
            src = str(existing.get("source_id", "")).strip().lower()
            keep = {str(p).strip().lower() for p in (keep_providers or set()) if str(p).strip()}
            if src:
                keep.add(src)
            current_links = existing.get("linked_ids", {})
            retained = {k: v for k, v in current_links.items() if k in keep}
            return self.set_links(
                gid_key,
                retained,
                source_id=src,
                game_name=existing.get("game_name", ""),
                preserve_native=False,
            )

    def prune(self, valid_global_ids: set[str]) -> list[str]:
        """Delete entries whose global_id is absent from valid_global_ids and return removed IDs."""
        with self._lock:
            data = self._ensure_loaded()
            valid = {str(g).strip() for g in valid_global_ids if str(g).strip()}
            stale = sorted(gid for gid in data if gid not in valid)
            if not stale:
                return []
            for gid in stale:
                old_key = self._record_source_key(data[gid])
                if old_key is not None and self._source_index.get(old_key) == gid:
                    del self._source_index[old_key]
                del data[gid]
            self._maybe_commit()
            return stale
