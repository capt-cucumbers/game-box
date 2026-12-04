import logging
import re
import time
from difflib import SequenceMatcher
from typing import Any

logger = logging.getLogger(__name__)

PROVIDER_TO_IGDB_EXTERNAL_SOURCE: dict[str, int] = {
    "steam": 1,
    "gog": 5,
    "xbox": 11,
    "amazon": 20,
    "epic": 26,
}
IGDB_EXTERNAL_SOURCE_TO_PROVIDER: dict[int, str] = {v: k for k, v in PROVIDER_TO_IGDB_EXTERNAL_SOURCE.items()}
IGDB_DLC_TYPES: tuple[int, ...] = (1, 2, 3, 4)


def _normalize_title(title: str) -> str:
    """Normalize a game title for similarity comparison."""
    cleaned = re.sub(r"[™®©]", "", title.lower())
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return " ".join(cleaned.split())


def compute_title_similarity(query: str, candidate: str) -> float:
    """Return a normalized similarity score in [0.0, 1.0] between two game titles."""
    norm_query = _normalize_title(query)
    norm_candidate = _normalize_title(candidate)
    if not norm_query or not norm_candidate:
        return 0.0
    if norm_query == norm_candidate:
        return 1.0
    return SequenceMatcher(None, norm_query, norm_candidate).ratio()


