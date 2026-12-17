import contextlib
import logging
import re
from datetime import UTC, datetime
from typing import Any, ClassVar

from game_box.core.auth.igdb_auth import IGDBAuth
from game_box.core.base.config import MetaConfig
from game_box.core.base.managers.meta_manager import (
    BaseMetaManager,
    clean_metadata_fields,
    extract_features,
    normalize_play_modes,
)
from game_box.core.base.models import normalize_score, normalize_str_list, normalize_web_links
from game_box.core.mixins.igdb_search import IGDBSearchMixin
from game_box.core.utils import get_url_ext, sanitize_text

logger = logging.getLogger(__name__)

_IGDB_WEBSITE_TYPE_MAP: dict[int, str] = {
    1: "official_website",
    2: "community_wiki",
    3: "wikipedia",
    4: "facebook",
    5: "twitter",
    6: "twitch",
    8: "instagram",
    9: "youtube",
    13: "steam",
    14: "subreddit",
    15: "itch",
    16: "epic",
    17: "gog",
    18: "discord",
    19: "bluesky",
}
_IGDB_AGE_ORG_MAP: dict[int, str] = {
    1: "ESRB",
    2: "PEGI",
    3: "CERO",
    4: "USK",
    5: "GRAC",
    6: "CLASS_IND",
    7: "ACB",
}
_IGDB_AGE_RATING_MAP: dict[int, str] = {
    1: "3",
    2: "7",
    3: "12",
    4: "16",
    5: "18",
    6: "RP",
    7: "EC",
    8: "E",
    9: "E10+",
    10: "T",
    11: "M",
    12: "AO",
    13: "A",
    14: "B",
    15: "C",
    16: "D",
    17: "Z",
    18: "0",
    19: "6",
    20: "12",
    21: "16",
    22: "18",
    23: "ALL",
    24: "12",
    25: "15",
    26: "18",
    27: "TESTING",
    28: "L",
    29: "10",
    30: "12",
    31: "14",
    32: "16",
    33: "18",
    34: "G",
    35: "PG",
    36: "M",
    37: "MA15+",
    38: "R18+",
    39: "RC",
}
_IGDB_RELEASE_TYPE_LABELS: dict[int, str] = {
    0: "Main Game",
    1: "DLC / Add-on",
    2: "Expansion",
    3: "Bundle",
    4: "Standalone Expansion",
    5: "Mod",
    6: "Episode",
    7: "Season",
    8: "Remake",
    9: "Remaster",
    10: "Expanded Game",
    11: "Port",
    12: "Fork",
    13: "Pack",
    14: "Update",
}


