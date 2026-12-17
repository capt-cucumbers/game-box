import logging
import re
import time
from typing import Any, ClassVar

from game_box.core.base.config import MetaConfig
from game_box.core.base.managers.meta_manager import (
    BaseMetaManager,
    clean_metadata_fields,
    extract_features,
    normalize_play_modes,
)
from game_box.core.base.models import normalize_score, normalize_str_list, normalize_web_links
from game_box.core.mixins.igdb_search import compute_title_similarity
from game_box.core.utils import sanitize_text
from game_box.sources.xbox.helpers import (
    lookup_product_by_alt_id,
    lookup_products_by_ids,
    normalize_displaycatalog_url,
    search_displaycatalog,
)

logger = logging.getLogger(__name__)

_IMAGE_PURPOSE_TO_KEY: dict[str, str] = {
    "poster": "dc_poster",
    "boxart": "dc_boxart",
    "brandedkeyart": "dc_brandedkeyart",
    "superheroart": "dc_superheroart",
    "titledheroart": "dc_titledheroart",
    "logo": "dc_logo",
    "tile": "dc_tile",
    "featurepromotionsquareart": "dc_boxart",
}


def _extract_release_date(raw_date: Any) -> str:
    """Normalize DisplayCatalog ISO release timestamps to YYYY-MM-DD strings."""
    text = str(raw_date or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return text


def _extract_age_ratings(mkt: dict[str, Any]) -> list[str]:
    """Extract normalized board-prefixed age ratings (ESRB ordered first) from MarketProperties."""
    ratings = [r for r in (mkt.get("ContentRatings") or []) if isinstance(r, dict)]
    if not ratings:
        return []
    ordered = sorted(
        ratings,
        key=lambda r: 0 if "esrb" in str(r.get("RatingSystem") or "").lower() else 1,
    )
    formatted: list[str] = []
    for entry in ordered:
        system_raw = str(entry.get("RatingSystem") or "").strip()
        rating_id = str(entry.get("RatingId") or entry.get("RatingValue") or "").strip()
        if not rating_id:
            continue
        if ":" in rating_id:
            board, code = rating_id.split(":", 1)
            board = system_raw or board.strip()
            code = code.strip()
            label = f"{board} {code}".strip() if board else code
        elif system_raw and not rating_id.lower().startswith(system_raw.lower()):
            label = f"{system_raw} {rating_id}"
        else:
            label = rating_id
        if label:
            formatted.append(label)
    return normalize_str_list(formatted)


def _extract_community_score(mkt: dict[str, Any]) -> int | None:
    """Extract AllTime Xbox Store user rating (0-5 scale) converted to 0-100 percentage."""
    usage_entries = [u for u in (mkt.get("UsageData") or []) if isinstance(u, dict)]
    if not usage_entries:
        return None
    preferred = next(
        (u for u in usage_entries if str(u.get("AggregateTimeSpan") or "").lower() == "alltime"),
        usage_entries[0],
    )
    avg = preferred.get("AverageRating")
    count = preferred.get("RatingCount")
    if isinstance(avg, int | float) and avg > 0 and (count is None or (isinstance(count, int) and count > 0)):
        return normalize_score(float(avg) * 20.0)
    return None


def _split_camel_tokens(name: str) -> str:
    """Convert DisplayCatalog PascalCase attribute names into space-separated tokens."""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name or ""))
    return spaced.replace("Capability ", "").strip()


