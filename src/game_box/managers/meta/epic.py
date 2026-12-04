import contextlib
import logging
import re
import time
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

from curl_cffi import requests as curl_requests

from game_box.core.base.config import MetaConfig, load_game_settings
from game_box.core.base.managers.meta_manager import (
    BaseMetaManager,
    clean_metadata_fields,
    extract_features,
    normalize_play_modes,
)
from game_box.core.base.models import normalize_str_list, normalize_web_links
from game_box.core.mixins.igdb_search import compute_title_similarity
from game_box.core.utils import get_url_ext, read_json, sanitize_text
from game_box.sources.epic.auth import LegendaryAuth

logger = logging.getLogger(__name__)


def _extract_epic_page_slug(store_item: dict[str, Any] | None) -> str | None:
    """Resolve the canonical Epic Store product page slug from offer/catalog mappings or slug fields."""
    if not isinstance(store_item, dict):
        return None
    p_slug = None
    offer_mappings = store_item.get("offerMappings") or []
    cat_mappings = (store_item.get("catalogNs") or {}).get("mappings") or []
    for mapping in offer_mappings + cat_mappings:
        if isinstance(mapping, dict) and mapping.get("pageType") == "productHome":
            p_slug = mapping.get("pageSlug")
            break
    if not p_slug:
        p_slug = store_item.get("productSlug") or store_item.get("urlSlug")
    if p_slug and "/" in str(p_slug):
        p_slug = str(p_slug).split("/")[0]
    cleaned = str(p_slug or "").strip()
    return cleaned or None


