import logging
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from game_box.core.base.config import resolve_meta_capabilities
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.orchestrators.meta import MetaOrchestrator, describe_meta_scope
from game_box.core.services.ignore_service import IgnoreService
from game_box.core.utils import read_json

if TYPE_CHECKING:
    from game_box.core.plugin import SourcePlugin

logger = logging.getLogger(__name__)

ACTION_TEMPLATES: dict[str, dict[str, str]] = {
    "sync_game": {"label": "sync", "verb": "Syncing", "error_verb": "syncing"},
    "install_game": {"label": "install", "verb": "Installing", "error_verb": "installing"},
    "verify_game": {"label": "verify", "verb": "Verifying", "error_verb": "verifying"},
    "update_game": {"label": "update", "verb": "Updating", "error_verb": "updating"},
    "move_game": {"label": "move", "verb": "Moving", "error_verb": "moving"},
    "remove_game": {"label": "remove", "verb": "Removing", "error_verb": "removing"},
    "ignore_game": {"label": "ignore", "verb": "Ignoring", "error_verb": "ignoring"},
    "unignore_game": {"label": "restore", "verb": "Restoring", "error_verb": "restoring"},
    "meta_download_game": {"label": "download", "verb": "Downloading", "error_verb": "downloading"},
    "meta_import_game": {"label": "import", "verb": "Importing", "error_verb": "importing"},
}

META_ACTIONS: frozenset[str] = frozenset({"meta_download_game", "meta_import_game"})


def _empty_summary() -> dict[str, Any]:
    """Return a clean per-game outcome summary container."""
    return {"ok": [], "skipped": [], "failed": {}}