class XboxMetaManager(BaseMetaManager):
    """Public Microsoft Store DisplayCatalog metadata, media, and search provider."""

    META_SOURCE: ClassVar[str] = "xbox"
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = True

    DEFAULT_MARKET: ClassVar[str] = "US"
    DEFAULT_LANGUAGE: ClassVar[str] = "en-us"
    API_REQUEST_DELAY: ClassVar[float] = 0.1

    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {
        "cover": ["dc_poster", "dc_boxart", "dc_brandedkeyart", "dc_tile"],
        "hero": ["dc_superheroart", "dc_titledheroart", "dc_screenshot_0", "dc_brandedkeyart"],
        "logo": ["dc_logo", "dc_brandedkeyart"],
        "icon": ["dc_tile", "dc_logo", "dc_boxart"],
        "background": ["dc_screenshot_0", "dc_superheroart", "dc_screenshot_1"],
    }

    def __init__(self, meta_config: MetaConfig | None = None) -> None:
        super().__init__(meta_config)
        self.market: str = str(self.meta_config.get("market", self.DEFAULT_MARKET) or self.DEFAULT_MARKET).strip()
        self.language: str = str(
            self.meta_config.get("language", self.DEFAULT_LANGUAGE) or self.DEFAULT_LANGUAGE
        ).strip()
        self.api_request_delay: float = self.API_REQUEST_DELAY

    def _resolve_product(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a DisplayCatalog product record from cache, hints, or public lookup APIs."""
        if isinstance(cached_raw, dict) and cached_raw.get("ProductId"):
            return cached_raw
        if isinstance(hints, dict) and isinstance(hints.get("product"), dict) and hints["product"].get("ProductId"):
            return hints["product"]

        clean_id = str(meta_id or "").strip()
        if clean_id:
            if "_" in clean_id:
                found = lookup_product_by_alt_id(
                    "PackageFamilyName",
                    clean_id,
                    market=self.market,
                    language=self.language,
                    session=self.session,
                )
                if found:
                    return found
            elif clean_id.isdigit():
                found = lookup_product_by_alt_id(
                    "XboxTitleId",
                    clean_id,
                    market=self.market,
                    language=self.language,
                    session=self.session,
                )
                if found:
                    return found
            else:
                products = lookup_products_by_ids(
                    [clean_id],
                    market=self.market,
                    language=self.language,
                    session=self.session,
                )
                if products:
                    return products[0]

        if isinstance(hints, dict):
            alt_pid = str(hints.get("xbox") or hints.get("store_id") or "").strip()
            if alt_pid and alt_pid != clean_id:
                products = lookup_products_by_ids(
                    [alt_pid],
                    market=self.market,
                    language=self.language,
                    session=self.session,
                )
                if products:
                    return products[0]
            alt_pfn = str(hints.get("pfn") or "").strip()
            if alt_pfn:
                found = lookup_product_by_alt_id(
                    "PackageFamilyName",
                    alt_pfn,
                    market=self.market,
                    language=self.language,
                    session=self.session,
                )
                if found:
                    return found
            alt_tid = str(hints.get("title_id") or "").strip()
            if alt_tid:
                found = lookup_product_by_alt_id(
                    "XboxTitleId",
                    alt_tid,
                    market=self.market,
                    language=self.language,
                    session=self.session,
                )
                if found:
                    return found

        return None

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized metadata and raw DisplayCatalog product payload."""
        product = self._resolve_product(meta_id, hints=hints, cached_raw=cached_raw)
        if not product:
            return None

        resolved_id = str(product.get("ProductId") or meta_id).strip().upper()
        parsed = clean_metadata_fields(self._parse_metadata(product))
        return {
            "meta_source": self.meta_source,
            "meta_id": resolved_id,
            "metadata": parsed,
            "raw": product,
        }

    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return slot-mapped DisplayCatalog image URLs."""
        product = self._resolve_product(meta_id, hints=hints, cached_raw=cached_raw)
        if not product:
            return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}

        raw_images = self._collect_images(product)
        return {
            "image_urls": self.build_slot_image_urls(raw_images),
            "video_urls": {},
            "manual_urls": [],
            "music_urls": [],
            "raw": product,
        }

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search Microsoft Store DisplayCatalog autosuggest and return ranked candidates."""
        clean_query = str(query or "").strip()
        if not clean_query:
            return []

        limit = max(1, int(kwargs.get("limit", 15)))
        if self.api_request_delay > 0:
            time.sleep(self.api_request_delay)

        elements = search_displaycatalog(
            clean_query,
            market=self.market,
            language=self.language,
            session=self.session,
        )
        candidates: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for el in elements:
            product_id = str(el.get("ProductId") or "").strip().upper()
            title = str(el.get("Title") or "").strip()
            if not product_id or not title or product_id in seen_ids:
                continue
            seen_ids.add(product_id)

            cover_url = normalize_displaycatalog_url(str(el.get("ImageUrl") or ""))
            if not cover_url:
                for img in el.get("Images") or []:
                    if isinstance(img, dict) and img.get("Uri"):
                        cover_url = normalize_displaycatalog_url(str(img.get("Uri")))
                        break

            score = round(compute_title_similarity(clean_query, title), 4)
            candidates.append(
                {
                    "meta_source": self.meta_source,
                    "meta_id": product_id,
                    "title": title,
                    "release_year": "",
                    "developer": "",
                    "cover_url": cover_url,
                    "score": score,
                    "raw": el,
                }
            )

        candidates.sort(key=lambda c: float(c.get("score") or 0.0), reverse=True)
        return candidates[:limit]

    # -- Parsing Helpers --

    def _parse_metadata(self, product: dict[str, Any]) -> dict[str, Any]:
        """Project a DisplayCatalog product record into canonical METADATA_FIELDS."""
        loc_list = product.get("LocalizedProperties") or []
        loc = loc_list[0] if loc_list and isinstance(loc_list[0], dict) else {}
        mkt_list = product.get("MarketProperties") or []
        mkt = mkt_list[0] if mkt_list and isinstance(mkt_list[0], dict) else {}
        props = product.get("Properties") or {}

        title = str(loc.get("ProductTitle") or "").strip()
        developer = str(loc.get("DeveloperName") or "").strip()
        publisher = str(loc.get("PublisherName") or "").strip()
        release_date = _extract_release_date(mkt.get("OriginalReleaseDate"))
        description = sanitize_text(str(loc.get("ProductDescription") or loc.get("ShortDescription") or ""))
        age_ratings = _extract_age_ratings(mkt)
        community_score = _extract_community_score(mkt)

        raw_categories: list[str] = []
        if props.get("Category"):
            raw_categories.append(str(props["Category"]).strip())
        raw_categories.extend(str(cat).strip() for cat in (props.get("Categories") or []) if str(cat or "").strip())
        genres = normalize_str_list([g for g in raw_categories if g.lower() not in ("games", "other")])

        mode_tokens: list[str] = []
        max_players: int | None = None
        for attr in props.get("Attributes") or []:
            if not isinstance(attr, dict):
                continue
            attr_name = str(attr.get("Name") or "").strip()
            if attr_name:
                mode_tokens.append(_split_camel_tokens(attr_name))
            raw_max = attr.get("Maximum")
            if isinstance(raw_max, int) and raw_max > 0:
                max_players = max(max_players or 0, raw_max)

        video_url = ""
        for vid in loc.get("CMSVideos") or loc.get("Videos") or []:
            if not isinstance(vid, dict):
                continue
            candidate_uri = normalize_displaycatalog_url(str(vid.get("Uri") or vid.get("Url") or ""))
            if candidate_uri:
                video_url = candidate_uri
                break

        product_id = str(product.get("ProductId") or "").strip().upper()
        links = (
            normalize_web_links({"xbox": f"https://www.xbox.com/en-US/games/store/-/{product_id}"})
            if product_id
            else {}
        )

        result: dict[str, Any] = {
            "title": title,
            "release_date": release_date,
            "developers": [developer] if developer else [],
            "publishers": [publisher] if publisher else [],
            "genres": genres,
            "play_modes": normalize_play_modes(mode_tokens),
            "features": extract_features(mode_tokens),
            "age_ratings": age_ratings,
            "video_url": video_url,
            "links": links,
            "description": description,
        }
        if max_players is not None:
            result["max_players"] = max_players
        if community_score is not None:
            result["community_score"] = community_score
        return result

    def _collect_images(self, product: dict[str, Any]) -> dict[str, str]:
        """Extract priority-keyed highest-resolution DisplayCatalog image URLs."""
        loc_list = product.get("LocalizedProperties") or []
        loc = loc_list[0] if loc_list and isinstance(loc_list[0], dict) else {}

        best_by_key: dict[str, tuple[int, str]] = {}
        screenshots: list[str] = []

        for img in loc.get("Images") or []:
            if not isinstance(img, dict):
                continue
            uri = normalize_displaycatalog_url(str(img.get("Uri") or ""))
            if not uri:
                continue
            purpose = str(img.get("ImagePurpose") or "").strip().lower()
            if purpose == "screenshot":
                if uri not in screenshots:
                    screenshots.append(uri)
                continue

            mapped_key = _IMAGE_PURPOSE_TO_KEY.get(purpose)
            if not mapped_key:
                continue
            area = int(img.get("Width") or 0) * int(img.get("Height") or 0)
            prev = best_by_key.get(mapped_key)
            if prev is None or area > prev[0]:
                best_by_key[mapped_key] = (area, uri)

        collected: dict[str, str] = {key: uri for key, (_area, uri) in best_by_key.items()}
        for idx, shot_url in enumerate(screenshots[:5]):
            collected[f"dc_screenshot_{idx}"] = shot_url
        return collected