class EpicMetaManager(BaseMetaManager):
    """Pure Epic Games metadata, media, and GraphQL store search provider."""

    META_SOURCE: ClassVar[str] = "epic"
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = True

    EPIC_CATALOG_HOST: ClassVar[str] = "catalog-public-service-prod06.ol.epicgames.com"
    EPIC_STORE_CONTENT_API_URL: ClassVar[str] = "https://store-content.ak.epicgames.com/api"
    EPIC_STORE_GRAPHQL_URL: ClassVar[str] = "https://store.epicgames.com/graphql"
    EPIC_STORE_GRAPHQL_QUERY: ClassVar[str] = """
query searchStoreQuery($country: String!, $locale: String!, $keywords: String, $count: Int) {
  Catalog {
    searchStore(country: $country, locale: $locale, keywords: $keywords, count: $count) {
      elements {
        title
        id
        namespace
        description
        keyImages {
          type
          url
        }
        productSlug
        urlSlug
        url
        customAttributes { key value }
        categories { path }
        catalogNs { mappings(pageType: "productHome") { pageSlug pageType } }
        offerMappings { pageSlug pageType }
      }
    }
  }
}
"""
    EPIC_STORE_PAGE_URL: ClassVar[str] = "https://store.epicgames.com"
    AUTH_USER_AGENT: ClassVar[str] = "UELauncher/11.0.1-14907503+++Portal+Release-Live Windows/10.0.19041.1.256.64bit"
    DEFAULT_COUNTRY: ClassVar[str] = "US"
    DEFAULT_LOCALE: ClassVar[str] = "en-US"
    API_REQUEST_DELAY: ClassVar[float] = 0.5

    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {
        "cover": [
            "catalog_cover_tall",
            "product_portrait",
            "store_cover_tall",
            "catalog_cover",
            "store_cover",
            "store_thumbnail",
            "catalog_thumbnail",
        ],
        "hero": [
            "catalog_cover",
            "product_background",
            "store_background",
            "catalog_cover_wide",
            "store_cover_wide",
            "store_cover",
            "store_galleryimage",
        ],
        "logo": ["product_logo", "store_logo", "catalog_logo"],
        "background": [
            "product_background",
            "store_background",
            "catalog_screenshot_0",
            "product_screenshot_0",
            "store_screenshot_0",
            "catalog_cover_wide",
            "store_cover_wide",
            "store_galleryimage",
        ],
    }

    def __init__(
        self,
        meta_config: MetaConfig | None = None,
        *,
        legendary_path: Path | str | None = None,
        legendary_config_dir: Path | str | None = None,
    ) -> None:
        super().__init__(meta_config)
        if legendary_path is None and legendary_config_dir is None:
            game_settings = load_game_settings("epic")
            legendary_path = game_settings.get("legendary_path")
            legendary_config_dir = game_settings.get("legendary_config_dir")

        self.legendary_config_dir: Path | None = Path(legendary_config_dir) if legendary_config_dir else None
        self.auth: LegendaryAuth | None = (
            LegendaryAuth(legendary_path=legendary_path, legendary_config_dir=legendary_config_dir)
            if (legendary_path or legendary_config_dir)
            else None
        )

        self.epic_catalog_host = self.EPIC_CATALOG_HOST
        self.epic_store_content_api_url = self.EPIC_STORE_CONTENT_API_URL
        self.epic_store_graphql_url = self.EPIC_STORE_GRAPHQL_URL
        self.epic_store_graphql_query = self.EPIC_STORE_GRAPHQL_QUERY
        self.epic_store_page_url = self.EPIC_STORE_PAGE_URL
        self.auth_user_agent = self.AUTH_USER_AGENT
        self.default_country: str = str(
            self.meta_config.get("country", self.DEFAULT_COUNTRY) or self.DEFAULT_COUNTRY
        ).strip()
        self.default_locale: str = str(
            self.meta_config.get("locale", self.DEFAULT_LOCALE) or self.DEFAULT_LOCALE
        ).strip()
        self.api_request_delay = self.API_REQUEST_DELAY

        self.scraper = curl_requests.Session(impersonate="chrome")
        self._product_mapping_cache: dict[str, Any] | None = None

    def close(self) -> None:
        """Close the curl_cffi scraper session alongside BaseMetaManager HTTP resources."""
        scraper = getattr(self, "scraper", None)
        if scraper is not None and hasattr(scraper, "close"):
            with contextlib.suppress(Exception):
                scraper.close()
        super().close()

    def _ensure_authorized(self) -> bool:
        """Attempt Epic token verification/refresh only when LegendaryAuth is configured."""
        if not self.auth:
            return False
        return self.auth.is_authorized() or self.auth.refresh()

    def _get_auth_headers(self) -> dict[str, str]:
        """Return Bearer authorization headers if Legendary is authenticated."""
        if not self._ensure_authorized() or not self.auth or not self.auth.token_data:
            return {}
        token = self.auth.token_data.get("access_token")
        if not token:
            return {}
        return {
            "Authorization": f"Bearer {token}",
            "User-Agent": self.auth_user_agent,
        }

    def _resolve_ids_from_local_legendary(self, app_name: str) -> tuple[str, str]:
        """Look up (namespace, catalog_item_id) in Legendary's local metadata directory when present."""
        if not self.legendary_config_dir or not app_name:
            return ("", "")
        meta_file = self.legendary_config_dir / "metadata" / f"{app_name}.json"
        if not meta_file.is_file():
            return ("", "")
        raw = read_json(meta_file, default={})
        if not isinstance(raw, dict):
            return ("", "")
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
        ns = str(meta.get("namespace") or "").strip()
        cid = str(meta.get("catalogItemId") or meta.get("id") or "").strip()
        return (ns, cid)

    def _resolve_epic_payload(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve Epic catalog/product/store payload from cache, hints, or live Store APIs."""
        if isinstance(cached_raw, dict) and any(
            cached_raw.get(k) for k in ("catalog_data", "product_data", "store_item")
        ):
            return cached_raw

        hint_dict = hints if isinstance(hints, dict) else {}
        namespace = str(hint_dict.get("namespace") or "").strip()
        catalog_item_id = str(hint_dict.get("catalog_item_id") or "").strip()
        title_hint = str(hint_dict.get("game_name") or hint_dict.get("title") or "").strip()

        raw_id = str(meta_id or "").strip()
        if ":" in raw_id and (not namespace or not catalog_item_id):
            ns_part, cid_part = raw_id.split(":", 1)
            namespace = namespace or ns_part.strip()
            catalog_item_id = catalog_item_id or cid_part.strip()

        if (not namespace or not catalog_item_id) and raw_id:
            loc_ns, loc_cid = self._resolve_ids_from_local_legendary(raw_id)
            namespace = namespace or loc_ns
            catalog_item_id = catalog_item_id or loc_cid

        catalog_data: dict[str, Any] | None = None
        if namespace and catalog_item_id:
            catalog_data = self._get_catalog_data(namespace, catalog_item_id)

        store_item: dict[str, Any] | None = None
        if not namespace or not catalog_data:
            search_term = title_hint or raw_id
            if search_term:
                candidates = self._search_store(search_term, count=15)
                store_item = next(
                    (
                        el
                        for el in candidates
                        if (namespace and el.get("namespace") == namespace)
                        or (raw_id and (el.get("id") == raw_id or el.get("namespace") == raw_id))
                    ),
                    None,
                )
                if not store_item and title_hint and candidates:
                    store_item = next(
                        (el for el in candidates if str(el.get("title") or "").strip().lower() == title_hint.lower()),
                        None,
                    )
                if store_item and not namespace:
                    namespace = str(store_item.get("namespace") or "").strip()

        product_data: dict[str, Any] | None = None
        if namespace:
            slug = self._get_product_mapping().get(namespace)
            if slug:
                product_data = self._get_product_data(str(slug))

        if not store_item and (title_hint or (catalog_data and catalog_data.get("title"))):
            lookup_title = title_hint or str((catalog_data or {}).get("title") or "").strip()
            if lookup_title and not product_data:
                store_item = self._get_store_item(lookup_title, namespace)

        if not catalog_data and not product_data and not store_item:
            return None

        return {
            "catalog_data": catalog_data or {},
            "product_data": product_data or {},
            "store_item": store_item or {},
        }

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized metadata and raw API payload for an Epic game."""
        payload = self._resolve_epic_payload(meta_id, hints=hints, cached_raw=cached_raw)
        if not payload:
            return None

        parsed = clean_metadata_fields(
            self._parse_metadata(
                payload.get("catalog_data") or {},
                product_data=payload.get("product_data") or None,
                store_item=payload.get("store_item") or None,
            )
        )
        return {
            "meta_source": self.meta_source,
            "meta_id": str(meta_id).strip(),
            "metadata": parsed,
            "raw": payload,
        }

    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return slot-mapped Epic image URLs."""
        payload = self._resolve_epic_payload(meta_id, hints=hints, cached_raw=cached_raw)
        if not payload:
            return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}

        raw_images = self._collect_images(
            payload.get("catalog_data") or {},
            product_data=payload.get("product_data") or None,
            store_item=payload.get("store_item") or None,
        )
        return {
            "image_urls": self.build_slot_image_urls(raw_images),
            "video_urls": {},
            "manual_urls": [],
            "music_urls": [],
            "raw": payload,
        }

    def fetch_asset_bytes(self, url: str) -> bytes | None:
        """Download image bytes using requests first, then curl_cffi Chrome session on Epic CDNs."""
        data = super().fetch_asset_bytes(url)
        if data:
            return data
        if not url:
            return None
        try:
            response = self.scraper.get(url, timeout=self.image_download_timeout)
            if response.status_code == 200 and response.content:
                return response.content
        except Exception as e:
            logger.debug(f"Epic scraper fallback download failed for {url}: {e}")
        return None

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search Epic Store via GraphQL and return ranked MetaSearchResult candidates."""
        clean_query = str(query or "").strip()
        if not clean_query:
            return []
        elements = self._search_store(clean_query, count=int(kwargs.get("limit", 15)))
        candidates: list[dict[str, Any]] = []
        for el in elements:
            if not isinstance(el, dict):
                continue
            title = str(el.get("title") or "").strip()
            namespace = str(el.get("namespace") or "").strip()
            item_id = str(el.get("id") or "").strip()
            if not title or not item_id:
                continue
            meta_id = f"{namespace}:{item_id}" if namespace else item_id

            developer = ""
            for attr in el.get("customAttributes") or []:
                if isinstance(attr, dict) and attr.get("key") == "developerName":
                    developer = str(attr.get("value") or "").strip()
                    break

            cover_url = ""
            by_type = {
                str(img.get("type") or ""): str(img.get("url") or "")
                for img in (el.get("keyImages") or [])
                if isinstance(img, dict) and img.get("url")
            }
            for preferred_key in ("DieselGameBoxTall", "OfferImageTall", "DieselGameBox", "Thumbnail"):
                if by_type.get(preferred_key):
                    cover_url = by_type[preferred_key]
                    break

            score = round(compute_title_similarity(clean_query, title), 4)
            candidates.append(
                {
                    "meta_source": self.meta_source,
                    "meta_id": meta_id,
                    "title": title,
                    "release_year": "",
                    "developer": developer,
                    "cover_url": cover_url,
                    "score": score,
                    "raw": el,
                }
            )
        candidates.sort(key=lambda c: float(c.get("score") or 0.0), reverse=True)
        return candidates

    def _parse_metadata(
        self,
        catalog_data: dict[str, Any],
        product_data: dict[str, Any] | None = None,
        store_item: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Parse normalized metadata fields from Epic catalog, product, and store payloads."""
        catalog_meta = catalog_data.get("meta") or {}

        product_meta: dict[str, Any] = {}
        product_about: dict[str, Any] = {}
        if product_data and product_data.get("pages"):
            pages = product_data["pages"]
            page = next((p for p in pages if p.get("type") == "productHome"), pages[0])
            page_data = page.get("data", {})
            product_meta = page_data.get("meta", {})
            product_about = page_data.get("about", {})

        title = (
            product_meta.get("title")
            or catalog_data.get("title")
            or (store_item.get("title") if store_item else "")
            or ""
        )
        release_date = (
            product_meta.get("releaseDate") or catalog_meta.get("releaseDate") or catalog_data.get("creationDate") or ""
        )
        description = sanitize_text(
            product_about.get("description")
            or product_about.get("shortDescription")
            or catalog_meta.get("description")
            or catalog_meta.get("longDescription")
            or (store_item.get("description") if store_item else "")
            or ""
        )

        devs: list[str] = []
        dev_raw = product_meta.get("developer")
        if dev_raw:
            if isinstance(dev_raw, list):
                devs.extend(str(d).strip() for d in dev_raw if str(d).strip())
            elif str(dev_raw).strip():
                devs.append(str(dev_raw).strip())
        elif cat_dev := str(catalog_data.get("developer") or "").strip():
            devs.append(cat_dev)

        pubs: list[str] = []
        pub_raw = product_meta.get("publisher")
        if pub_raw:
            if isinstance(pub_raw, list):
                pubs.extend(str(p).strip() for p in pub_raw if str(p).strip())
            elif str(pub_raw).strip():
                pubs.append(str(pub_raw).strip())

        if store_item:
            for attr in store_item.get("customAttributes") or []:
                if not isinstance(attr, dict):
                    continue
                if not devs and attr.get("key") == "developerName":
                    attr_dev = str(attr.get("value") or "").strip()
                    if attr_dev:
                        devs.append(attr_dev)
                if not pubs and attr.get("key") == "publisherName":
                    attr_pub = str(attr.get("value") or "").strip()
                    if attr_pub:
                        pubs.append(attr_pub)

        genres: list[str] = []
        tags: list[str] = []
        raw_mode_tokens: list[str] = []

        def _collect_categories(items: list[dict[str, Any]]) -> None:
            for cat in items:
                if not isinstance(cat, dict):
                    continue
                path = str(cat.get("path") or "")
                lower_path = path.lower()
                if lower_path in ("games", "games/edition", "games/edition/base", "applications"):
                    continue
                if lower_path.startswith("audience/") or any(
                    tok in lower_path for tok in ("coop", "co-op", "multiplayer", "singleplayer")
                ):
                    raw_mode_tokens.append(path.split("/")[-1] if "/" in path else lower_path)
                elif "/" in path:
                    genres.append(path.split("/")[-1].capitalize())

        if store_item:
            _collect_categories(store_item.get("categories") or [])
            for tag in store_item.get("tags") or []:
                if not isinstance(tag, dict):
                    continue
                tag_name = str(tag.get("name") or "").strip()
                if tag_name:
                    tags.append(tag_name)
                    raw_mode_tokens.append(tag_name)
        _collect_categories(catalog_data.get("categories") or [])

        links_raw: dict[str, str] = {}
        if page_slug := _extract_epic_page_slug(store_item):
            links_raw["epic"] = f"{self.epic_store_page_url}/{self.default_locale}/p/{page_slug}"

        return {
            "title": str(title).strip(),
            "release_date": str(release_date).strip(),
            "description": description,
            "developers": normalize_str_list(devs),
            "publishers": normalize_str_list(pubs),
            "genres": normalize_str_list(genres),
            "play_modes": normalize_play_modes(raw_mode_tokens),
            "features": extract_features(raw_mode_tokens),
            "tags": normalize_str_list(tags),
            "links": normalize_web_links(links_raw),
        }

    def _get_catalog_data(self, namespace: str, catalog_item_id: str) -> dict[str, Any] | None:
        """Fetch Epic Catalog API item details."""
        try:
            url = f"https://{self.epic_catalog_host}/catalog/api/shared/namespace/{namespace}/bulk/items"
            params = {
                "id": catalog_item_id,
                "includeDLCDetails": True,
                "includeMainGameDetails": True,
                "country": self.default_country,
                "locale": self.default_locale,
            }
            headers = self._get_auth_headers()
            headers["User-Agent"] = self.auth_user_agent
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(url, params=params, headers=headers, timeout=15)
            response.raise_for_status()
            data = response.json()
            return data.get(catalog_item_id) if isinstance(data, dict) else None
        except Exception as e:
            logger.warning(f"Failed to get Epic catalog data: {e}")
            return None

    def _get_product_mapping(self) -> dict[str, Any]:
        """Retrieve and cache Epic namespace-to-product-slug mapping."""
        if self._product_mapping_cache is not None:
            return self._product_mapping_cache
        try:
            url = f"{self.epic_store_content_api_url}/content/productmapping"
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.scraper.get(url, timeout=15)
            if response.ok:
                data = response.json()
                self._product_mapping_cache = data if isinstance(data, dict) else {}
                return self._product_mapping_cache
        except Exception as e:
            logger.warning(f"Error fetching Epic product mapping: {e}")
        return {}

    def _get_product_data(self, slug: str) -> dict[str, Any] | None:
        """Fetch Epic Content Product API details for a store slug."""
        try:
            url = f"{self.epic_store_content_api_url}/{self.default_locale}/content/products/{slug}"
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.scraper.get(url, timeout=15)
            if response.ok:
                return response.json()
        except Exception as e:
            logger.warning(f"Error fetching Epic product details for {slug}: {e}")
        return None

    def _search_store(self, term: str, count: int = 20) -> list[dict[str, Any]]:
        """Query Epic Store GraphQL searchStore endpoint."""
        try:
            payload = {
                "query": self.epic_store_graphql_query,
                "variables": {
                    "keywords": term,
                    "count": count,
                    "country": self.default_country,
                    "locale": self.default_locale,
                },
            }
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.scraper.post(self.epic_store_graphql_url, json=payload, timeout=15)
            response.raise_for_status()
            elements = response.json().get("data", {}).get("Catalog", {}).get("searchStore", {}).get("elements", [])
            return elements if isinstance(elements, list) else []
        except Exception as e:
            logger.warning(f"Epic store search failed for '{term}': {e}")
            return []

    def _get_store_item(self, title: str, namespace: str) -> dict[str, Any] | None:
        """Search Epic Store by title and match by namespace or exact title."""
        store_items = self._search_store(title, count=20)
        if not store_items:
            return None
        if namespace:
            by_ns = next((el for el in store_items if el.get("namespace") == namespace), None)
            if by_ns:
                return by_ns
        return next(
            (el for el in store_items if str(el.get("title") or "").strip().lower() == title.strip().lower()),
            None,
        )

    def _get_store_page_html(self, slug: str) -> str | None:
        """Fetch Epic store page HTML for fallback logo/background scraping."""
        try:
            url = f"{self.epic_store_page_url}/{self.default_locale}/p/{slug}"
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.scraper.get(url, timeout=15)
            if response.status_code == 404:
                return None
            if "/not-found" in response.url or slug not in response.url:
                return None
            response.raise_for_status()
            return response.text
        except Exception as e:
            logger.debug(f"Error fetching Epic store page HTML for {slug}: {e}")
            return None

    def _collect_images(
        self,
        catalog_data: dict[str, Any],
        product_data: dict[str, Any] | None = None,
        store_item: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Collect named Epic asset URLs across catalog, product, store item, and page HTML."""
        images: dict[str, str] = {}
        images.update(self._get_images_from_catalog_data(catalog_data))
        if product_data:
            images.update(self._get_images_from_product_data(product_data))
        if store_item:
            images.update(self._get_images_from_store_item(store_item))
            if (page_slug := _extract_epic_page_slug(store_item)) and (
                store_html := self._get_store_page_html(page_slug)
            ):
                images.update(self._get_images_from_store_html(store_html))
        return images

    def _get_images_from_catalog_data(self, catalog_data: dict[str, Any]) -> dict[str, str]:
        """Extract keyImages from Epic Catalog API response."""
        images: dict[str, str] = {}
        image_map = {
            "DieselGameBox": "cover",
            "DieselGameBoxWide": "cover_wide",
            "DieselGameBoxTall": "cover_tall",
            "DieselGameBoxLogo": "logo",
            "OfferImageTall": "cover_tall",
            "OfferImageWide": "cover_wide",
            "Thumbnail": "thumbnail",
        }
        for img in catalog_data.get("keyImages") or []:
            img_type = img.get("type", "unknown")
            url = img.get("url")
            if not url:
                continue
            if img_type == "Screenshot":
                existing = sum(1 for k in images if k.startswith("catalog_screenshot_"))
                images[f"catalog_screenshot_{existing}{get_url_ext(url) or '.jpg'}"] = url
            else:
                base_name = image_map.get(img_type, str(img_type).lower())
                images[f"catalog_{base_name}{get_url_ext(url) or '.jpg'}"] = url
        return images

    def _get_images_from_product_data(self, product_data: dict[str, Any]) -> dict[str, str]:
        """Extract hero, portrait, logo, and screenshots from Epic Product API data."""
        images: dict[str, str] = {}
        pages = product_data.get("pages")
        if not pages:
            return images

        page = next((p for p in pages if p.get("type") == "productHome"), pages[0])
        page_data = page.get("data", {})
        url_slots = (
            ("product_background", page_data.get("hero", {}).get("backgroundImageUrl")),
            ("product_portrait", page_data.get("hero", {}).get("portraitBackgroundImageUrl")),
            ("product_logo", page_data.get("hero", {}).get("logoImage", {}).get("src")),
            ("product_about", page_data.get("about", {}).get("image", {}).get("src")),
        )
        for prefix, url in url_slots:
            if url:
                images[f"{prefix}{get_url_ext(url) or '.jpg'}"] = url

        for i, item in enumerate(page_data.get("carousel", {}).get("items", [])):
            if url := item.get("image", {}).get("src"):
                images[f"product_screenshot_{i}{get_url_ext(url) or '.jpg'}"] = url
        return images

    def _get_images_from_store_item(self, store_item: dict[str, Any]) -> dict[str, str]:
        """Extract keyImages from Epic GraphQL searchStore elements."""
        images: dict[str, str] = {}
        image_map = {
            "OfferImageWide": "cover_wide",
            "OfferImageTall": "cover_tall",
            "Thumbnail": "thumbnail",
            "BoxArtHighRes": "cover",
            "DieselGameBox": "cover",
            "DieselGameBoxWide": "cover_wide",
            "DieselGameBoxTall": "cover_tall",
            "DieselGameBoxLogo": "logo",
            "OgImage": "cover_wide",
            "Wide": "cover_wide",
            "Tall": "cover_tall",
        }
        for img in store_item.get("keyImages") or []:
            img_type = img.get("type", "unknown")
            url = img.get("url")
            if not url:
                continue
            if str(url).startswith("com.epicgames.video.qs://"):
                try:
                    queries = parse_qs(urlparse(url).query)
                    if cover_urls := queries.get("cover"):
                        url = cover_urls[0]
                except Exception as e:
                    logger.debug(f"Failed to parse Epic video cover URL '{url}': {e}")
            if not str(url).startswith("http"):
                continue
            if img_type == "featuredMedia":
                existing = sum(1 for k in images if k.startswith("store_screenshot_"))
                images[f"store_screenshot_{existing}{get_url_ext(url) or '.jpg'}"] = url
            else:
                base_name = image_map.get(img_type, str(img_type).lower())
                images[f"store_{base_name}{get_url_ext(url) or '.jpg'}"] = url
        return images

    def _get_images_from_store_html(self, html: str) -> dict[str, str]:
        """Scrape logo and backgroundImageUrl from Epic store HTML."""
        images: dict[str, str] = {}

        def _extract(pattern: str, key_prefix: str) -> None:
            m = re.search(pattern, html, re.IGNORECASE | re.DOTALL)
            if not m:
                return
            url = m.group(1).replace(r"\/", "/").replace(r"\u002F", "/")
            if url:
                images[f"{key_prefix}{get_url_ext(url) or '.jpg'}"] = url

        _extract(r'"logo"\s*:\s*\{\s*"imageSrc"\s*:\s*"(.*?)"', "store_logo")
        _extract(r'"backgroundImageUrl"\s*:\s*"(.*?)"', "store_background")
        return images
