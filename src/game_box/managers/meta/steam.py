import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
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
from game_box.core.utils import run_command, sanitize_text
from game_box.sources.steam.helpers import parse_vdf_text

_STEAM_RATING_BOARDS: dict[str, str] = {
    "esrb": "ESRB",
    "pegi": "PEGI",
    "usk": "USK",
    "cero": "CERO",
    "acb": "ACB",
    "oflc": "ACB",
    "nzoflc": "ACB",
    "grac": "GRAC",
    "dejus": "CLASS_IND",
}

CLIENTICON_REGEX = re.compile(r'^\s*"clienticon"\s+"([^"]+)"\s*$', re.MULTILINE)
COMMUNITY_ICON_REGEX = re.compile(r'^\s*"community_icon"\s+"([^"]+)"\s*$', re.MULTILINE)
GAME_NAME_REGEX = re.compile(r'^\s*"name"\s+"([^"]+)"\s*$', re.MULTILINE)

logger = logging.getLogger(__name__)


class SteamMetaManager(BaseMetaManager):
    """Pure Steam Store API, IStoreBrowseService, SteamCMD, and Store Search provider."""

    META_SOURCE: ClassVar[str] = "steam"
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = True

    STEAM_STORE_API: ClassVar[str] = "https://store.steampowered.com/api/appdetails"
    STEAM_SEARCH_API: ClassVar[str] = "https://store.steampowered.com/api/storesearch/"
    STEAM_BROWSE_API: ClassVar[str] = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1"
    STEAM_ASSET_BASE: ClassVar[str] = "https://shared.fastly.steamstatic.com/store_item_assets"
    STEAM_CDN_DOMAINS: ClassVar[list[str]] = [
        "https://shared.fastly.steamstatic.com",
        "https://shared.cloudflare.steamstatic.com",
        "https://shared.akamai.steamstatic.com",
        "https://cdn.akamai.steamstatic.com",
    ]
    STEAM_CDN_ICON_URL: ClassVar[str] = (
        "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{app_id}/{icon_hash}.ico"
    )
    STEAM_CDN_APP_URL: ClassVar[str] = "https://cdn.akamai.steamstatic.com/steam/apps/{app_id}/{filename}"
    API_REQUEST_DELAY: ClassVar[float] = 0.5

    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {
        "icon": ["cdn_icon", "cdn_community_icon", "product_icon"],
        "logo": ["cdn_logo_2x", "cdn_logo"],
        "cover": ["cdn_cover_2x", "cdn_cover", "product_header"],
        "hero": ["cdn_hero_2x", "cdn_hero", "product_background"],
        "background": [
            "product_background_raw",
            "product_background",
            "store_page_background",
            "cdn_hero_2x",
            "cdn_hero",
            "product_screenshot_1",
        ],
    }

    def __init__(
        self,
        meta_config: MetaConfig | None = None,
        *,
        steamcmd_path: Path | str | None = None,
    ) -> None:
        super().__init__(meta_config)
        configured_cmd = steamcmd_path if steamcmd_path is not None else self.meta_config.get("steamcmd_path")
        self.steamcmd_path: Path | None = Path(configured_cmd) if configured_cmd else None
        self.steam_store_api = self.STEAM_STORE_API
        self.steam_search_api = self.STEAM_SEARCH_API
        self.steam_browse_api = self.STEAM_BROWSE_API
        self.steam_cdn_icon_url = self.STEAM_CDN_ICON_URL
        self.steam_cdn_app_url = self.STEAM_CDN_APP_URL
        self.country: str = str(self.meta_config.get("country", "US") or "US").strip()
        self.language: str = str(self.meta_config.get("language", "english") or "english").strip()
        self.api_request_delay = self.API_REQUEST_DELAY

    def _resolve_steam_payload(
        self,
        meta_id: str,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve Steam product_data, cmd_info, and store_assets from cache or live endpoints."""
        clean_id = str(meta_id or "").strip()
        if not clean_id:
            return None

        if isinstance(cached_raw, dict) and cached_raw:
            if any(k in cached_raw for k in ("product_data", "cmd_info", "store_assets")):
                return cached_raw
            if any(k in cached_raw for k in ("steam_appid", "name", "detailed_description")):
                return {"product_data": cached_raw, "cmd_info": {}, "store_assets": {}}

        product_data = self._get_product_data(clean_id)
        cmd_info = self._get_steamcmd_info(clean_id)
        store_assets = self._get_store_assets(clean_id)

        if not product_data and not cmd_info.get("name") and not store_assets:
            return None

        return {
            "product_data": product_data or {},
            "cmd_info": cmd_info,
            "store_assets": store_assets,
        }

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized Steam Store metadata and raw payload."""
        payload = self._resolve_steam_payload(meta_id, cached_raw=cached_raw)
        if not payload:
            return None

        product_data = payload.get("product_data") or None
        cmd_info = payload.get("cmd_info") or {}
        clean_id = str(meta_id).strip()
        parsed = self._parse_metadata(product_data, app_id=clean_id)
        if not parsed.get("title") and cmd_info.get("name"):
            parsed["title"] = str(cmd_info["name"]).strip()

        return {
            "meta_source": self.meta_source,
            "meta_id": clean_id,
            "metadata": clean_metadata_fields(parsed),
            "raw": payload,
        }

    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return slot-mapped Valve CDN, SteamCMD hashed, and Store API media URLs."""
        payload = self._resolve_steam_payload(meta_id, cached_raw=cached_raw)
        if not payload:
            return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}

        raw_images = self._collect_images(
            str(meta_id).strip(),
            payload.get("product_data") or {},
            cmd_info=payload.get("cmd_info") or None,
            store_assets=payload.get("store_assets") or None,
        )
        return {
            "image_urls": self.build_slot_image_urls(raw_images),
            "video_urls": {},
            "manual_urls": [],
            "music_urls": [],
            "raw": payload,
        }

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search Steam Storefront storesearch API and return ranked MetaSearchResult candidates."""
        clean_query = str(query or "").strip()
        if not clean_query:
            return []
        try:
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(
                self.steam_search_api,
                params={"term": clean_query, "l": "english", "cc": "US"},
                timeout=15,
            )
            if response.status_code != 200:
                return []
            items = response.json().get("items", [])
        except Exception as e:
            logger.warning(f"Steam store search failed for '{clean_query}': {e}")
            return []

        results: list[dict[str, Any]] = []
        limit = int(kwargs.get("limit", 15))
        for item in items[:limit]:
            if not isinstance(item, dict):
                continue
            app_id = item.get("id")
            title = str(item.get("name") or "").strip()
            if not app_id or not title:
                continue
            results.append(
                {
                    "meta_source": self.meta_source,
                    "meta_id": str(app_id),
                    "title": title,
                    "release_year": "",
                    "developer": "",
                    "cover_url": str(item.get("tiny_image") or ""),
                    "score": round(compute_title_similarity(clean_query, title), 4),
                    "raw": item,
                }
            )
        results.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        return results

    @staticmethod
    def _extract_age_ratings(product_data: dict[str, Any]) -> list[str]:
        """Extract formatted regional age ratings from Steam ratings dict or required_age."""
        ratings_out: list[str] = []
        raw_ratings = product_data.get("ratings")
        if isinstance(raw_ratings, dict):
            for board, info in raw_ratings.items():
                board_label = _STEAM_RATING_BOARDS.get(str(board or "").strip().lower())
                if not board_label or not isinstance(info, dict):
                    continue
                val = str(info.get("rating") or "").strip().upper()
                if not val or val in ("NONE", "N/A", "RP"):
                    continue
                if board_label == "ESRB" and val == "E10":
                    val = "E10+"
                ratings_out.append(f"{board_label} {val}")
        if not ratings_out:
            req_age = product_data.get("required_age")
            if isinstance(req_age, str) and req_age.strip().isdigit():
                req_age = int(req_age.strip())
            if isinstance(req_age, int) and req_age > 0:
                ratings_out.append(f"{req_age}+")
        return normalize_str_list(ratings_out)

    def _parse_metadata(self, product_data: dict[str, Any] | None, *, app_id: str = "") -> dict[str, Any]:
        """Extract normalized metadata fields from raw Steam appdetails response."""
        resolved_app_id = str((product_data or {}).get("steam_appid") or app_id or "").strip()
        metadata: dict[str, Any] = {
            "title": "",
            "release_date": "",
            "description": "",
            "developers": [],
            "publishers": [],
            "genres": [],
            "play_modes": [],
            "features": [],
            "age_ratings": [],
            "video_url": "",
            "links": normalize_web_links(
                {"steam": f"https://store.steampowered.com/app/{resolved_app_id}"} if resolved_app_id else {}
            ),
        }
        if not product_data:
            return metadata

        metadata["title"] = str(product_data.get("name") or "").strip()

        raw_date = (product_data.get("release_date") or {}).get("date")
        if raw_date:
            for fmt in ("%d %b, %Y", "%b %d, %Y", "%Y-%m-%d"):
                try:
                    metadata["release_date"] = datetime.strptime(raw_date, fmt).isoformat()
                    break
                except ValueError:
                    continue
            else:
                metadata["release_date"] = str(raw_date).strip()

        if devs := product_data.get("developers"):
            metadata["developers"] = normalize_str_list(devs)
        if pubs := product_data.get("publishers"):
            metadata["publishers"] = normalize_str_list(pubs)

        if genres_raw := product_data.get("genres"):
            genres = [str(g.get("description") or "").strip() for g in genres_raw if isinstance(g, dict)]
            metadata["genres"] = normalize_str_list(genres)

        cat_descs = [
            str(cat.get("description") or "") for cat in (product_data.get("categories") or []) if isinstance(cat, dict)
        ]
        metadata["play_modes"] = normalize_play_modes(cat_descs)
        metadata["features"] = extract_features(cat_descs)
        metadata["age_ratings"] = self._extract_age_ratings(product_data)

        mc_score = (
            (product_data.get("metacritic") or {}).get("score")
            if isinstance(product_data.get("metacritic"), dict)
            else None
        )
        if isinstance(mc_score, int | float) and mc_score > 0:
            score = normalize_score(mc_score)
            if score is not None:
                metadata["critic_score"] = score

        links = dict(metadata["links"])
        if website := str(product_data.get("website") or "").strip():
            links["official_website"] = website
        metadata["links"] = normalize_web_links(links)

        for movie in product_data.get("movies") or []:
            if not isinstance(movie, dict):
                continue
            for fmt_key in ("mp4", "webm"):
                urls = movie.get(fmt_key) or {}
                if isinstance(urls, dict) and (vid := urls.get("max") or urls.get("480")):
                    metadata["video_url"] = str(vid)
                    break
            if metadata["video_url"]:
                break

        metadata["description"] = sanitize_text(str(product_data.get("detailed_description") or ""))
        return metadata

    def _get_product_data(self, app_id: str) -> dict[str, Any] | None:
        """Fetch Steam Store appdetails payload."""
        try:
            if self.api_request_delay > 0:
                time.sleep(self.api_request_delay)
            response = self.session.get(self.steam_store_api, params={"appids": app_id}, timeout=15)
            if response.status_code == 200:
                data = response.json()
                app_key = str(app_id)
                if app_key in data and data[app_key].get("success"):
                    return data[app_key].get("data")
            else:
                logger.warning(f"Steam Store appdetails returned HTTP {response.status_code} for {app_id}")
        except Exception as e:
            logger.warning(f"Steam Store appdetails fetch failed for {app_id}: {e}")
        return None

    def _get_store_assets(self, app_id: str) -> dict[str, str]:
        """Fetch canonical asset hashes from Valve's IStoreBrowseService."""
        try:
            app_id_int = int(app_id)
        except (ValueError, TypeError):
            return {}

        input_payload = json.dumps(
            {
                "ids": [{"appid": app_id_int}],
                "context": {"language": self.language, "country_code": self.country},
                "data_request": {"include_assets": True, "include_release": True, "include_screenshots": True},
            }
        )
        try:
            response = self.session.get(self.steam_browse_api, params={"input_json": input_payload}, timeout=15)
            if response.status_code != 200:
                logger.warning(f"IStoreBrowseService returned HTTP {response.status_code} for {app_id}")
                return {}
            items = response.json().get("response", {}).get("store_items", [])
            if not items:
                return {}
            assets_block = items[0].get("assets", {})
            url_format = assets_block.get("asset_url_format", "")
            if not url_format:
                return {}

            resolved: dict[str, str] = {}
            for key, val in assets_block.items():
                if key in ("asset_url_format", "last_modified") or not isinstance(val, str) or not val:
                    continue
                if key == "community_icon":
                    resolved["community_icon"] = (
                        f"https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{app_id}/{val}.jpg"
                    )
                elif key == "page_background_path":
                    resolved["store_page_background"] = (
                        f"https://store.akamai.steamstatic.com/images/storepagebackground/{val}"
                    )
                else:
                    path = url_format.replace("${FILENAME}", val)
                    resolved[key] = f"{self.STEAM_ASSET_BASE}/{path}"
            return resolved
        except Exception as e:
            logger.warning(f"IStoreBrowseService fetch failed for {app_id}: {e}")
            return {}

    def _get_steamcmd_info(self, app_id: str) -> dict[str, Any]:
        """Invoke SteamCMD anonymously when configured to retrieve appinfo asset hashes."""
        empty_info: dict[str, Any] = {"name": "", "icon_hash": "", "community_icon_hash": "", "assets": {}}
        if not self.steamcmd_path:
            return empty_info

        cmd = [str(self.steamcmd_path), "+login", "anonymous", "+app_info_print", str(app_id), "+quit"]
        try:
            result = run_command(cmd, capture_output=True, timeout=30)
            return self._parse_steamcmd_appinfo(app_id, result.get("stdout") or "")
        except Exception as e:
            logger.warning(f"SteamCMD info fetch failed for {app_id}: {e}")
            return empty_info

    def _parse_steamcmd_appinfo(self, app_id: str, output: str) -> dict[str, Any]:
        """Parse SteamCMD app_info_print VDF output into icon hashes and library asset paths."""
        empty_info: dict[str, Any] = {"name": "", "icon_hash": "", "community_icon_hash": "", "assets": {}}
        if not output:
            return empty_info

        name = ""
        icon_hash = ""
        community_icon_hash = ""
        assets: dict[str, str] = {}

        try:
            parsed = parse_vdf_text(output)
            app_key = str(app_id)
            app_data = parsed.get(app_key) or parsed.get("appinfo", {}).get(app_key) or parsed
            common = app_data.get("common", {}) if isinstance(app_data, dict) else {}
            if isinstance(common, dict):
                name = str(common.get("name", ""))
                icon_hash = str(common.get("clienticon", ""))
                community_icon_hash = str(common.get("community_icon", ""))

                lib_assets = common.get("library_assets_full") or common.get("library_assets")
                if not lib_assets and isinstance(app_data.get("extended"), dict):
                    lib_assets = app_data["extended"].get("library_assets_full")

                if isinstance(lib_assets, dict):
                    for asset_key, asset_val in lib_assets.items():
                        if not isinstance(asset_val, dict):
                            continue
                        for img_key in ("image2x", "image"):
                            raw_val = asset_val.get(img_key)
                            suffix = "_2x" if img_key == "image2x" else ""
                            if isinstance(raw_val, dict):
                                chosen = raw_val.get("english") or next(iter(raw_val.values()), None)
                                if chosen:
                                    assets[f"{asset_key}{suffix}"] = str(chosen)
                            elif isinstance(raw_val, str) and raw_val:
                                assets[f"{asset_key}{suffix}"] = raw_val
        except Exception as e:
            logger.debug(f"VDF parsing of SteamCMD output failed: {e}")

        if not name and (m := GAME_NAME_REGEX.search(output)):
            name = m.group(1)
        if not icon_hash and (m := CLIENTICON_REGEX.search(output)):
            icon_hash = m.group(1)
        if not community_icon_hash and (m := COMMUNITY_ICON_REGEX.search(output)):
            community_icon_hash = m.group(1)

        return {
            "name": name,
            "icon_hash": icon_hash,
            "community_icon_hash": community_icon_hash,
            "assets": assets,
        }

    def _collect_images(
        self,
        app_id: str,
        product_data: dict[str, Any],
        cmd_info: dict[str, Any] | None = None,
        store_assets: dict[str, str] | None = None,
    ) -> dict[str, list[str]]:
        """Collect ordered Valve CDN, SteamCMD hashed, and Store API asset URLs per asset prefix."""
        images: dict[str, list[str]] = {}
        cmd_assets = dict(cmd_info.get("assets", {})) if cmd_info else {}
        store_assets = store_assets or {}
        cdn_app_template = self.steam_cdn_app_url.replace("{app_id}", str(app_id))

        if cmd_info and (icon_h := cmd_info.get("icon_hash")):
            cdn_icon_url = self.steam_cdn_icon_url.replace("{app_id}", str(app_id)).replace("{icon_hash}", str(icon_h))
            images["cdn_icon.ico"] = [
                cdn_icon_url,
                f"https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{app_id}/{icon_h}.ico",
            ]

        comm_urls: list[str] = []
        if cmd_info and (comm_h := cmd_info.get("community_icon_hash")):
            comm_urls.extend(
                [
                    f"https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{app_id}/{comm_h}.jpg",
                    f"https://cdn.akamai.steamstatic.com/steamcommunity/public/images/apps/{app_id}/{comm_h}.jpg",
                ]
            )
        if store_comm := store_assets.get("community_icon"):
            comm_urls.append(store_comm)
        if comm_urls:
            images["cdn_community_icon.jpg"] = comm_urls

        logo_2x_urls: list[str] = []
        if logo_hash_2x := cmd_assets.get("library_logo_2x"):
            logo_2x_urls.extend(
                f"{d}/store_item_assets/steam/apps/{app_id}/{logo_hash_2x}" for d in self.STEAM_CDN_DOMAINS
            )
        logo_2x_urls.append(cdn_app_template.replace("{filename}", "logo_2x.png"))
        images["cdn_logo_2x.png"] = logo_2x_urls

        logo_urls: list[str] = []
        if logo_hash := cmd_assets.get("library_logo"):
            logo_urls.extend(f"{d}/store_item_assets/steam/apps/{app_id}/{logo_hash}" for d in self.STEAM_CDN_DOMAINS)
        if store_logo := store_assets.get("library_logo"):
            logo_urls.append(store_logo)
        logo_urls.append(cdn_app_template.replace("{filename}", "logo.png"))
        images["cdn_logo.png"] = logo_urls

        cover_2x_urls: list[str] = []
        if capsule_hash_2x := cmd_assets.get("library_capsule_2x"):
            cover_2x_urls.extend(
                f"{d}/store_item_assets/steam/apps/{app_id}/{capsule_hash_2x}" for d in self.STEAM_CDN_DOMAINS
            )
        cover_2x_urls.append(cdn_app_template.replace("{filename}", "library_600x900_2x.jpg"))
        images["cdn_cover_2x.jpg"] = cover_2x_urls

        cover_urls: list[str] = []
        if capsule_hash := cmd_assets.get("library_capsule"):
            cover_urls.extend(
                f"{d}/store_item_assets/steam/apps/{app_id}/{capsule_hash}" for d in self.STEAM_CDN_DOMAINS
            )
        if store_capsule := store_assets.get("library_capsule"):
            cover_urls.append(store_capsule)
        if store_main := store_assets.get("main_capsule"):
            cover_urls.append(store_main)
        cover_urls.append(cdn_app_template.replace("{filename}", "library_600x900.jpg"))
        images["cdn_cover.jpg"] = cover_urls

        hero_2x_urls: list[str] = []
        if hero_hash_2x := cmd_assets.get("library_hero_2x"):
            hero_2x_urls.extend(
                f"{d}/store_item_assets/steam/apps/{app_id}/{hero_hash_2x}" for d in self.STEAM_CDN_DOMAINS
            )
        hero_2x_urls.append(cdn_app_template.replace("{filename}", "library_hero_2x.jpg"))
        images["cdn_hero_2x.jpg"] = hero_2x_urls

        hero_urls: list[str] = []
        if hero_hash := cmd_assets.get("library_hero"):
            hero_urls.extend(f"{d}/store_item_assets/steam/apps/{app_id}/{hero_hash}" for d in self.STEAM_CDN_DOMAINS)
        if store_hero := store_assets.get("library_hero"):
            hero_urls.append(store_hero)
        hero_urls.append(cdn_app_template.replace("{filename}", "library_hero.jpg"))
        images["cdn_hero.jpg"] = hero_urls

        if bg_raw := product_data.get("background_raw"):
            images["product_background_raw.jpg"] = [str(bg_raw)]
        if bg := product_data.get("background"):
            images["product_background.jpg"] = [str(bg)]
        if page_bg := store_assets.get("store_page_background"):
            images["store_page_background.jpg"] = [str(page_bg)]

        header_urls: list[str] = []
        if header_hash_2x := cmd_assets.get("library_header_2x"):
            header_urls.extend(
                f"{d}/store_item_assets/steam/apps/{app_id}/{header_hash_2x}" for d in self.STEAM_CDN_DOMAINS
            )
        if header_hash := cmd_assets.get("library_header"):
            header_urls.extend(
                f"{d}/store_item_assets/steam/apps/{app_id}/{header_hash}" for d in self.STEAM_CDN_DOMAINS
            )
        if store_header := store_assets.get("header"):
            header_urls.append(store_header)
        if prod_header := product_data.get("header_image"):
            header_urls.append(str(prod_header))
        header_urls.append(cdn_app_template.replace("{filename}", "header.jpg"))
        images["product_header.jpg"] = header_urls

        for i, screen in enumerate((product_data.get("screenshots") or [])[:3]):
            if path_full := (screen or {}).get("path_full"):
                images[f"product_screenshot_{i + 1}.jpg"] = [str(path_full)]

        return images
