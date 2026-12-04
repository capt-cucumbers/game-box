import json
import logging
import re
import time
from typing import Any, ClassVar

from game_box.core.base.config import MetaConfig, load_game_settings
from game_box.core.base.managers.meta_manager import (
    BaseMetaManager,
    clean_metadata_fields,
    extract_features,
    normalize_play_modes,
)
from game_box.core.base.models import normalize_score, normalize_str_list, normalize_web_links
from game_box.core.mixins.igdb_search import compute_title_similarity
from game_box.core.utils import get_url_ext, sanitize_text
from game_box.sources.gog.auth import GOGRepocAuth

logger = logging.getLogger(__name__)


class GOGMetaManager(BaseMetaManager):
    """Pure GOG API/Catalog metadata, media, and store search provider."""

    META_SOURCE: ClassVar[str] = "gog"
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = True

    GOG_API_PRODUCT: ClassVar[str] = "https://api.gog.com/products/{id}"
    GOG_API_GAME: ClassVar[str] = "https://api.gog.com/v2/games/{id}"
    GOG_API_CATALOG: ClassVar[str] = "https://catalog.gog.com/v1/catalog"
    GOG_IMAGE_BASE: ClassVar[str] = "https://images.gog.com/"
    DEFAULT_LOCALE: ClassVar[str] = "en-US"
    API_REQUEST_DELAY: ClassVar[float] = 0.2

    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {
        "icon": ["product_icon", "game_icon", "game_icon_square"],
        "logo": ["game_logo", "catalog_logo", "store_logo"],
        "cover": ["game_cover_vertical", "catalog_cover_vertical", "store_cover"],
        "hero": [
            "game_hero_galaxy",
            "catalog_hero_galaxy",
            "store_hero_galaxy",
            "game_screenshot_0",
        ],
        "background": [
            "game_screenshot_1",
            "product_screenshot_1",
            "game_screenshot_0",
        ],
    }

    def __init__(self, meta_config: MetaConfig | None = None) -> None:
        super().__init__(meta_config)
        self.gog_api_product = self.GOG_API_PRODUCT
        self.gog_api_game = self.GOG_API_GAME
        self.gog_api_catalog = self.GOG_API_CATALOG
        self.gog_image_base = self.GOG_IMAGE_BASE
        self.default_locale: str = str(
            self.meta_config.get("locale", self.DEFAULT_LOCALE) or self.DEFAULT_LOCALE
        ).strip()
        self.api_request_delay = self.API_REQUEST_DELAY

        game_settings = load_game_settings("gog")
        gogrepoc_dir = game_settings.get("gogrepoc_dir")
        gog_email = game_settings.get("gog_email") or ""
        gog_password = game_settings.get("gog_password") or ""
        gog_pass_path = game_settings.get("gog_pass_path")
        self.auth: GOGRepocAuth | None = (
            GOGRepocAuth(
                gogrepoc_dir=gogrepoc_dir,
                gogrepoc_venv_py=game_settings.get("gogrepoc_python_path"),
                gogrepoc_path=game_settings.get("gogrepoc_path"),
                gog_email=gog_email,
                gog_password=gog_password,
                gog_pass_path=gog_pass_path,
            )
            if any((gogrepoc_dir, gog_email, gog_pass_path))
            else None
        )

    def _ensure_authorized(self) -> None:
        """Apply GOG auth cookies/session only when GOGRepocAuth is configured cleanly."""
        if not self.auth:
            return
        if not self.auth.is_authorized():
            self.auth.refresh()

    def _resolve_gog_payload(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve product_data, game_data, and catalog_data from cache or live GOG endpoints."""
        if isinstance(cached_raw, dict) and any(
            cached_raw.get(k) for k in ("product_data", "game_data", "catalog_data")
        ):
            return cached_raw

        clean_id = str(meta_id or "").strip()
        if not clean_id:
            return None

        product_data = self._get_product_data(clean_id)
        game_data = self._get_game_data(clean_id)

        title = ""
        if isinstance(game_data, dict):
            title = str(
                game_data.get("_embedded", {}).get("product", {}).get("title") or game_data.get("title") or ""
            ).strip()
        if not title and isinstance(product_data, dict):
            title = str(product_data.get("title") or "").strip()
        if not title and isinstance(hints, dict):
            title = str(hints.get("game_name") or hints.get("title") or "").strip()

        catalog_data = self._get_catalog_data(title, clean_id) if title else None
        if not product_data and not game_data and not catalog_data:
            return None

        return {
            "product_data": product_data or {},
            "game_data": game_data or {},
            "catalog_data": catalog_data or {},
        }

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized GOG metadata and raw API payload."""
        payload = self._resolve_gog_payload(meta_id, hints=hints, cached_raw=cached_raw)
        if not payload:
            return None

        parsed = clean_metadata_fields(
            self._parse_metadata(
                payload.get("product_data") or {},
                game_data=payload.get("game_data") or None,
                catalog_data=payload.get("catalog_data") or None,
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
        """Return slot-mapped GOG image URLs."""
        payload = self._resolve_gog_payload(meta_id, hints=hints, cached_raw=cached_raw)
        if not payload:
            return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}

        raw_images = self._collect_images(
            payload.get("product_data") or None,
            game_data=payload.get("game_data") or None,
            catalog_data=payload.get("catalog_data") or None,
        )
        return {
            "image_urls": self.build_slot_image_urls(raw_images),
            "video_urls": {},
            "manual_urls": [],
            "music_urls": [],
            "raw": payload,
        }

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search GOG Catalog API and return ranked MetaSearchResult entries."""
        clean_query = str(query or "").strip()
        if not clean_query:
            return []
        try:
            self._ensure_authorized()
            params = {
                "limit": int(kwargs.get("limit", 15)),
                "locale": self.default_locale,
                "order": "desc:score",
                "productType": "in:game,pack",
                "query": f"like:{clean_query}",
            }
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(self.gog_api_catalog, params=params, timeout=15)
            response.raise_for_status()
            products = response.json().get("products", [])
        except Exception as e:
            logger.warning(f"GOG catalog search failed for '{clean_query}': {e}")
            return []

        results: list[dict[str, Any]] = []
        for product in products:
            if not isinstance(product, dict):
                continue
            pid = str(product.get("id") or "").strip()
            title = str(product.get("title") or "").strip()
            if not pid or not title:
                continue
            release_date = str(product.get("releaseDate") or "").strip()
            devs = product.get("developers") or []
            developer = (
                ";".join(str(d).strip() for d in devs if str(d).strip()) if isinstance(devs, list) else str(devs)
            )
            cover = str(product.get("coverVertical") or product.get("coverHorizontal") or "").strip()
            results.append(
                {
                    "meta_source": self.meta_source,
                    "meta_id": pid,
                    "title": title,
                    "release_year": release_date[:4] if len(release_date) >= 4 else "",
                    "developer": developer,
                    "cover_url": self._resolve_url(cover) or "",
                    "score": round(compute_title_similarity(clean_query, title), 4),
                    "raw": product,
                }
            )
        results.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        return results

    def _parse_metadata(
        self,
        product_data: dict[str, Any],
        game_data: dict[str, Any] | None = None,
        catalog_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract standardized metadata fields from raw GOG API payloads."""

        def extract_names(source: dict[str, Any] | None, key: str) -> list[str]:
            if not isinstance(source, dict):
                return []
            items = source.get(key)
            if not isinstance(items, list):
                return []
            names: list[str] = []
            for item in items:
                if isinstance(item, dict) and item.get("name"):
                    names.append(str(item["name"]))
                elif isinstance(item, str) and item.strip():
                    names.append(item.strip())
            return names

        embedded_prod = game_data.get("_embedded", {}).get("product", {}) if isinstance(game_data, dict) else {}
        title = (
            embedded_prod.get("title")
            or (game_data.get("title") if isinstance(game_data, dict) else None)
            or product_data.get("title")
            or (catalog_data.get("title") if isinstance(catalog_data, dict) else None)
            or ""
        )
        release_date = (
            embedded_prod.get("globalReleaseDate") if isinstance(game_data, dict) else None
        ) or product_data.get("release_date", "")

        def coerce_description(val: Any) -> str:
            if isinstance(val, dict):
                return str(val.get("full") or val.get("lead") or val.get("overview") or "").strip()
            if isinstance(val, str):
                return val.strip()
            return ""

        raw_desc = ""
        for candidate in (
            game_data.get("description") if isinstance(game_data, dict) else None,
            game_data.get("overview") if isinstance(game_data, dict) else None,
            embedded_prod.get("description") if isinstance(embedded_prod, dict) else None,
            product_data.get("description") if isinstance(product_data, dict) else None,
            catalog_data.get("description") if isinstance(catalog_data, dict) else None,
        ):
            raw_desc = coerce_description(candidate)
            if raw_desc:
                break

        dev_data = (
            embedded_prod.get("developers")
            or (game_data.get("_embedded", {}).get("developers") if isinstance(game_data, dict) else None)
            or (catalog_data.get("developers") if isinstance(catalog_data, dict) else None)
        )
        devs: list[str] = []
        if isinstance(dev_data, list):
            devs = [str(d.get("name") if isinstance(d, dict) else d).strip() for d in dev_data if d]
        elif isinstance(dev_data, str) and dev_data.strip():
            devs = [dev_data.strip()]

        pub_data = (
            embedded_prod.get("publisher")
            or (game_data.get("_embedded", {}).get("publisher") if isinstance(game_data, dict) else None)
            or (catalog_data.get("publishers") if isinstance(catalog_data, dict) else None)
        )
        pubs: list[str] = []
        if isinstance(pub_data, dict):
            if pub_data.get("name"):
                pubs = [str(pub_data["name"]).strip()]
        elif isinstance(pub_data, list):
            pubs = [str(p.get("name") if isinstance(p, dict) else p).strip() for p in pub_data if p]
        elif isinstance(pub_data, str) and pub_data.strip():
            pubs = [pub_data.strip()]

        genres = extract_names(catalog_data, "genres") or extract_names(product_data, "genres")
        raw_features = extract_names(catalog_data, "features")
        tags = extract_names(catalog_data, "tags")

        age_ratings: list[str] = []
        if isinstance(catalog_data, dict):
            age_limit = catalog_data.get("ageLimit")
            if isinstance(age_limit, int) and age_limit > 0:
                age_ratings.append(f"PEGI {age_limit}" if age_limit in (3, 7, 12, 16, 18) else f"{age_limit}+")

        links_raw: dict[str, str] = {}
        store_link = ""
        if isinstance(catalog_data, dict):
            store_link = str(catalog_data.get("storeLink") or "").strip()
        if not store_link and isinstance(product_data.get("links"), dict):
            store_link = str(product_data["links"].get("product_card") or "").strip()
        if store_link:
            if store_link.startswith("/"):
                store_link = f"https://www.gog.com{store_link}"
            links_raw["gog"] = store_link

        result: dict[str, Any] = {
            "title": str(title).strip(),
            "release_date": str(release_date or "").strip(),
            "description": sanitize_text(str(raw_desc or "")),
            "developers": normalize_str_list(devs),
            "publishers": normalize_str_list(pubs),
            "genres": normalize_str_list(genres),
            "play_modes": normalize_play_modes(raw_features),
            "features": extract_features(raw_features),
            "tags": normalize_str_list(tags),
            "age_ratings": normalize_str_list(age_ratings),
            "links": normalize_web_links(links_raw),
        }
        reviews_rating = catalog_data.get("reviewsRating") if isinstance(catalog_data, dict) else None
        if isinstance(reviews_rating, int | float) and reviews_rating > 0:
            score = normalize_score(float(reviews_rating) * 2.0)
            if score is not None:
                result["community_score"] = score
        return result

    def _get_product_data(self, gog_id: str) -> dict[str, Any] | None:
        """Fetch data from GOG Product API."""
        try:
            self._ensure_authorized()
            url = self.gog_api_product.replace("{id}", str(gog_id))
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(url, params={"locale": self.default_locale}, timeout=15)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.warning(f"Failed to get GOG product data for {gog_id}: {e}")
            return None

    def _get_game_data(self, gog_id: str) -> dict[str, Any] | None:
        """Fetch data from GOG v2 Game API."""
        try:
            self._ensure_authorized()
            url = self.gog_api_game.replace("{id}", str(gog_id))
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(url, params={"locale": self.default_locale}, timeout=15)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.warning(f"Failed to get GOG v2 game data for {gog_id}: {e}")
            return None

    def _get_catalog_data(self, title: str, gog_id: str) -> dict[str, Any] | None:
        """Fetch matching GOG catalog item for extra genres, features, and artwork."""
        if not title:
            return None
        try:
            self._ensure_authorized()
            params = {
                "limit": 20,
                "locale": self.default_locale,
                "order": "desc:score",
                "productType": "in:game,pack",
                "query": f"like:{title}",
            }
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(self.gog_api_catalog, params=params, timeout=15)
            response.raise_for_status()
            for p in response.json().get("products", []):
                if str(p.get("id")) == str(gog_id):
                    return p
        except Exception as e:
            logger.debug(f"Failed to get GOG catalog data for {title}: {e}")
        return None

    def _get_store_page_html(self, url: str | None) -> str | None:
        """Fetch GOG store page HTML for fallback asset scraping."""
        if not url:
            return None
        try:
            self._ensure_authorized()
            response = self.session.get(url, timeout=15)
            if response.status_code == 404 or url not in response.url:
                return None
            response.raise_for_status()
            return response.text
        except Exception as e:
            logger.debug(f"Failed to fetch GOG store page HTML: {e}")
            return None

    def _collect_images(
        self,
        product_data: dict[str, Any] | None,
        game_data: dict[str, Any] | None = None,
        catalog_data: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """Collect named GOG asset URLs across Product, Game v2, Catalog, and store HTML."""
        images: dict[str, str] = {}
        images.update(self._get_images_from_product_data(product_data))

        game_images = self._get_images_from_game_data(game_data)
        if game_images:
            images.update(game_images)

        catalog_images: dict[str, str] = {}
        if not game_images and catalog_data:
            catalog_images = self._get_images_from_catalog_data(catalog_data)
            images.update(catalog_images)

        if (
            not game_images
            and not catalog_images
            and game_data
            and (url := game_data.get("_links", {}).get("store", {}).get("href"))
            and (store_html := self._get_store_page_html(url))
        ):
            images.update(self._get_images_from_store_html(store_html))

        return images

    def _get_images_from_product_data(self, product_data: dict[str, Any] | None) -> dict[str, str]:
        """Extract images from GOG Product API data."""
        images: dict[str, str] = {}
        if not product_data:
            return images
        exclude = {"sidebarIcon", "sidebarIcon2x", "menuNotificationAv", "menuNotificationAv2"}
        for key, val in product_data.get("images", {}).items():
            if (url := self._resolve_url(val)) and key not in exclude:
                images[f"product_{key}{get_url_ext(url) or '.jpg'}"] = url

        for i, shot in enumerate(product_data.get("screenshots", [])):
            for img in shot.get("formatted_images", []):
                if img.get("formatter_name") == "ggvgl_2x" and (url := img.get("image_url")):
                    images[f"product_screenshot_{i}{get_url_ext(url) or '.jpg'}"] = url
        return images

    def _get_images_from_game_data(self, game_data: dict[str, Any] | None) -> dict[str, str]:
        """Extract images from GOG v2 Game API data."""
        images: dict[str, str] = {}
        if not game_data:
            return images
        links = game_data.get("_links", {})
        link_slots = (
            ("game_icon", links.get("icon", {}).get("href")),
            ("game_icon_square", links.get("iconSquare", {}).get("href")),
            ("game_logo", links.get("logo", {}).get("href")),
            ("game_cover_vertical", links.get("boxArtImage", {}).get("href")),
            ("game_hero", links.get("backgroundImage", {}).get("href")),
            ("game_hero_galaxy", links.get("galaxyBackgroundImage", {}).get("href")),
        )
        for prefix, url in link_slots:
            if url:
                images[f"{prefix}{get_url_ext(url) or '.jpg'}"] = url

        embedded = game_data.get("_embedded", {})
        if url := embedded.get("product", {}).get("_links", {}).get("image", {}).get("href"):
            clean = url.replace("_{formatter}", "")
            images[f"game_cover_horizontal{get_url_ext(clean) or '.jpg'}"] = clean

        for i, shot in enumerate(embedded.get("screenshots", [])):
            if url := shot.get("_links", {}).get("self", {}).get("href"):
                clean = url.replace("_{formatter}", "")
                images[f"game_screenshot_{i}{get_url_ext(clean) or '.jpg'}"] = clean
        return images

    def _get_images_from_catalog_data(self, catalog_data: dict[str, Any] | None) -> dict[str, str]:
        """Extract images from GOG Catalog API item."""
        images: dict[str, str] = {}
        if not catalog_data:
            return images
        fields = (
            ("catalog_logo", catalog_data.get("logo")),
            ("catalog_cover_vertical", catalog_data.get("coverVertical")),
            ("catalog_cover_horizontal", catalog_data.get("coverHorizontal")),
            ("catalog_hero_galaxy", catalog_data.get("galaxyBackgroundImage")),
        )
        for prefix, raw_url in fields:
            if url := self._resolve_url(raw_url):
                images[f"{prefix}{get_url_ext(url) or '.jpg'}"] = url
        for i, raw_url in enumerate(catalog_data.get("screenshots", [])):
            if url := self._resolve_url(str(raw_url).replace("_{formatter}", "")):
                images[f"catalog_screenshot_{i}{get_url_ext(url) or '.jpg'}"] = url
        return images

    def _get_images_from_store_html(self, html: str | None) -> dict[str, str]:
        """Scrape fallback images from GOG store page HTML."""
        images: dict[str, str] = {}
        if not html:
            return images

        def find_val(pattern: str) -> str | None:
            if m := re.search(pattern, html, re.IGNORECASE | re.DOTALL):
                return m.group(1)
            return None

        def process_url(url: str | None, key_prefix: str) -> None:
            if not url:
                return
            url = re.sub(r"(_bg_crop_\d+x\d+)|(_bg_crop_\d+x\d+_2x)", "", url.replace(r"\/", "/"))
            if not re.search(r"\.(jpg|jpeg|png|webp|gif|ico)$", url, re.IGNORECASE):
                url += ".jpg"
            resolved = self._resolve_url(url)
            if resolved:
                images[f"{key_prefix}{get_url_ext(resolved) or '.jpg'}"] = resolved

        if (val := find_val(r"\"logo\"\s*:\s*\"([^\"]+)\"")) or (
            val := find_val(r"productcard-player__logo.+?src=[\"']([^\"']+)[\"']")
        ):
            process_url(val, "store_logo")
        if val := find_val(r"<meta property=\"thumbnail\" content=\"([^\"]+)\""):
            process_url(val, "store_cover")
        if val := find_val(r"\"galaxyBackgroundImage\"\s*:\s*\"([^\"]+)\""):
            process_url(val, "store_hero_galaxy")

        if json_str := find_val(r"\"screenshots\"\s*:\s*(\[[^\]]+\])"):
            try:
                shots = json.loads(json_str.replace(r"\/", "/"))
                for i, shot in enumerate(shots):
                    if url := shot.get("imageUrl") or shot.get("url"):
                        process_url(url, f"store_screenshot_{i}")
            except Exception as e:
                logger.debug(f"Failed to parse GOG store screenshots: {e}")

        return images

    def _resolve_url(self, url: str | None) -> str | None:
        """Normalize protocol-relative or partial GOG image paths to full HTTPS URLs."""
        if not url:
            return None
        val = str(url).strip()
        if not val:
            return None
        if val.startswith("//"):
            return f"https:{val}"
        if not val.startswith("http"):
            return f"{self.gog_image_base}{val.lstrip('/')}"
        return val
