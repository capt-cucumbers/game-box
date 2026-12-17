import logging
import re
import unicodedata
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import game_box.core.base.config as base_config
from game_box.core.base.models import IgnoreEntry
from game_box.core.plugin import SourcePlugin
from game_box.core.services.ignore_service import IgnoreService
from game_box.core.services.link_service import LinkService
from game_box.core.utils import read_json, write_json, write_text_atomic
from game_box.modules.ignoresgenerator.config import IgnoresGeneratorConfig

logger = logging.getLogger(__name__)


class IgnoresGeneratorInterface:
    """Analyzes game libraries using LinkService and title matching to generate ignores."""

    def __init__(self, registry: dict[str, SourcePlugin], config: IgnoresGeneratorConfig) -> None:
        self.registry = registry
        self.config = config

    def _source_rank(self, source_id: str) -> int:
        """Return priority rank index (lower wins)."""
        if source_id in self.config.priority:
            return self.config.priority.index(source_id)
        return len(self.config.priority) + 99

    def _collect_item_links(
        self,
        source_id: str,
        game_id: str,
        catalog_entry: dict[str, Any],
        manifest_entry: dict[str, Any] | None,
        link_service: LinkService,
    ) -> set[tuple[str, str]]:
        """Collect normalized (provider, id) tokens identifying a game across sources."""
        tokens: set[tuple[str, str]] = {(source_id.lower(), str(game_id).strip())}

        hints = catalog_entry.get("hints")
        if isinstance(hints, dict):
            for prov, pid in hints.items():
                prov_k = str(prov).strip().lower()
                pid_s = str(pid).strip()
                if prov_k and pid_s:
                    tokens.add((prov_k, pid_s))

        record = None
        if manifest_entry and (global_id := str(manifest_entry.get("global_id") or "").strip()):
            record = link_service.get_record(global_id)
        if record is None:
            record = link_service.find_by_source_game(source_id, str(game_id))

        if record and isinstance(record.get("linked_ids"), dict):
            for prov, pid in record["linked_ids"].items():
                prov_k = str(prov).strip().lower()
                pid_s = str(pid).strip()
                if prov_k and pid_s:
                    tokens.add((prov_k, pid_s))

        return tokens

    @staticmethod
    def _find_linked_groups(all_games: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Group games sharing any LinkService/native/hint provider ID across sources."""
        n = len(all_games)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        token_owners: dict[tuple[str, str], list[int]] = defaultdict(list)
        for idx, item in enumerate(all_games):
            for tok in item["link_tokens"]:
                token_owners[tok].append(idx)

        for indices in token_owners.values():
            if len(indices) > 1:
                first = indices[0]
                for other in indices[1:]:
                    union(first, other)

        components: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for idx, item in enumerate(all_games):
            components[find(idx)].append(item)

        return [comp for comp in components.values() if len({item["source_id"] for item in comp}) > 1]

    def _apply_group_ignores(
        self,
        ignores_by_source: dict[str, dict[str, IgnoreEntry]],
        items: list[dict[str, Any]],
        *,
        reason_prefix: str,
    ) -> None:
        """Rank items within a duplicate group by priority and mark lower-priority entries ignored."""
        ranked_items = sorted(items, key=lambda item: self._source_rank(item["source_id"]))
        top_rank = self._source_rank(ranked_items[0]["source_id"])
        winner_item = ranked_items[0]

        for item in ranked_items:
            if self._source_rank(item["source_id"]) > top_rank:
                self._add_ignore(ignores_by_source, item, winner_item, reason_prefix=reason_prefix)

    def run(
        self,
        fuzzy: bool = False,
        skip_duplicates: bool = False,
        skip_includes: bool = False,
        target_source: str | None = None,
    ) -> None:
        """Runs duplicate detection (LinkService + title matching) and writes generated ignores."""
        logger.info(f"Initializing duplicates analysis{' for ' + target_source if target_source else ''}...")
        base_dir = Path(self.config.base_dir or base_config.BASE_DIR)
        data_dir = base_dir / "data" / "modules" / "ignoresgenerator"
        link_service = LinkService(base_dir)

        all_games: list[dict[str, Any]] = []
        source_paths: dict[str, dict[str, Any]] = {}

        # 1. Load catalog and manifest entries for all enabled sources
        for source_key, plugin in self.registry.items():
            try:
                _, game_mgr = plugin.initialize_managers()
                catalog_path = Path(game_mgr.catalog_path)
                manifest_path = Path(game_mgr.manifest_path) if game_mgr.manifest_path else None
                ignores_path = Path(game_mgr.ignores_path) if game_mgr.ignores_path else None

                source_paths[source_key] = {
                    "catalog_path": catalog_path,
                    "ignores_path": ignores_path,
                    "source_name": plugin.source_name,
                }

                catalog_data = read_json(catalog_path, default={}) or {}
                manifest_data = (
                    read_json(manifest_path, default={}) or {} if manifest_path and manifest_path.is_file() else {}
                )
                logger.info(f"  Loaded {len(catalog_data)} catalog games for {plugin.source_name}")
                for game_id, entry in catalog_data.items():
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("game_name") or "").strip()
                    norm = self._normalize_name(name)
                    link_tokens = self._collect_item_links(
                        source_key,
                        str(game_id),
                        entry,
                        manifest_data.get(game_id),
                        link_service,
                    )
                    if not norm and len(link_tokens) <= 1:
                        continue
                    all_games.append(
                        {
                            "source_id": source_key,
                            "game_id": str(game_id),
                            "name": name or str(game_id),
                            "norm": norm,
                            "link_tokens": link_tokens,
                            "data": entry,
                        }
                    )
            except Exception as e:
                logger.error(f"Failed to load game library for {source_key}: {e}")

        ignores_by_source: dict[str, dict[str, IgnoreEntry]] = defaultdict(dict)

        # 2. Cross-source LinkService matches first, then normalized title matches for unlinked entries
        if not skip_duplicates:
            linked_groups = self._find_linked_groups(all_games)
            for comp in linked_groups:
                self._apply_group_ignores(ignores_by_source, comp, reason_prefix="Duplicate (Linked)")
            logger.info(f"Identified {len(linked_groups)} cross-source linked duplicate groups.")

            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for g in all_games:
                if g["norm"]:
                    groups[g["norm"]].append(g)

            logger.info(f"Analyzing {len(groups)} unique normalized titles...")
            title_duplicates = 0
            for items in groups.values():
                if len({i["source_id"] for i in items}) > 1:
                    title_duplicates += 1
                    self._apply_group_ignores(ignores_by_source, items, reason_prefix="Duplicate")
            logger.info(f"Identified {title_duplicates} strict title duplicate groups.")

        # 3. Optional fuzzy title matches for remaining unignored items
        if fuzzy and not skip_duplicates:
            logger.info(f"Running fuzzy analysis (Threshold: {self.config.fuzzy_threshold})...")
            fuzzy_count = 0

            # Precompute source rank and normalized titles once instead of re-normalizing O(n^2) times
            prepared = [
                (item, self._source_rank(item["source_id"]), self._normalize_for_fuzzy(item["name"]))
                for item in all_games
            ]
            keepers_pool = [(item, rank, norm) for item, rank, norm in prepared if norm]

            for target, target_rank, target_norm in prepared:
                gid = target["game_id"]
                if gid in ignores_by_source.get(target["source_id"], {}) or not target_norm:
                    continue

                best_match = None
                best_ratio = 0.0
                for keeper, keeper_rank, keeper_norm in keepers_pool:
                    if keeper_rank >= target_rank:
                        continue
                    matcher = SequenceMatcher(None, target_norm, keeper_norm)
                    if matcher.quick_ratio() <= max(self.config.fuzzy_threshold, best_ratio):
                        continue
                    ratio = matcher.ratio()
                    if ratio > self.config.fuzzy_threshold and ratio > best_ratio:
                        best_ratio = ratio
                        best_match = keeper

                if best_match:
                    fuzzy_count += 1
                    self._add_ignore(ignores_by_source, target, best_match, reason_prefix="Fuzzy Duplicate")

            logger.info(f"Identified {fuzzy_count} fuzzy duplicates.")

        # 4. Collect module includes from modules/ignoresgenerator/includes for reporting (live-read at runtime)
        includes_dir = self.config.includes_dir or (base_dir / IgnoreService.DEFAULT_INCLUDES_REL)
        includes_by_source: dict[str, dict[str, Any]] = {}
        for source_key, paths in source_paths.items():
            if skip_includes:
                includes_by_source[source_key] = {}
                continue
            source_includes = IgnoreService.load_includes_for_source(
                source_key,
                base_dir=base_dir,
                includes_dir=includes_dir,
            )
            if source_includes:
                logger.info(f"  Loaded {len(source_includes)} module include(s) for {paths['source_name']}")
            includes_by_source[source_key] = source_includes

        # 5. Save Ignores Report under data/modules/ignoresgenerator/ignores_report.txt
        report_lines = [
            f"Ignores Analysis Report - {len(all_games)} total games checked.",
            "Priority Order: " + " > ".join(self.config.priority),
            "-" * 60,
        ]

        for source_key in sorted(source_paths.keys()):
            paths = source_paths[source_key]
            dup_ignores = ignores_by_source.get(source_key, {})
            inc_ignores = includes_by_source.get(source_key, {})
            combined_ignores = {**dup_ignores, **inc_ignores}
            report_lines.append(
                f"\n[{paths['source_name'].upper()}] - {len(dup_ignores)} duplicates, "
                f"{len(inc_ignores)} includes ({len(combined_ignores)} total)"
            )

            sorted_ignores = sorted(
                combined_ignores.items(),
                key=lambda x: str(x[1].get("game_name") or x[0]).lower(),
            )
            for key_id, info in sorted_ignores:
                source_name = info.get("game_name") or f"ID: {key_id}"
                reason = info.get("reason") or "Manual ignore"
                report_lines.append(f"  - {source_name} (ID: {key_id})")
                report_lines.append(f"    Reason: {reason}")

        report_file = self.config.report_path or (data_dir / "ignores_report.txt")
        if write_text_atomic(report_file, "\n".join(report_lines), encoding="utf-8"):
            logger.info(f"Report written to {report_file}")

        # 6. Save generated duplicate ignore manifests under data/modules/ignoresgenerator/generated/<source_id>.json
        generated_dir = self.config.generated_dir or (data_dir / "generated")
        generated_dir.mkdir(parents=True, exist_ok=True)

        sources_to_write = [target_source] if target_source else list(source_paths.keys())
        for source_key in sources_to_write:
            if source_key not in source_paths:
                continue
            final_ignores = ignores_by_source.get(source_key, {})
            gen_path = generated_dir / f"{source_key}.json"
            if write_json(gen_path, final_ignores):
                logger.info(f"  -> Saved generated duplicate ignores to {gen_path.name} ({len(final_ignores)} entries)")

    # -- Internal Helpers --

    def _add_ignore(
        self,
        ignores_dict: dict[str, dict[str, IgnoreEntry]],
        victim_item: dict[str, Any],
        winner_item: dict[str, Any],
        reason_prefix: str = "Duplicate",
    ) -> None:
        """Record an ignored game entry under its source_id with a duplicate reason."""
        victim_source = victim_item["source_id"]
        victim_id = str(victim_item["game_id"])
        victim_name = victim_item["name"]
        winner_source = winner_item["source_id"]
        winner_name = winner_item["name"]

        if victim_id in self.config.exceptions.get(victim_source, []):
            logger.info(
                f"Skipping duplicate ignore for '{victim_name}' ({victim_id}): whitelisted exception in {victim_source}"
            )
            return

        if victim_source not in ignores_dict:
            ignores_dict[victim_source] = {}

        if victim_id not in ignores_dict[victim_source]:
            ignores_dict[victim_source][victim_id] = {
                "game_name": victim_name,
                "reason": f"{reason_prefix} of {winner_source} version: {winner_name}",
                "ignored_at": datetime.now().isoformat(timespec="seconds"),
            }

    def _to_ascii_clean(self, name: str) -> str:
        """Strips symbol characters and converts to a plain ASCII string."""
        # Strip Symbol-category characters (™, ®, © etc.) BEFORE NFKD normalization
        name = "".join(c for c in name if unicodedata.category(c)[0] != "S")
        normalized = unicodedata.normalize("NFKD", name)
        return normalized.encode("ascii", "ignore").decode("ascii")

    def _normalize_name(self, name: str | None) -> str:
        """Return a canonical lowercase key for exact duplicate matching."""
        if not name:
            return ""
        n = self._to_ascii_clean(name).lower()
        n = n.replace("'", "")
        n = re.sub(r"[^a-z0-9\s]", " ", n)
        return re.sub(r"\s+", " ", n).strip()

    def _normalize_for_fuzzy(self, name: str | None) -> str:
        """Return a punctuation-free lowercase key for fuzzy duplicate matching."""
        if not name:
            return ""
        return re.sub(r"[^a-z0-9]", "", self._to_ascii_clean(name).lower())
