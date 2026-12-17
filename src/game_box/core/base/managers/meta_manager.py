import contextlib
import logging
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, ClassVar

import requests

from game_box.core.base.config import MetaConfig
from game_box.core.base.models import (
    METADATA_FIELDS,
    METADATA_LIST_FIELDS,
    METADATA_SCORE_FIELDS,
    normalize_score,
    normalize_str_list,
    normalize_web_links,
)
from game_box.core.mixins.hooks import HookMixin
from game_box.core.protocols import IMetaManager

logger = logging.getLogger(__name__)

_PURE_PLAY_MODE_TOKENS = frozenset(
    {
        "single-player",
        "single player",
        "singleplayer",
        "multi-player",
        "multi player",
        "multiplayer",
        "co-op",
        "coop",
        "co-operative",
        "cooperative",
    }
)


def normalize_play_modes(raw_modes: Iterable[str]) -> list[str]:
    """Normalize arbitrary play-mode labels into a canonical ordered list."""
    normalized: list[str] = []
    for raw in raw_modes:
        val = str(raw or "").strip().lower()
        if not val:
            continue
        if "single player" in val or "single-player" in val or "singleplayer" in val:
            normalized.append("Single-player")
        if (
            "multiplayer" in val
            or "multi-player" in val
            or "multi player" in val
            or "massively" in val
            or "mmo" in val.split()
        ):
            normalized.append("Multi-player")
        if "co-op" in val or "coop" in val or "cooperative" in val or "co-operative" in val:
            normalized.append("Co-op")
    return normalize_str_list(normalized)


def extract_features(raw_items: Iterable[str], *, exclude_play_modes: bool = True) -> list[str]:
    """Normalize feature labels, optionally stripping bare play-mode tokens tracked separately."""
    cleaned: list[str] = []
    for raw in raw_items:
        text = str(raw or "").strip()
        if not text:
            continue
        if exclude_play_modes and text.lower() in _PURE_PLAY_MODE_TOKENS:
            continue
        cleaned.append(text)
    return normalize_str_list(cleaned)


def clean_metadata_fields(raw_meta: dict[str, Any]) -> dict[str, Any]:
    """Filter a provider metadata dict to non-empty canonical METADATA_FIELDS values."""
    cleaned: dict[str, Any] = {}
    for field in METADATA_FIELDS:
        if field not in raw_meta:
            continue
        val = raw_meta[field]
        if field in METADATA_LIST_FIELDS:
            items = normalize_str_list(val)
            if items:
                cleaned[field] = items
            continue
        if field == "links":
            links = normalize_web_links(val)
            if links:
                cleaned[field] = links
            continue
        if field in METADATA_SCORE_FIELDS:
            score = normalize_score(val)
            if score is not None:
                cleaned[field] = score
            continue
        if field == "max_players":
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                cleaned[field] = val
            continue
        if val is None:
            continue
        text = str(val).strip()
        if text:
            cleaned[field] = text
    return cleaned


class BaseMetaManager(HookMixin, IMetaManager):
    """Standalone, filesystem-unaware single-provider base class for metadata and media fetchers."""

    META_SOURCE: ClassVar[str] = ""
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = False
    IMAGE_REQUEST_DELAY: ClassVar[float] = 0.25
    IMAGE_DOWNLOAD_TIMEOUT: ClassVar[int] = 30
    PUBLIC_USER_AGENT: ClassVar[str] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/121.0.0.0 Safari/537.36"
    )
    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {}

    def __init__(self, meta_config: MetaConfig | None = None) -> None:
        """Initialize provider settings from [meta.<meta_source>] with zero filesystem coupling."""
        self._init_hooks()
        self.meta_config: MetaConfig = meta_config or MetaConfig.load(self.meta_source)
        self.enabled: bool = self.meta_config.enabled
        self.image_request_delay: float = self.IMAGE_REQUEST_DELAY
        self.image_download_timeout: int = self.IMAGE_DOWNLOAD_TIMEOUT
        self.public_user_agent: str = self.PUBLIC_USER_AGENT
        self.image_priority_map: dict[str, list[str]] = {k: list(v) for k, v in self.IMAGE_PRIORITY_MAP.items()}
        self.session: requests.Session = requests.Session()
        self.session.headers.update({"User-Agent": self.public_user_agent})

    @property
    def meta_source(self) -> str:
        """Canonical provider identifier matching [meta.<meta_source>] in config.toml."""
        return self.META_SOURCE

    @property
    def supports_metadata(self) -> bool:
        """Return True if this provider supplies structured metadata fields."""
        return self.SUPPORTS_METADATA

    @property
    def supports_media(self) -> bool:
        """Return True if this provider supplies downloadable media URLs."""
        return self.SUPPORTS_MEDIA

    @property
    def supports_search(self) -> bool:
        """Return True if this provider implements free-text title search."""
        return self.SUPPORTS_SEARCH

    def is_configured(self) -> bool:
        """Return True when the provider is enabled and has any required credentials/settings."""
        return bool(self.enabled)

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized metadata + raw API payload for meta_id (MetaFetchResult schema)."""
        return None

    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return slot-mapped media URL candidates for meta_id (MediaAssetUrls schema)."""
        return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}

    def fetch_asset_bytes(self, url: str) -> bytes | None:
        """Download raw asset bytes for a candidate URL using provider HTTP session defaults."""
        if not url:
            return None
        try:
            if self.image_request_delay > 0:
                time.sleep(self.image_request_delay)
            headers = {
                "User-Agent": self.public_user_agent,
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            response = self.session.get(url, headers=headers, timeout=self.image_download_timeout)
            if response.status_code == 200 and response.content:
                return response.content
            logger.debug(f"Candidate URL failed for {self.meta_source} ({url}): HTTP {response.status_code}")
        except Exception as e:
            logger.debug(f"Error downloading asset from {url}: {e}")
        return None

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search this provider by title and return normalized MetaSearchResult entries."""
        return []

    def resolve_links_batch(self, items: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
        """Optional batch cross-ID bridge returning {global_id: {provider: id}}."""
        return {}

    def build_slot_image_urls(self, raw_assets: dict[str, str | list[str]]) -> dict[str, list[str]]:
        """Map named raw asset keys/URLs through IMAGE_PRIORITY_MAP into ordered per-slot URLs."""
        by_stem: dict[str, list[str]] = {}
        for raw_key, url_val in raw_assets.items():
            if not url_val:
                continue
            stem = Path(raw_key).stem if "." in raw_key else raw_key
            urls = [url_val] if isinstance(url_val, str) else [u for u in url_val if u]
            if urls:
                by_stem.setdefault(stem, []).extend(urls)

        slotted: dict[str, list[str]] = {}
        for slot, priority_keys in self.image_priority_map.items():
            candidates: list[str] = []
            for key in priority_keys:
                candidates.extend(by_stem.get(key, []))
            deduped = list(dict.fromkeys(u for u in candidates if u))
            if deduped:
                slotted[slot] = deduped
        return slotted

    def __enter__(self) -> "BaseMetaManager":
        """Enter context manager returning this metadata provider."""
        return self

    def __exit__(self, *_exc: Any) -> None:
        """Close owned HTTP sessions upon exiting context manager."""
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP session cleanly."""
        session = getattr(self, "session", None)
        if session is not None and hasattr(session, "close"):
            with contextlib.suppress(Exception):
                session.close()

    def __del__(self) -> None:
        """Best-effort cleanup of HTTP resources when garbage-collected."""
        self.close()