class IGDBMetaManager(BaseMetaManager, IGDBSearchMixin):
    """Pure Twitch/IGDB metadata, media, search, and external_games bridge provider."""

    META_SOURCE: ClassVar[str] = "igdb"
    SUPPORTS_METADATA: ClassVar[bool] = True
    SUPPORTS_MEDIA: ClassVar[bool] = True
    SUPPORTS_SEARCH: ClassVar[bool] = True

    IMAGE_PRIORITY_MAP: ClassVar[dict[str, list[str]]] = {
        "icon": ["game_cover_small"],
        "logo": ["game_artwork_1", "game_screenshot_1"],
        "cover": ["game_cover_big"],
        "hero": ["game_artwork_2", "game_artwork_1", "game_screenshot_1"],
        "background": ["game_screenshot_1", "game_screenshot_2", "game_screenshot_3"],
    }

    def __init__(self, meta_config: MetaConfig | None = None) -> None:
        super().__init__(meta_config)
        self.auth = IGDBAuth(
            client_id=str(self.meta_config.get("igdb_client_id") or ""),
            client_secret=str(self.meta_config.get("igdb_client_secret") or ""),
        )

    def is_configured(self) -> bool:
        """Return True only when enabled and IGDB client_id + client_secret are configured."""
        return bool(self.enabled and self.auth.client_id and self.auth.client_secret)

    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized metadata and raw IGDB payload for an IGDB game ID."""
        if isinstance(cached_raw, dict) and cached_raw:
            game_data = cached_raw
        else:
            details = self._get_igdb_details(meta_id)
            if not details or not isinstance(details, list):
                return None
            game_data = details[0]

        parsed = clean_metadata_fields(self._parse_metadata(game_data))
        return {
            "meta_source": self.meta_source,
            "meta_id": str(game_data.get("id") or meta_id).strip(),
            "metadata": parsed,
            "raw": game_data,
        }

    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return slot-mapped IGDB cover, screenshot, and artwork URLs."""
        if isinstance(cached_raw, dict) and cached_raw:
            game_data = cached_raw
        else:
            details = self._get_igdb_details(meta_id)
            if not details or not isinstance(details, list):
                return {"image_urls": {}, "video_urls": {}, "manual_urls": [], "music_urls": []}
            game_data = details[0]

        raw_images = self._collect_images(game_data)
        return {
            "image_urls": self.build_slot_image_urls(raw_images),
            "video_urls": {},
            "manual_urls": [],
            "music_urls": [],
            "raw": game_data,
        }

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search IGDB by title and return MetaSearchResult entries sorted by match quality."""
        clean_query = str(query or "").strip()
        if not clean_query or not self.is_configured():
            return []
        entries = self.search_igdb(clean_query)
        if not isinstance(entries, list):
            return []

        results: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            gid = entry.get("id")
            title = str(entry.get("name") or "").strip()
            if not gid or not title:
                continue

            release_year = ""
            ts = entry.get("first_release_date")
            if isinstance(ts, int):
                with contextlib.suppress(OSError, OverflowError, ValueError):
                    release_year = str(datetime.fromtimestamp(ts, tz=UTC).year)

            developers: list[str] = []
            for ic in entry.get("involved_companies") or []:
                if isinstance(ic, dict) and ic.get("developer"):
                    comp_name = str((ic.get("company") or {}).get("name") or "").strip()
                    if comp_name:
                        developers.append(comp_name)

            cover_raw = (entry.get("cover") or {}).get("url")
            cover_url = self._get_igdb_image_url(cover_raw, "t_cover_big") or ""
            score = float(entry.get("_similarity_score", 0.0))

            results.append(
                {
                    "meta_source": self.meta_source,
                    "meta_id": str(gid),
                    "title": title,
                    "release_year": release_year,
                    "developer": ";".join(dict.fromkeys(developers)),
                    "cover_url": cover_url,
                    "score": score,
                    "raw": entry,
                }
            )
        return results

    def resolve_links_batch(self, items: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
        """Resolve cross-store IDs via IGDB /external_games (Steam/GOG/Epic/Amazon <-> IGDB)."""
        if not items or not self.is_configured():
            return {}

        discovered: dict[str, dict[str, str]] = {}
        known_igdb: dict[str, str] = {}

        # Step 1: Resolve missing IGDB IDs from external store UIDs
        for provider in ("steam", "gog", "epic", "amazon"):
            need_rows: list[tuple[str, str]] = []
            for item in items:
                global_id = str(item.get("global_id") or "").strip()
                links = item.get("linked_ids") or {}
                if not global_id:
                    continue
                if links.get("igdb"):
                    known_igdb[global_id] = str(links["igdb"]).strip()
                    continue
                if gid_known := known_igdb.get(global_id):
                    known_igdb[global_id] = gid_known
                    continue
                uid = str(links.get(provider) or "").strip()
                if uid:
                    need_rows.append((global_id, uid))

            if not need_rows:
                continue
            uid_to_igdb = self.lookup_external_games_batch(provider, [uid for _, uid in need_rows])
            for global_id, uid in need_rows:
                match = uid_to_igdb.get(uid)
                if match and match[0]:
                    igdb_id = match[0]
                    known_igdb[global_id] = igdb_id
                    discovered.setdefault(global_id, {})["igdb"] = igdb_id

        # Step 2: Expand known IGDB IDs back out to needed external providers (steam, gog)
        igdb_to_globals: dict[str, list[tuple[str, dict[str, str], tuple[str, ...]]]] = {}
        needed_all: set[str] = set()
        for item in items:
            global_id = str(item.get("global_id") or "").strip()
            links = item.get("linked_ids") or {}
            if not global_id:
                continue
            igdb_id = str(links.get("igdb") or known_igdb.get(global_id) or "").strip()
            if not igdb_id:
                continue
            targets = tuple(
                str(p).strip().lower()
                for p in (item.get("needed_providers") or ("steam", "gog"))
                if str(p).strip().lower() in ("steam", "gog") and not links.get(str(p).strip().lower())
            )
            if targets:
                needed_all.update(targets)
                igdb_to_globals.setdefault(igdb_id, []).append((global_id, links, targets))

        if igdb_to_globals and needed_all:
            ext_map = self.lookup_providers_by_igdb_ids_batch(
                list(igdb_to_globals.keys()),
                target_providers=tuple(sorted(needed_all)),
            )
            for igdb_id, entries in igdb_to_globals.items():
                found_links = ext_map.get(igdb_id, {})
                if not found_links:
                    continue
                for global_id, existing_links, targets in entries:
                    for prov in targets:
                        if (val := found_links.get(prov)) and not existing_links.get(prov):
                            discovered.setdefault(global_id, {})[prov] = val

        return discovered

    def _get_igdb_details(self, meta_id: str | int) -> list[Any] | None:
        """Query IGDB /games endpoint by numeric game ID."""
        clean_id = str(meta_id or "").strip()
        if not clean_id.isdigit():
            logger.debug(f"Skipping non-numeric IGDB meta_id '{meta_id}'.")
            return None
        query = (
            "fields name, first_release_date, summary, game_type, category, "
            "involved_companies.company.name, involved_companies.developer, involved_companies.publisher, "
            "genres.name, themes.name, player_perspectives.name, keywords.name, "
            "game_modes.name, multiplayer_modes.offlinemax, multiplayer_modes.onlinemax, "
            "collections.name, franchises.name, "
            "age_ratings.organization.name, age_ratings.rating_category.rating, "
            "age_ratings.category, age_ratings.rating, "
            "aggregated_rating, rating, "
            "videos.video_id, websites.url, websites.type, websites.category, "
            f"cover.url, screenshots.url, artworks.url; where id = {clean_id};"
        )
        return self.igdb_request("games", query)

    @staticmethod
    def _extract_names_list(items: Any, *, limit: int | None = None) -> list[str]:
        """Extract clean 'name' strings from IGDB expanded object lists."""
        if not isinstance(items, list):
            return []
        collected: list[str] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            if name:
                collected.append(name)
                if limit is not None and len(collected) >= limit:
                    break
        return collected

    @staticmethod
    def _extract_age_ratings(raw_ratings: Any) -> list[str]:
        """Format expanded IGDB v4 age_ratings objects or legacy enum entries."""
        if not isinstance(raw_ratings, list):
            return []
        formatted: list[str] = []
        for item in raw_ratings:
            if not isinstance(item, dict):
                continue
            org_obj = item.get("organization")
            cat_obj = item.get("rating_category")
            org_name = str(org_obj.get("name") or "").strip() if isinstance(org_obj, dict) else ""
            rat_label = str(cat_obj.get("rating") or "").strip() if isinstance(cat_obj, dict) else ""

            if not org_name and isinstance(item.get("category"), int):
                org_name = _IGDB_AGE_ORG_MAP.get(item["category"], "")
            if not rat_label and isinstance(item.get("rating"), int):
                rat_label = _IGDB_AGE_RATING_MAP.get(item["rating"], "")

            if org_name and rat_label:
                if rat_label.upper().startswith(org_name.upper()):
                    formatted.append(rat_label)
                else:
                    formatted.append(f"{org_name} {rat_label}")
            elif rat_label:
                formatted.append(rat_label)
        return normalize_str_list(formatted)

    def _parse_metadata(self, game_data: dict[str, Any]) -> dict[str, Any]:
        """Standardize raw IGDB JSON fields into canonical GameBox metadata keys."""
        release_date = ""
        ts = game_data.get("first_release_date")
        if isinstance(ts, int):
            release_date = datetime.fromtimestamp(ts, tz=UTC).replace(tzinfo=None).isoformat()

        game_type = game_data.get("game_type") if game_data.get("game_type") is not None else game_data.get("category")
        release_type = _IGDB_RELEASE_TYPE_LABELS.get(game_type, "") if isinstance(game_type, int) else ""

        devs: list[str] = []
        pubs: list[str] = []
        for ic in game_data.get("involved_companies") or []:
            if not isinstance(ic, dict):
                continue
            company_name = str((ic.get("company") or {}).get("name") or "").strip()
            if not company_name:
                continue
            if ic.get("developer"):
                devs.append(company_name)
            if ic.get("publisher"):
                pubs.append(company_name)

        genres = self._extract_names_list(game_data.get("genres"))
        mode_names = self._extract_names_list(game_data.get("game_modes"))
        tags = normalize_str_list(
            self._extract_names_list(game_data.get("themes"))
            + self._extract_names_list(game_data.get("player_perspectives"))
            + self._extract_names_list(game_data.get("keywords"), limit=10)
        )

        max_players: int | None = None
        for mm in game_data.get("multiplayer_modes") or []:
            if not isinstance(mm, dict):
                continue
            for key in ("onlinemax", "offlinemax"):
                val = mm.get(key)
                if isinstance(val, int) and val > 0:
                    max_players = max(max_players or 0, val)

        series_items = self._extract_names_list(game_data.get("collections")) + self._extract_names_list(
            game_data.get("franchises")
        )

        video_url = ""
        for vid in game_data.get("videos") or []:
            if isinstance(vid, dict) and vid.get("video_id"):
                video_url = f"https://www.youtube.com/watch?v={vid['video_id']}"
                break

        raw_links: dict[str, str] = {}
        for site in game_data.get("websites") or []:
            if not isinstance(site, dict):
                continue
            url = str(site.get("url") or "").strip()
            if not url:
                continue
            site_type = site.get("type") if site.get("type") is not None else site.get("category")
            link_key = _IGDB_WEBSITE_TYPE_MAP.get(site_type, "") if isinstance(site_type, int) else ""
            if not link_key and "wikipedia.org" in url.lower():
                link_key = "wikipedia"
            if link_key:
                raw_links.setdefault(link_key, url)

        agg_rating = game_data.get("aggregated_rating")
        comm_rating = game_data.get("rating")
        critic_score = normalize_score(agg_rating) if isinstance(agg_rating, int | float) and agg_rating > 0 else None
        community_score = (
            normalize_score(comm_rating) if isinstance(comm_rating, int | float) and comm_rating > 0 else None
        )

        result: dict[str, Any] = {
            "title": str(game_data.get("name") or "").strip(),
            "release_date": release_date,
            "release_type": release_type,
            "developers": normalize_str_list(devs),
            "publishers": normalize_str_list(pubs),
            "genres": normalize_str_list(genres),
            "play_modes": normalize_play_modes(mode_names),
            "features": extract_features(mode_names),
            "tags": tags,
            "series": normalize_str_list(series_items),
            "age_ratings": self._extract_age_ratings(game_data.get("age_ratings")),
            "max_players": max_players,
            "video_url": video_url,
            "links": normalize_web_links(raw_links),
            "description": sanitize_text(str(game_data.get("summary") or "")),
        }
        if critic_score is not None:
            result["critic_score"] = critic_score
        if community_score is not None:
            result["community_score"] = community_score
        return result

    def _collect_images(self, game_data: dict[str, Any]) -> dict[str, str]:
        """Extract resized IGDB cover, screenshot, and artwork URLs."""
        images: dict[str, str] = {}
        if cover_url := (game_data.get("cover") or {}).get("url"):
            if small_url := self._get_igdb_image_url(cover_url, "t_cover_small"):
                images[f"game_cover_small{get_url_ext(small_url) or '.jpg'}"] = small_url
            if big_url := self._get_igdb_image_url(cover_url, "t_cover_big"):
                images[f"game_cover_big{get_url_ext(big_url) or '.jpg'}"] = big_url

        for i, ss in enumerate((game_data.get("screenshots") or [])[:5]):
            if url := self._get_igdb_image_url((ss or {}).get("url"), "t_screenshot_huge"):
                images[f"game_screenshot_{i + 1}{get_url_ext(url) or '.jpg'}"] = url

        for i, art in enumerate((game_data.get("artworks") or [])[:5]):
            if url := self._get_igdb_image_url((art or {}).get("url"), "t_1080p"):
                images[f"game_artwork_{i + 1}{get_url_ext(url) or '.jpg'}"] = url
        return images

    def _get_igdb_image_url(self, url: str | None, size_token: str) -> str | None:
        """Convert IGDB relative thumbnail URL to an HTTPS sized URL."""
        if not url:
            return None
        val = str(url).strip()
        if val.startswith("//"):
            val = "https:" + val
        return re.sub(r"t_[a-z0-9_]+", size_token, val)