def _sanitize_apicalypse_str(value: str) -> str:
    """Escape quotes for safe inclusion inside an IGDB APICALYPSE string literal."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').strip()


class IGDBSearchMixin:
    """Provides shared IGDB request, search, and external_games bridge helpers."""

    IGDB_API_ENDPOINT: str = "https://api.igdb.com/v4"
    API_REQUEST_DELAY: float = 1.0

    def igdb_request(self, endpoint: str, query: str) -> Any:
        """Perform an authenticated IGDB API request."""
        if not hasattr(self, "auth") or not self.auth:
            logger.error("IGDBSearchMixin requires self.auth to be set.")
            return None

        token = self.auth._get_access_token()
        if not token:
            return None

        headers = {
            "Client-ID": self.auth.client_id,
            "Authorization": f"Bearer {token}",
            "Content-Type": "text/plain",
        }

        url = f"{self.IGDB_API_ENDPOINT}/{endpoint}"
        try:
            if self.API_REQUEST_DELAY > 0:
                time.sleep(self.API_REQUEST_DELAY)

            res = self.auth.session.post(url, headers=headers, data=query, timeout=15)
            if res.status_code == 200:
                return res.json()
            logger.error(f"IGDB API Error ({endpoint}): {res.status_code} {res.text}")
        except Exception as e:
            logger.error(f"Error during IGDB request: {e}")

        return None

    def lookup_igdb_by_steam_appid(self, app_id: str) -> tuple[str, str] | None:
        """Resolve an exact (igdb_id, game_name) pair via IGDB external_games for a Steam AppID."""
        if not app_id:
            return None
        safe_id = _sanitize_apicalypse_str(app_id)
        query = f'fields game, game.name; where external_game_source = 1 & uid = "{safe_id}"; limit 1;'
        results = self.igdb_request("external_games", query)
        if not results or not isinstance(results, list):
            return None
        game = results[0].get("game")
        if isinstance(game, dict) and game.get("id") and game.get("name"):
            return str(game["id"]), str(game["name"])
        return None

    def lookup_external_games_batch(
        self,
        provider: str,
        provider_ids: list[str],
        *,
        batch_size: int = 80,
    ) -> dict[str, tuple[str, str]]:
        """Map provider UIDs to (igdb_id, game_name) using batched /external_games queries."""
        ext_source = PROVIDER_TO_IGDB_EXTERNAL_SOURCE.get(provider.strip().lower())
        if ext_source is None:
            return {}

        unique_ids = list(dict.fromkeys(str(pid).strip() for pid in provider_ids if str(pid).strip()))
        if not unique_ids:
            return {}

        resolved: dict[str, tuple[str, str]] = {}
        chunk_len = max(1, min(batch_size, 80))
        total_chunks = (len(unique_ids) + chunk_len - 1) // chunk_len
        for chunk_idx, start in enumerate(range(0, len(unique_ids), chunk_len), start=1):
            chunk = unique_ids[start : start + chunk_len]
            if total_chunks > 1:
                logger.info(
                    f"  Querying IGDB /external_games ({provider}) chunk {chunk_idx}/{total_chunks} "
                    f"({len(chunk)} IDs)..."
                )
            uids = ",".join(f'"{_sanitize_apicalypse_str(uid)}"' for uid in chunk)
            limit = min(max(len(chunk) * 2, 10), 500)
            query = (
                f"fields uid, game, game.name; "
                f"where external_game_source = {ext_source} & uid = ({uids}); limit {limit};"
            )
            rows = self.igdb_request("external_games", query)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                uid = str(row.get("uid") or "").strip()
                game = row.get("game")
                if not uid or uid in resolved:
                    continue
                if isinstance(game, dict) and game.get("id"):
                    resolved[uid] = (str(game["id"]), str(game.get("name") or ""))
                elif isinstance(game, int):
                    resolved[uid] = (str(game), "")
        return resolved

    def lookup_providers_by_igdb_ids_batch(
        self,
        igdb_ids: list[str],
        target_providers: tuple[str, ...] = ("steam", "gog"),
        *,
        batch_size: int = 80,
    ) -> dict[str, dict[str, str]]:
        """Map IGDB game IDs to target store UIDs using batched /external_games queries."""
        source_ids = [
            str(PROVIDER_TO_IGDB_EXTERNAL_SOURCE[p.strip().lower()])
            for p in target_providers
            if p.strip().lower() in PROVIDER_TO_IGDB_EXTERNAL_SOURCE
        ]
        if not source_ids:
            return {}

        numeric_ids = list(dict.fromkeys(str(gid).strip() for gid in igdb_ids if str(gid).strip().isdigit()))
        if not numeric_ids:
            return {}

        resolved: dict[str, dict[str, str]] = {}
        sources_expr = ",".join(source_ids)
        chunk_len = max(1, min(batch_size, 80))
        total_chunks = (len(numeric_ids) + chunk_len - 1) // chunk_len
        for chunk_idx, start in enumerate(range(0, len(numeric_ids), chunk_len), start=1):
            chunk = numeric_ids[start : start + chunk_len]
            if total_chunks > 1:
                logger.info(
                    f"  Querying IGDB /external_games reverse bridge chunk {chunk_idx}/{total_chunks} "
                    f"({len(chunk)} IGDB IDs)..."
                )
            games_expr = ",".join(chunk)
            query = (
                f"fields game, external_game_source, uid; "
                f"where game = ({games_expr}) & external_game_source = ({sources_expr}); "
                f"limit 500;"
            )
            rows = self.igdb_request("external_games", query)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                game_val = row.get("game")
                gid = str(game_val.get("id") if isinstance(game_val, dict) else game_val or "").strip()
                ext_src = row.get("external_game_source")
                prov = IGDB_EXTERNAL_SOURCE_TO_PROVIDER.get(ext_src) if isinstance(ext_src, int) else None
                uid = str(row.get("uid") or "").strip()
                if gid and prov and uid:
                    resolved.setdefault(gid, {}).setdefault(prov, uid)
        return resolved

    def search_igdb(self, term: str) -> Any:
        """Search IGDB and rank results by normalized title similarity, preferring base games."""
        safe_term = _sanitize_apicalypse_str(term)
        query = (
            f'search "{safe_term}"; fields name, game_type, category, version_parent, first_release_date, summary, '
            f"involved_companies.company.name, involved_companies.developer, involved_companies.publisher, "
            f"cover.url, screenshots.url, artworks.url; limit 15;"
        )
        results = self.igdb_request("games", query)
        if not results or not isinstance(results, list):
            return results

        norm_term = _normalize_title(term)
        enriched: list[dict[str, Any]] = []

        def _score(entry: dict[str, Any]) -> tuple[float, int]:
            name = str(entry.get("name") or "")
            similarity = compute_title_similarity(term, name)
            score = 2.0 if _normalize_title(name) == norm_term and norm_term else similarity

            if entry.get("version_parent") is None:
                score += 0.08
            game_type = entry.get("game_type") if entry.get("game_type") is not None else entry.get("category")
            if game_type in IGDB_DLC_TYPES:
                score -= 0.08

            release_ts = entry.get("first_release_date")
            tie_breaker = -int(release_ts) if isinstance(release_ts, int) else 0
            return (score, tie_breaker)

        for entry in results:
            if isinstance(entry, dict):
                copy = dict(entry)
                copy["_similarity_score"] = round(compute_title_similarity(term, str(entry.get("name") or "")), 4)
                enriched.append(copy)

        return sorted(enriched, key=_score, reverse=True)