def _resolve_provider_chains(
    game_mgr: BaseGameManager,
    plugin: "SourcePlugin | None" = None,
    metadata_sources: list[str] | None = None,
    media_sources: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve ordered metadata and media provider lists for a source."""
    if metadata_sources is not None:
        resolved_metadata = list(metadata_sources)
    elif plugin is not None:
        resolved_metadata = list(plugin.metadata_managers or [])
    else:
        cfg_meta = getattr(game_mgr.config, "metadata_managers", None)
        resolved_metadata = list(cfg_meta) if isinstance(cfg_meta, (list, tuple)) else []

    if media_sources is not None:
        resolved_media = list(media_sources)
    elif plugin is not None:
        resolved_media = list(plugin.media_managers or [])
    else:
        cfg_media = getattr(game_mgr.config, "media_managers", None)
        resolved_media = list(cfg_media) if isinstance(cfg_media, (list, tuple)) else list(resolved_metadata)

    return resolved_metadata, resolved_media


def _resolve_effective_meta_scope(
    game_mgr: BaseGameManager,
    *,
    plugin: "SourcePlugin | None" = None,
    metadata_sources: list[str] | None = None,
    media_sources: list[str] | None = None,
    include_metadata: bool = True,
    include_media: bool = True,
) -> tuple[list[str], list[str], bool, bool]:
    """Resolve provider chains and restrict include flags to configured provider chains."""
    resolved_metadata, resolved_media = _resolve_provider_chains(
        game_mgr,
        plugin=plugin,
        metadata_sources=metadata_sources,
        media_sources=media_sources,
    )
    eff_metadata = bool(include_metadata) and bool(resolved_metadata)
    eff_media = bool(include_media) and bool(resolved_media)
    return resolved_metadata, resolved_media, eff_metadata, eff_media


def _resolve_root_dirs(game_mgr: BaseGameManager, kwargs: dict[str, Any]) -> tuple[Any, Any]:
    """Resolve optional metadata and media root directory overrides."""
    metadata_root = kwargs.get("metadata_root_dir") or getattr(game_mgr.config, "metadata_root_dir", None)
    media_root = kwargs.get("media_root_dir") or getattr(game_mgr.config, "media_root_dir", None)
    return metadata_root, media_root


def _get_target_map(
    registry: dict[str, "SourcePlugin"],
    targets: list[dict[str, Any] | str] | None = None,
) -> dict[str, list[str]]:
    """Normalize target specs into {source_id: [game_ids]} (empty list means whole source)."""
    if not targets:
        return {source_key: [] for source_key in registry}

    target_map: dict[str, list[str]] = defaultdict(list)
    for target in targets:
        if isinstance(target, str):
            source_id, sep, game_id = target.partition(":")
            if sep and source_id and game_id:
                target_map[source_id].append(game_id)
            continue

        source_id = str(target.get("source_id") or "").strip()
        game_id = str(target.get("game_id") or "").strip()
        if source_id and game_id:
            target_map[source_id].append(game_id)

    return target_map


def resolve_targets(
    game_mgr: BaseGameManager,
    action_type: str | None = None,
    game_id: str | None = None,
    missing: bool = False,
    updated: bool = False,
    all_games: bool = False,
    config_file: str | Path | None = None,
    include_metadata: bool = True,
    include_media: bool = True,
) -> list[str]:
    """Resolve target game_ids from explicit args, JSON config file, or status filters."""
    if game_id:
        return [str(game_id)]

    if config_file:
        try:
            items = read_json(config_file) or []
            return [str(val) for item in items if (val := item.get("game_id") if isinstance(item, dict) else item)]
        except Exception as e:
            logger.error(f"Failed to read targets config file {config_file}: {e}")
            return []

    if missing and action_type in META_ACTIONS:
        if include_metadata and include_media:
            missing_meta = game_mgr.get_missing_metadata_game_ids() or []
            missing_media = game_mgr.get_missing_media_game_ids() or []
            return list(dict.fromkeys([*missing_meta, *missing_media]))
        if include_metadata:
            return game_mgr.get_missing_metadata_game_ids() or []
        if include_media:
            return game_mgr.get_missing_media_game_ids() or []
        return []
    if missing:
        return game_mgr.get_missing_manifest_game_ids() or []
    if updated:
        return game_mgr.get_updated_game_ids() or []
    if all_games:
        return game_mgr.get_manifest_game_ids() or []

    return []


class GameOrchestrator:
    """Coordinates game lifecycle, metadata orchestration, and bulk cross-source operations."""

    def __init__(self, meta_orchestrator: MetaOrchestrator | None = None) -> None:
        self.meta_orchestrator = meta_orchestrator

    def get_meta_orchestrator(self) -> MetaOrchestrator:
        """Return the configured MetaOrchestrator, instantiating one lazily when needed."""
        if self.meta_orchestrator is None:
            self.meta_orchestrator = MetaOrchestrator()
        return self.meta_orchestrator

    @staticmethod
    def apply_meta_result(
        game_mgr: BaseGameManager,
        game_id: str,
        meta_res: dict[str, Any],
        *,
        write_sidecars: bool = False,
        save_manifest: bool = True,
    ) -> dict[str, Any] | None:
        """Persist MetaOrchestrator output and re-resolved game_name onto the manifest entry."""
        manifest_entry = game_mgr.get_manifest_game(game_id)
        if not manifest_entry:
            return None

        updates: dict[str, Any] = {}
        if "metadata" in meta_res:
            updates["metadata_source"] = meta_res.get("metadata_source", "")
            updates["metadata_id"] = meta_res.get("metadata_id", "")
            updates["metadata"] = meta_res.get("metadata") or {}
        if "media" in meta_res:
            updates["media_source"] = meta_res.get("media_source", "")
            updates["media_id"] = meta_res.get("media_id", "")
            updates["media"] = meta_res.get("media") or {}
        if not updates:
            return manifest_entry

        if "metadata" in updates:
            catalog_entry = game_mgr.get_catalog_game(game_id)
            preview = {
                **manifest_entry,
                "metadata": updates["metadata"],
            }
            effective_name = game_mgr._resolve_effective_game_name(
                game_id,
                catalog_game=catalog_entry,
                manifest_game=preview,
            )
            if effective_name:
                updates["game_name"] = effective_name

        return game_mgr._update_manifest_game(
            manifest_entry,
            updates=updates,
            write_sidecars=write_sidecars,
            save_manifest=save_manifest,
        )

    def _run_meta_batch(
        self,
        game_mgr: BaseGameManager,
        game_ids: list[str],
        action_type: str,
        *,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        plugin: "SourcePlugin | None" = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Run download or import metadata/media operations through MetaOrchestrator in one batch."""
        summary = _empty_summary()
        resolved_metadata_sources, resolved_media_sources, include_metadata, include_media = (
            _resolve_effective_meta_scope(
                game_mgr,
                plugin=plugin,
                metadata_sources=metadata_sources,
                media_sources=media_sources,
                include_metadata=bool(kwargs.get("include_metadata", True)),
                include_media=bool(kwargs.get("include_media", True)),
            )
        )
        if not (include_metadata or include_media):
            source_label = getattr(game_mgr, "source_id", "") or getattr(game_mgr, "source_name", "")
            logger.warning(f"Skipping meta operation for '{source_label}': no providers configured for scope.")
            return summary

        metadata_root_dir, media_root_dir = _resolve_root_dirs(game_mgr, kwargs)

        items: list[dict[str, Any]] = []
        for gid in game_ids:
            manifest_entry = game_mgr.get_manifest_game(gid)
            if not manifest_entry:
                summary["skipped"].append(gid)
                continue
            items.append(
                {
                    "manifest_entry": manifest_entry,
                    "catalog_entry": game_mgr.get_catalog_game(gid),
                    "override_entry": game_mgr._get_overrides(gid),
                }
            )

        source_label = getattr(game_mgr, "source_name", "") or getattr(game_mgr, "source_id", "")
        scope_label = describe_meta_scope(include_metadata=include_metadata, include_media=include_media)
        if not items:
            op_word = "import" if action_type == "meta_import_game" else "download"
            logger.info(f"No games found to {op_word} {scope_label} for {source_label}.")
            return summary

        op_verb = "Importing" if action_type == "meta_import_game" else "Downloading"
        logger.info(f"{op_verb} {scope_label} for {len(items)} game(s) in {source_label}...")

        meta_orch = self.get_meta_orchestrator()
        if action_type == "meta_import_game":
            batch_out = meta_orch.import_meta_for_games(
                items,
                metadata_root_dir=metadata_root_dir,
                media_root_dir=media_root_dir,
                include_metadata=include_metadata,
                include_media=include_media,
            )
        else:
            batch_out = meta_orch.download_meta_for_games(
                items,
                metadata_sources=resolved_metadata_sources,
                media_sources=resolved_media_sources,
                metadata_root_dir=metadata_root_dir,
                media_root_dir=media_root_dir,
                include_metadata=include_metadata,
                include_media=include_media,
                force_metadata=bool(kwargs.get("force_metadata", False)),
                force_media=bool(kwargs.get("force_media", False)),
                force_rederive=bool(kwargs.get("force_rederive", False)),
            )

        results = batch_out.get("results", {})
        for gid, meta_res in results.items():
            try:
                self.apply_meta_result(game_mgr, gid, meta_res, write_sidecars=False, save_manifest=False)
            except Exception as e:
                logger.exception(f"Failed applying meta result for '{gid}': {e}")
                batch_out["failed"][gid] = str(e)
                if gid in batch_out["ok"]:
                    batch_out["ok"].remove(gid)

        if results:
            logger.info(f"Saving manifest updates for {len(results)} game(s) in {source_label}...")
            game_mgr._save_manifest_data()

        summary["ok"].extend(batch_out.get("ok", []))
        summary["skipped"].extend(batch_out.get("skipped", []))
        summary["failed"].update(batch_out.get("failed", {}))

        logger.info(
            f"Meta summary for {game_mgr.source_name or game_mgr.source_id}: "
            f"ok={len(summary['ok'])}, skipped={len(summary['skipped'])}, failed={len(summary['failed'])}"
        )
        return summary

    def run_game_operation(
        self,
        game_mgr: BaseGameManager,
        game_id: str,
        action_type: str,
        *,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        plugin: "SourcePlugin | None" = None,
        **kwargs: Any,
    ) -> bool:
        """Execute a single game-level operation with error logging and sidecar coordination."""
        template = ACTION_TEMPLATES.get(action_type, {})
        error_verb = template.get("error_verb", "running")

        try:
            if action_type == "sync_game":
                return bool(game_mgr.sync_game(game_id, **kwargs))

            if action_type == "install_game":
                return game_mgr.install_game(game_id, **kwargs) is not None

            if action_type == "verify_game":
                return game_mgr.verify_game(game_id, **kwargs) is not None

            if action_type == "update_game":
                return game_mgr.update_game(game_id, **kwargs) is not None

            if action_type == "move_game":
                target_dir = kwargs.pop("target_dir", None)
                if not game_mgr.move_game(game_id, target_dir, **kwargs):
                    return False
                if manifest_entry := game_mgr.get_manifest_game(game_id):
                    metadata_root_dir, media_root_dir = _resolve_root_dirs(game_mgr, kwargs)
                    if new_dir := manifest_entry.get("game_dir"):
                        self.get_meta_orchestrator().relocate_game_sidecars(
                            game_id,
                            new_dir,
                            metadata_root_dir=metadata_root_dir,
                            media_root_dir=media_root_dir,
                            manifest_entry=manifest_entry,
                        )
                        game_mgr._save_manifest_data()
                return True

            if action_type == "remove_game":
                delete_files = bool(kwargs.pop("delete_files", False))
                return bool(game_mgr.remove_game(game_id, delete_files=delete_files, **kwargs))

            if action_type == "ignore_game":
                reason = kwargs.pop("reason", "Manual ignore")
                IgnoreService.add_manual_ignore(
                    source_id=game_mgr.source_id,
                    game_id=game_id,
                    reason=reason,
                    game_mgr=game_mgr,
                    base_dir=game_mgr.base_dir,
                )
                return True

            if action_type == "unignore_game":
                return IgnoreService.remove_manual_ignore(
                    source_id=game_mgr.source_id,
                    game_id=game_id,
                    game_mgr=game_mgr,
                    base_dir=game_mgr.base_dir,
                )

            if action_type == "launch_game":
                return bool(game_mgr.launch_game(game_id, **kwargs))

            if action_type in META_ACTIONS:
                summary = self._run_meta_batch(
                    game_mgr,
                    [game_id],
                    action_type,
                    metadata_sources=metadata_sources,
                    media_sources=media_sources,
                    plugin=plugin,
                    **kwargs,
                )
                return game_id in summary["ok"]

            logger.error(f"Unsupported action type: {action_type}")
            return False
        except Exception as e:
            logger.error(f"Error {error_verb} {game_id}: {e}")
            return False

    def run_all_game_operation(
        self,
        game_mgr: BaseGameManager,
        action_type: str,
        *,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        plugin: "SourcePlugin | None" = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Execute a source-wide operation using native manager methods or MetaOrchestrator."""
        summary = _empty_summary()
        try:
            if action_type == "sync_game":
                game_mgr.sync_manifest(force_reload=True)
                summary["ok"].append("__all__")
            elif action_type == "install_game":
                game_mgr.install_all_games(**kwargs)
                summary["ok"].append("__all__")
            elif action_type == "verify_game":
                game_mgr.verify_all_games(**kwargs)
                summary["ok"].append("__all__")
            elif action_type == "update_game":
                game_mgr.update_all_games(**kwargs)
                summary["ok"].append("__all__")
            elif action_type == "move_game":
                target_dir = kwargs.pop("target_dir", None)
                game_mgr.move_all_games(target_dir, **kwargs)
                metadata_root_dir, media_root_dir = _resolve_root_dirs(game_mgr, kwargs)
                meta_orch = self.get_meta_orchestrator()
                for gid, entry in game_mgr.manifest.items():
                    if entry.get("is_installed") and entry.get("game_dir"):
                        meta_orch.relocate_game_sidecars(
                            gid,
                            entry["game_dir"],
                            metadata_root_dir=metadata_root_dir,
                            media_root_dir=media_root_dir,
                            manifest_entry=entry,
                        )
                game_mgr._save_manifest_data()
                summary["ok"].append("__all__")
            elif action_type == "remove_game":
                delete_files = bool(kwargs.pop("delete_files", False))
                game_mgr.remove_all_games(delete_files=delete_files, **kwargs)
                summary["ok"].append("__all__")
            elif action_type in META_ACTIONS:
                _, _, eff_metadata, eff_media = _resolve_effective_meta_scope(
                    game_mgr,
                    plugin=plugin,
                    metadata_sources=metadata_sources,
                    media_sources=media_sources,
                    include_metadata=bool(kwargs.get("include_metadata", True)),
                    include_media=bool(kwargs.get("include_media", True)),
                )
                if not (eff_metadata or eff_media):
                    source_label = getattr(game_mgr, "source_id", "") or getattr(game_mgr, "source_name", "")
                    logger.warning(f"Skipping meta operation for '{source_label}': no providers configured for scope.")
                    return summary
                run_kwargs = dict(kwargs)
                run_kwargs["include_metadata"] = eff_metadata
                run_kwargs["include_media"] = eff_media
                target_ids = resolve_targets(
                    game_mgr,
                    action_type=action_type,
                    missing=bool(run_kwargs.pop("missing", False)),
                    all_games=True,
                    include_metadata=eff_metadata,
                    include_media=eff_media,
                )
                return self._run_meta_batch(
                    game_mgr,
                    target_ids,
                    action_type,
                    metadata_sources=metadata_sources,
                    media_sources=media_sources,
                    plugin=plugin,
                    **run_kwargs,
                )
            else:
                logger.error(f"Unsupported run_all action type: {action_type}")
                summary["failed"]["__all__"] = f"Unsupported action: {action_type}"
        except Exception as e:
            logger.error(f"Error executing run_all for {action_type}: {e}")
            summary["failed"]["__all__"] = str(e)
        return summary

    def run_batch_game_operation(
        self,
        game_mgr: BaseGameManager,
        action_type: str,
        *,
        game_ids: list[str] | None = None,
        missing: bool = False,
        updated: bool = False,
        all_games: bool = False,
        config_file: str | Path | None = None,
        metadata_sources: list[str] | None = None,
        media_sources: list[str] | None = None,
        plugin: "SourcePlugin | None" = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Resolve target game_ids and run an operation on a single source with error isolation."""
        summary = _empty_summary()
        batch_kwargs = dict(kwargs)
        if action_type in META_ACTIONS:
            _, _, eff_metadata, eff_media = _resolve_effective_meta_scope(
                game_mgr,
                plugin=plugin,
                metadata_sources=metadata_sources,
                media_sources=media_sources,
                include_metadata=bool(batch_kwargs.get("include_metadata", True)),
                include_media=bool(batch_kwargs.get("include_media", True)),
            )
            if not (eff_metadata or eff_media):
                source_label = getattr(game_mgr, "source_id", "") or getattr(game_mgr, "source_name", "")
                logger.warning(f"Skipping meta operation for '{source_label}': no providers configured for scope.")
                return summary
            batch_kwargs["include_metadata"] = eff_metadata
            batch_kwargs["include_media"] = eff_media

        resolved_ids = (
            list(game_ids)
            if game_ids
            else resolve_targets(
                game_mgr,
                action_type=action_type,
                missing=missing,
                updated=updated,
                all_games=all_games,
                config_file=config_file,
                include_metadata=bool(batch_kwargs.get("include_metadata", True)),
                include_media=bool(batch_kwargs.get("include_media", True)),
            )
        )

        template = ACTION_TEMPLATES.get(action_type, {})
        label = template.get("label", action_type)
        verb = template.get("verb", "Running")

        if not resolved_ids:
            logger.info(f"No games found to {label}")
            return summary

        if action_type in META_ACTIONS:
            return self._run_meta_batch(
                game_mgr,
                resolved_ids,
                action_type,
                metadata_sources=metadata_sources,
                media_sources=media_sources,
                plugin=plugin,
                **batch_kwargs,
            )

        logger.info(f"Processing {len(resolved_ids)} items for {label}...")
        for idx, gid in enumerate(resolved_ids):
            msg = f"[{idx + 1}/{len(resolved_ids)}] {verb} {gid}"
            if action_type == "move_game" and "target_dir" in kwargs:
                msg += f" to {kwargs['target_dir']}"
            logger.info(msg + "...")

            try:
                ok = self.run_game_operation(
                    game_mgr,
                    gid,
                    action_type,
                    metadata_sources=metadata_sources,
                    media_sources=media_sources,
                    plugin=plugin,
                    **dict(kwargs),
                )
                if ok:
                    summary["ok"].append(gid)
                else:
                    summary["failed"][gid] = f"{label} returned False"
            except Exception as e:
                logger.exception(f"Unexpected error during {label} for '{gid}': {e}")
                summary["failed"][gid] = str(e)

        return summary

    def run_bulk_game_operation(
        self,
        registry: dict[str, "SourcePlugin"],
        action_type: str,
        *,
        targets: list[dict[str, Any] | str] | None = None,
        missing: bool = False,
        updated: bool = False,
        manager_getter: Callable[[str], Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Execute an operation across multiple registered sources with isolated per-source errors."""
        target_map = _get_target_map(registry, targets)
        is_meta_action = action_type in META_ACTIONS

        overall: dict[str, Any] = {
            "ok": [],
            "skipped": [],
            "failed": {},
            "by_source": {},
        }

        req_metadata = bool(kwargs.get("include_metadata", True))
        req_media = bool(kwargs.get("include_media", True))

        for source_key, gid_list in target_map.items():
            if not (plugin := registry.get(source_key)):
                continue

            op_kwargs = dict(kwargs)
            if is_meta_action:
                caps = resolve_meta_capabilities(plugin)
                eff_metadata = req_metadata and caps.has_metadata
                eff_media = req_media and caps.has_media
                if not (eff_metadata or eff_media):
                    overall["skipped"].append(source_key)
                    continue
                op_kwargs["include_metadata"] = eff_metadata
                op_kwargs["include_media"] = eff_media
                op_kwargs.setdefault("metadata_sources", list(plugin.metadata_managers or []))
                op_kwargs.setdefault("media_sources", list(plugin.media_managers or []))

            try:
                if manager_getter:
                    mgrs = manager_getter(source_key)
                    if not mgrs:
                        overall["skipped"].append(source_key)
                        continue
                    game_mgr = mgrs[1] if isinstance(mgrs, tuple) and len(mgrs) >= 2 else mgrs
                else:
                    _, game_mgr = plugin.initialize_managers()

                if not game_mgr:
                    overall["skipped"].append(source_key)
                    continue

                label = ACTION_TEMPLATES.get(action_type, {}).get("label", action_type)
                logger.info(f"Running bulk {label} for: {plugin.source_name}...")

                op_kwargs.setdefault("plugin", plugin)

                if gid_list or missing or updated:
                    src_summary = self.run_batch_game_operation(
                        game_mgr,
                        action_type,
                        game_ids=gid_list or None,
                        missing=missing,
                        updated=updated,
                        **op_kwargs,
                    )
                else:
                    src_summary = self.run_all_game_operation(game_mgr, action_type, **op_kwargs)

                overall["by_source"][source_key] = src_summary
                overall["ok"].extend(f"{source_key}:{gid}" for gid in src_summary.get("ok", []))
                overall["skipped"].extend(f"{source_key}:{gid}" for gid in src_summary.get("skipped", []))
                for gid, err in src_summary.get("failed", {}).items():
                    overall["failed"][f"{source_key}:{gid}"] = err
            except Exception as e:
                logger.exception(f"Failed bulk action '{action_type}' for {plugin.source_name}: {e}")
                overall["failed"][source_key] = str(e)

        return overall


# -- Convenience Functional Wrappers --


def run_game_operation(
    game_mgr: BaseGameManager,
    game_id: str,
    action_type: str,
    meta_orchestrator: MetaOrchestrator | None = None,
    **kwargs: Any,
) -> bool:
    """Execute a single game operation via GameOrchestrator."""
    return GameOrchestrator(meta_orchestrator=meta_orchestrator).run_game_operation(
        game_mgr,
        game_id,
        action_type,
        **kwargs,
    )


def run_all_game_operation(
    game_mgr: BaseGameManager,
    action_type: str,
    meta_orchestrator: MetaOrchestrator | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute a source-wide operation via GameOrchestrator and return summary."""
    return GameOrchestrator(meta_orchestrator=meta_orchestrator).run_all_game_operation(
        game_mgr,
        action_type,
        **kwargs,
    )


def run_batch_game_operation(
    game_mgr: BaseGameManager,
    action_type: str,
    game_ids: list[str] | None = None,
    missing: bool = False,
    updated: bool = False,
    all_games: bool = False,
    config_file: str | Path | None = None,
    meta_orchestrator: MetaOrchestrator | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Resolve targets and execute a batch operation on one source via GameOrchestrator."""
    return GameOrchestrator(meta_orchestrator=meta_orchestrator).run_batch_game_operation(
        game_mgr,
        action_type,
        game_ids=game_ids,
        missing=missing,
        updated=updated,
        all_games=all_games,
        config_file=config_file,
        **kwargs,
    )


def run_bulk_game_operation(
    registry: dict[str, "SourcePlugin"],
    action_type: str,
    targets: list[dict[str, Any] | str] | None = None,
    missing: bool = False,
    updated: bool = False,
    manager_getter: Callable[[str], Any] | None = None,
    meta_orchestrator: MetaOrchestrator | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute a bulk operation across multiple sources via GameOrchestrator."""
    return GameOrchestrator(meta_orchestrator=meta_orchestrator).run_bulk_game_operation(
        registry,
        action_type,
        targets=targets,
        missing=missing,
        updated=updated,
        manager_getter=manager_getter,
        **kwargs,
    )
