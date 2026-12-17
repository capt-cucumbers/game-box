import logging
from pathlib import Path
from typing import Any, ClassVar

from game_box.core.base.config import MetaConfig, load_game_settings
from game_box.core.base.managers.meta_manager import (
    BaseMetaManager,
    clean_metadata_fields,
    extract_features,
    normalize_play_modes,
)
from game_box.core.base.models import normalize_str_list, normalize_web_links
from game_box.core.utils import get_url_ext, read_json, sanitize_text

logger = logging.getLogger(__name__)


class AmazonMetaManager(BaseMetaManager):
    """Pure Amazon metadata and media provider reading Nile's local library index when configured."""

    META_SOURCE: ClassVar[str] = "amazon"
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = False

    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {
        "logo": ["product_logo"],
        "hero": ["product_background_2", "product_background_1"],
        "cover": ["product_icon"],
    }

    def __init__(
        self,
        meta_config: MetaConfig | None = None,
        *,
        nile_config_dir: Path | str | None = None,
    ) -> None:
        super().__init__(meta_config)
        if nile_config_dir is None:
            game_settings = load_game_settings("amazon")
            nile_config_dir = game_settings.get("nile_config_dir")
        self.nile_assets_path: Path | None = (
            Path(nile_config_dir) / "nile" / "library.json" if nile_config_dir else None
        )
        self._library_index: dict[str, dict[str, Any]] = {}
        self._library_stat: tuple[int, int] | None = None

    def _get_library_index(self) -> dict[str, dict[str, Any]]:
        """Lazily load and index nile/library.json by Amazon product ASIN."""
        if not self.nile_assets_path or not self.nile_assets_path.is_file():
            return {}
        st = self.nile_assets_path.stat()
        stat = (st.st_mtime_ns, st.st_size)
        if stat == self._library_stat and self._library_index:
            return self._library_index

        raw_list = read_json(self.nile_assets_path, default=[])
        index: dict[str, dict[str, Any]] = {}
        if isinstance(raw_list, list):
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                product = entry.get("product")
                if not isinstance(product, dict):
                    continue
                asin = str(product.get("id") or "").strip()
                if asin:
                    index[asin] = product
        self._library_index = index
        self._library_stat = stat
        return self._library_index

    def _resolve_product_data(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve an Amazon product payload from cached_raw, hints, or nile/library.json."""
        if isinstance(cached_raw, dict) and cached_raw:
            return cached_raw
        if isinstance(hints, dict) and isinstance(hints.get("product"), dict) and hints["product"]:
            return hints["product"]

        lookup_ids = [str(meta_id).strip()]
        if isinstance(hints, dict) and hints.get("asin"):
            lookup_ids.append(str(hints["asin"]).strip())

        index = self._get_library_index()
        for asin in lookup_ids:
            if asin and asin in index:
                return index[asin]
        return None

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Return normalized Amazon metadata and raw product payload."""
        product_data = self._resolve_product_data(meta_id, hints=hints, cached_raw=cached_raw)
        if not product_data:
            logger.debug(f"Amazon product data not found for '{meta_id}'.")
            return None

        parsed = clean_metadata_fields(self._parse_metadata(product_data))
        return {
            "meta_source": self.meta_source,
            "meta_id": str(product_data.get("id") or meta_id).strip(),
            "metadata": parsed,
            "raw": product_data,
        }

    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return slot-mapped Amazon image URLs."""
        product_data = self._resolve_product_data(meta_id, hints=hints, cached_raw=cached_raw)
        if not product_data:
            return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}

        raw_images = self._collect_images(product_data)
        return {
            "image_urls": self.build_slot_image_urls(raw_images),
            "video_urls": {},
            "manual_urls": [],
            "music_urls": [],
            "raw": product_data,
        }

    def _parse_metadata(self, product_data: dict[str, Any]) -> dict[str, Any]:
        """Extract metadata fields from raw Amazon product payload."""
        details = product_data.get("productDetail", {}).get("details", {})
        genres = details.get("genres", []) if isinstance(details.get("genres"), list) else []
        game_modes = details.get("gameModes", []) if isinstance(details.get("gameModes"), list) else []
        keywords = details.get("keywords", []) if isinstance(details.get("keywords"), list) else []

        raw_devs: list[Any] = []
        if details.get("developer"):
            raw_devs.append(details["developer"])
        if isinstance(details.get("otherDevelopers"), list):
            raw_devs.extend(details["otherDevelopers"])

        raw_pubs: list[Any] = [details["publisher"]] if details.get("publisher") else []

        age_ratings: list[str] = []
        esrb = str(details.get("esrbRating") or "").strip()
        if esrb and esrb.lower() not in ("unrated", "rating pending"):
            age_ratings.append(esrb if esrb.upper().startswith("ESRB") else f"ESRB {esrb}")
        for rat_key in ("pegiRating", "uskRating"):
            rat_val = str(details.get(rat_key) or "").strip()
            if rat_val and rat_val.lower() not in ("unrated", "rating pending"):
                age_ratings.append(rat_val)

        return {
            "title": str(product_data.get("title") or "").strip(),
            "release_date": str(details.get("releaseDate") or "").strip(),
            "description": sanitize_text(product_data.get("description") or ""),
            "developers": normalize_str_list(raw_devs),
            "publishers": normalize_str_list(raw_pubs),
            "genres": normalize_str_list(genres),
            "play_modes": normalize_play_modes(game_modes),
            "features": extract_features(game_modes),
            "tags": normalize_str_list(keywords)[:10],
            "age_ratings": normalize_str_list(age_ratings),
            "links": normalize_web_links(details.get("websites")),
        }

    def _collect_images(self, product_data: dict[str, Any]) -> dict[str, str]:
        """Collect named Amazon asset URLs before priority slot mapping."""
        images: dict[str, str] = {}
        display_details = product_data.get("productDetail", {})
        details = display_details.get("details", {})

        mappings = (
            ("product_icon", display_details.get("iconUrl")),
            ("product_logo", details.get("logoUrl")),
            ("product_background_1", details.get("backgroundUrl1")),
            ("product_background_2", details.get("backgroundUrl2")),
        )
        for prefix, url in mappings:
            if url:
                images[f"{prefix}{get_url_ext(url) or '.jpg'}"] = str(url)
        return images
