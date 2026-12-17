import argparse
import inspect
import json
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from game_box.core.base.config import BaseConfig, resolve_meta_capabilities
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import METADATA_LIST_FIELDS, normalize_score, normalize_str_list, normalize_web_links
from game_box.core.mixins.hooks import HookMixin
from game_box.core.query import get_library_status
from game_box.core.services.ignore_service import IgnoreService
from game_box.core.services.link_service import LinkService
from game_box.core.services.override_service import OverrideService
from game_box.core.utils import read_json

if TYPE_CHECKING:
    from game_box.core.orchestrators.game import GameOrchestrator

logger = logging.getLogger(__name__)


def _parse_link_pairs(raw_links: Any) -> dict[str, str]:
    """Parse repeatable provider=id CLI arguments into a normalized mapping."""
    if not raw_links:
        return {}

    tokens: list[str] = []
    for item in raw_links:
        if isinstance(item, (list, tuple)):
            tokens.extend(str(sub) for sub in item)
        else:
            tokens.append(str(item))

    parsed: dict[str, str] = {}
    for token in tokens:
        raw = token.strip()
        if not raw:
            continue
        provider, sep, pid = raw.partition("=")
        prov = provider.strip().lower()
        val = pid.strip()
        if not sep or not prov or not val:
            raise ValueError(f"Invalid --link value '{raw}': expected provider=id.")
        parsed[prov] = val
    return parsed


def confirm(message: str) -> bool:
    """Print a y/n prompt and return True on confirmation, exiting on keyboard interrupt."""
    while True:
        try:
            ans = input(f"{message} (y/n): ").lower().strip()
            if ans in ["y", "yes"]:
                return True
            if ans in ["n", "no", ""]:
                return False
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
            sys.exit(0)


class BaseCLI(HookMixin):
    """Base class for command-line interfaces."""

    def __init__(
        self,
        config: BaseConfig,
        game_manager: BaseGameManager | None = None,
        meta_orchestrator: Any = None,
        title: str = "GAME MANAGER CLI",
        game_orchestrator: "GameOrchestrator | None" = None,
    ) -> None:
        self.config = config
        self.game_manager = game_manager
        self.meta_orchestrator = meta_orchestrator
        self.title = title
        self.game_orchestrator = game_orchestrator

        self.parser = argparse.ArgumentParser(description=title)
        self.subparsers = self.parser.add_subparsers(dest="command", required=True)

        self._init_hooks()

    def _get_game_orchestrator(self) -> "GameOrchestrator":
        """Return the configured GameOrchestrator instance."""
        if self.game_orchestrator is None:
            raise RuntimeError("GameOrchestrator must be set on BaseCLI before invoking batch operations.")
        return self.game_orchestrator

    def get_platform_commands(self) -> list[str]:
        """Returns the list of platform-level commands to register."""
        cmds = ["sync", "list", "link", "clear-ignores", "overrides-list"]
        if getattr(self.game_manager, "auth", None):
            cmds.append("auth")
        return cmds

    def get_game_commands(self) -> list[str]:
        """Returns the list of game-level commands to register."""
        return [
            "launch",
            "install",
            "import",
            "verify",
            "update",
            "move",
            "remove",
            "meta",
            "ignore",
            "unignore",
            "override",
            "override-remove",
        ]

    def setup_commands(self) -> None:
        """Register all platform and game commands into the argument parser."""
        all_cmds = self.get_platform_commands() + self.get_game_commands()
        for cmd in all_cmds:
            cmd_norm = cmd.replace("-", "_")
            add_fn = getattr(self, f"add_{cmd_norm}", None)
            handle_fn = getattr(self, f"handle_{cmd_norm}", None)
            if add_fn and handle_fn:
                add_fn()
                p = self.subparsers.choices.get(cmd) or self.subparsers.choices.get(cmd_norm)
                if p:
                    p.set_defaults(handler=handle_fn)

        self._fire_hooks("commands", self.subparsers, self)

    def add_auth(self) -> None:
        """Register the auth command."""
        self.subparsers.add_parser("auth", help="Authenticate with the platform provider")

    def add_sync(self) -> argparse.ArgumentParser:
        """Register the sync command for manifest synchronization."""
        p = self.subparsers.add_parser("sync", help="Sync local manifest file with disk/remote library")
        p.add_argument("-g", "--game-id", help="The unique identity of a single game to sync")
        return p

    def add_list(self, extra_args_cb: Callable[[Any], None] | None = None) -> argparse.ArgumentParser:
        """Register the list command with filter flags."""
        p = self.subparsers.add_parser("list", help="List games filtering by deployment or manifest status")
        g = p.add_argument_group("Filters")

        g.add_argument("--installed", action="store_true", help="Filter for installed games only")
        g.add_argument("--not-installed", action="store_true", help="Filter for uninstalled games only")
        g.add_argument(
            "--missing-manifest", action="store_true", help="Filter for installed games missing from manifest"
        )
        g.add_argument("--missing-meta", action="store_true", help="Filter for installed games missing metadata")
        g.add_argument("--updated", action="store_true", help="Filter for games with updates available")

        if extra_args_cb:
            extra_args_cb(g)

        return p

    def add_link(self) -> argparse.ArgumentParser:
        """Register the link command to resolve or pin cross-source linked IDs."""
        p = self.subparsers.add_parser("link", help="Resolve or pin cross-source linked IDs in data/linked_ids.json")
        p.add_argument("-g", "--game-id", help="The unique identity of a single game to link")
        p.add_argument(
            "--link",
            nargs="+",
            action="append",
            help="Explicit provider link(s) formatted as provider=id (requires --game-id)",
        )
        p.add_argument(
            "--force-rederive",
            action="store_true",
            help="Clear derived links and re-derive cross-source IDs",
        )
        return p

    def add_launch(self) -> argparse.ArgumentParser:
        """Register the launch command for a single game."""
        p = self.subparsers.add_parser("launch", help="Launch a game by its game ID")
        p.add_argument(
            "-g",
            "--game-id",
            required=True,
            help="The unique identity of the game (App ID, Slug+Hash, etc.)",
        )
        return p

    def add_install(self) -> argparse.ArgumentParser:
        """Register the install command for one, missing, or all games."""
        p = self.subparsers.add_parser("install", help="Install games to target storage paths")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument(
            "-g",
            "--game-id",
            help="The unique identity of the game",
        )
        g.add_argument(
            "--missing",
            action="store_true",
            help="Process all games missing from manifest",
        )
        g.add_argument("--all", action="store_true", help="Process all applicable games")
        g.add_argument("--config-file", help="Path to JSON config file with a list of target games")

        p.add_argument(
            "--target-root-dir",
            dest="target_dir",
            help="Installation target root directory",
        )
        p.add_argument("--extra-args", nargs="+", help="Additional arguments passed to execution pipeline")

        return p

    def add_import(self) -> argparse.ArgumentParser:
        """Register the import command for unmanaged game directories."""
        p = self.subparsers.add_parser("import", help="Import unmanaged local game directories to manifest")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument("--game-dir", help="Path to a single game directory to import")
        g.add_argument(
            "--game-root-dir",
            help="Path to a root directory; all subfolders will be scanned and imported as games",
        )
        g.add_argument(
            "--config-file",
            help="Path to JSON config file with a list of target games to import",
        )

        sg = p.add_argument_group("Single Game Import Options (Requires --game-dir)")
        sg.add_argument(
            "--identifier",
            help="The unique identity of the game",
        )
        sg.add_argument("--game-name", help="Human-readable title of the game")

        return p

    def add_verify(self) -> argparse.ArgumentParser:
        """Register the verify command for installed games."""
        p = self.subparsers.add_parser("verify", help="Verify game file integrity checks")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument(
            "-g",
            "--game-id",
            help="The unique identity of the game",
        )
        g.add_argument("--all", action="store_true", help="Process all applicable games")
        p.add_argument("--extra-args", nargs="+", help="Additional arguments passed to execution pipeline")

        return p

    def add_update(self) -> argparse.ArgumentParser:
        """Register the update command for outdated games."""
        p = self.subparsers.add_parser("update", help="Update manifest metadata attributes")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument(
            "-g",
            "--game-id",
            help="The unique identity of the game",
        )
        g.add_argument(
            "--updated",
            action="store_true",
            help="Process all games with available updates",
        )
        g.add_argument("--all", action="store_true", help="Process all applicable games")

        sg = p.add_argument_group("Single Game Update Options (Requires --game-id)")
        sg.add_argument("--updates", help="JSON string containing manifest fields to update")

        p.add_argument("--extra-args", nargs="+", help="Additional arguments passed to execution pipeline")

        return p

    def add_move(self) -> argparse.ArgumentParser:
        """Register the move command to relocate game files."""
        p = self.subparsers.add_parser("move", help="Relocate game files to a new root directory")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument(
            "-g",
            "--game-id",
            help="The unique identity of the game",
        )
        g.add_argument("--all", action="store_true", help="Process all applicable games")
        p.add_argument(
            "--target-root-dir",
            dest="target_dir",
            required=True,
            help="The destination root directory to move files into",
        )
        p.add_argument("--extra-args", nargs="+", help="Additional arguments passed to execution pipeline")

        return p

    def add_remove(self) -> argparse.ArgumentParser:
        """Register the remove command for uninstalling games."""
        p = self.subparsers.add_parser("remove", help="Uninstall games or remove entries from manifest")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument(
            "-g",
            "--game-id",
            help="The unique identity of the game",
        )
        g.add_argument("--all", action="store_true", help="Process all applicable games")
        p.add_argument("--delete-files", action="store_true", help="Permanently delete game files from disk storage")
        p.add_argument(
            "--force", action="store_true", help="Force execution and bypass manual safety confirmation prompts"
        )

        return p

    def add_meta(self) -> argparse.ArgumentParser:
        """Register the meta command for metadata management."""
        p = self.subparsers.add_parser("meta", help="Manage game metadata assets and media storage")
        g = p.add_mutually_exclusive_group(required=True)

        g.add_argument(
            "-g",
            "--game-id",
            help="The unique identity of the game",
        )
        g.add_argument("--missing", action="store_true", help="Process all games missing metadata")
        g.add_argument("--all", action="store_true", help="Process all applicable games")

        ag = p.add_mutually_exclusive_group()
        ag.add_argument(
            "--download-meta",
            action="store_true",
            help="Download missing metadata/media directly from APIs (Default)",
        )
        ag.add_argument(
            "--import-meta",
            action="store_true",
            help="Parse and sync local disk sidecars (!metadata.info / !media.info)",
        )

        sg = p.add_mutually_exclusive_group()
        sg.add_argument(
            "--metadata-only",
            action="store_true",
            help="Process only metadata (!metadata.info and manifest.metadata)",
        )
        sg.add_argument(
            "--media-only",
            action="store_true",
            help="Process only media (!media.info, Images/, and manifest.media)",
        )

        p.add_argument(
            "--metadata-source",
            help="Pin preferred metadata provider for a single game (requires --game-id)",
        )
        p.add_argument(
            "--metadata-id",
            help="Pin explicit metadata provider ID for a single game (requires --game-id)",
        )
        p.add_argument(
            "--media-source",
            help="Pin preferred media provider for a single game (requires --game-id)",
        )
        p.add_argument(
            "--media-id",
            help="Pin explicit media provider ID for a single game (requires --game-id)",
        )
        p.add_argument(
            "--link",
            nargs="+",
            action="append",
            help="Pin provider link(s) as provider=id (requires --game-id)",
        )
        p.add_argument(
            "--metadata-root-dir",
            help="Explicit root directory override for structural metadata files",
        )
        p.add_argument(
            "--media-root-dir",
            help="Explicit root directory override for media and artwork assets",
        )
        p.add_argument(
            "--force-metadata",
            action="store_true",
            help="Force raw metadata re-downloads ignoring cache files",
        )
        p.add_argument(
            "--force-media",
            action="store_true",
            help="Force image/media re-downloads overwriting processed assets",
        )
        p.add_argument(
            "--force-rederive",
            action="store_true",
            help="Clear derived links and re-derive cross-source IDs",
        )

        return p

    def add_ignore(self) -> argparse.ArgumentParser:
        """Register the ignore command to manually exclude a game."""
        p = self.subparsers.add_parser("ignore", help="Manually ignore a game from the source library")
        p.add_argument("game_id", help="The unique identity of the game to ignore")
        p.add_argument("--reason", "-r", default="Manual ignore", help="Reason for ignoring the game")
        return p

    def add_unignore(self) -> argparse.ArgumentParser:
        """Register the unignore command to restore an ignored game."""
        p = self.subparsers.add_parser("unignore", help="Restore a manually ignored game back to the source library")
        p.add_argument("game_id", help="The unique identity of the game to un-ignore")
        return p

    def add_clear_ignores(self) -> argparse.ArgumentParser:
        """Register the clear-ignores command."""
        p = self.subparsers.add_parser(
            "clear-ignores",
            help="Clear ignore definitions for this source",
        )
        p.add_argument(
            "--all",
            action="store_true",
            help="Clear both generated duplicates and root manual ignores (default: duplicates only)",
        )
        return p

    def add_override(self) -> argparse.ArgumentParser:
        """Register the override command to set metadata or path overrides for a game."""
        p = self.subparsers.add_parser(
            "override",
            help="Set metadata or execution path overrides for a game",
        )
        p.add_argument("game_id", help="The unique identity of the game")
        p.add_argument("--game-name", help="Override game name")
        p.add_argument("--metadata-source", help="Override preferred metadata provider")
        p.add_argument("--metadata-id", help="Set explicit metadata provider ID in data/linked_ids.json")
        p.add_argument("--media-source", help="Override preferred media provider")
        p.add_argument("--media-id", help="Set explicit media provider ID in data/linked_ids.json")
        p.add_argument(
            "--link",
            nargs="+",
            action="append",
            help="Set provider link(s) as provider=id in data/linked_ids.json",
        )
        p.add_argument("--developers", help="Override developers (semicolon separated)")
        p.add_argument("--publishers", help="Override publishers (semicolon separated)")
        p.add_argument("--date", "--release-date", dest="release_date", help="Override release date")
        p.add_argument("--genres", help="Override genres (semicolon or comma separated)")
        p.add_argument("--play-modes", help="Override play modes (semicolon or comma separated)")
        p.add_argument("--features", help="Override features (semicolon or comma separated)")
        p.add_argument("--tags", help="Override tags (semicolon or comma separated)")
        p.add_argument("--regions", help="Override regions (semicolon or comma separated)")
        p.add_argument("--series", help="Override series (semicolon separated)")
        p.add_argument("--age-ratings", help="Override age ratings (semicolon or comma separated)")
        p.add_argument("--critic-score", type=int, help="Override critic score (0-100)")
        p.add_argument("--community-score", type=int, help="Override community score (0-100)")
        p.add_argument(
            "--web-link",
            nargs="+",
            action="append",
            help="Override web link(s) as key=url (e.g. wikipedia=https://...)",
        )
        p.add_argument("--description", "--synopsis", dest="description", help="Override description/synopsis")
        p.add_argument(
            "--exe",
            "--app-path",
            dest="application_path",
            help="Override launch executable/application path",
        )
        p.add_argument(
            "--args",
            "--app-args",
            dest="application_arguments",
            help="Override application launch arguments",
        )
        return p

    def add_override_remove(self) -> argparse.ArgumentParser:
        """Register the override-remove command to remove overrides for a game."""
        p = self.subparsers.add_parser(
            "override-remove",
            help="Remove overrides for a game",
        )
        p.add_argument("game_id", help="The unique identity of the game")
        p.add_argument(
            "--field",
            "-f",
            action="append",
            help="Specific field(s) to remove (if omitted, removes all overrides for this game)",
        )
        return p

    def add_overrides_list(self) -> argparse.ArgumentParser:
        """Register the overrides-list command to list all active overrides for this source."""
        p = self.subparsers.add_parser(
            "overrides-list",
            help="List all active overrides for this source",
        )
        p.add_argument("--json", action="store_true", help="Output as JSON")
        return p

    def handle_auth(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Trigger the platform authentication flow from the CLI."""
        if game_mgr.authenticate():
            print("Authentication successful")
        else:
            print("Auth failed or unsupported.")
            sys.exit(1)

    def handle_sync(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Force a manifest sync from disk or the remote library (single game or full)."""
        if args.game_id:
            self._get_game_orchestrator().run_batch_game_operation(
                game_mgr,
                "sync_game",
                game_ids=[args.game_id],
            )
        else:
            game_mgr.sync_manifest(force_reload=True)

    def handle_list(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Print all manifest games, optionally filtered by install/meta status."""
        filters = {
            "installed": args.installed,
            "not_installed": args.not_installed,
            "missing_manifest": getattr(args, "missing_manifest", False),
            "missing_meta": getattr(args, "missing_meta", False),
            "updated": args.updated,
        }

        library_status = get_library_status(game_mgr, filters=filters)

        if not library_status:
            logger.info("No games found matching criteria")
            return

        logger.info(f"Found {len(library_status)} games:")
        for game in library_status:
            states = game["status"]
            states_str = ", ".join(states)
            print(f"  {game['game_id']} - {game['game_name']} ({states_str})".strip())

    def handle_link(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Resolve or explicitly update cross-source linked IDs for one or all games."""
        link_pairs = _parse_link_pairs(getattr(args, "link", None))
        if link_pairs and not args.game_id:
            raise ValueError("--link requires --game-id.")

        meta_orch = self._get_game_orchestrator().get_meta_orchestrator()
        if args.game_id:
            manifest_entry = game_mgr.get_manifest_game(args.game_id)
            if not manifest_entry:
                logger.error(f"Game not found in manifest: {args.game_id}")
                sys.exit(1)
            global_id = str(manifest_entry.get("global_id") or "").strip()
            if link_pairs and global_id:
                meta_orch.link_service.merge_links(
                    global_id,
                    link_pairs,
                    source_id=game_mgr.source_id,
                    game_name=str(manifest_entry.get("game_name") or ""),
                    match_status="linked",
                    overwrite=True,
                )
            items = [
                {
                    "manifest_entry": manifest_entry,
                    "catalog_entry": game_mgr.get_catalog_game(args.game_id),
                    "override_entry": game_mgr._get_overrides(args.game_id),
                }
            ]
        else:
            items = [
                {
                    "manifest_entry": entry,
                    "catalog_entry": game_mgr.get_catalog_game(gid),
                    "override_entry": game_mgr._get_overrides(gid),
                }
                for gid, entry in game_mgr.manifest.items()
            ]

        if not items:
            logger.info("No manifest games found to link.")
            return

        resolved = meta_orch.resolve_links_batch(
            items,
            metadata_sources=getattr(self.config, "metadata_managers", None),
            media_sources=getattr(self.config, "media_managers", None),
            force_rederive=bool(getattr(args, "force_rederive", False)),
        )
        logger.info(f"Processed link records for {len(resolved)} game(s) in {game_mgr.source_id}.")

    def handle_launch(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Launch a single game by game ID."""
        if not game_mgr.launch_game(args.game_id):
            sys.exit(1)

    def handle_install(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Install one, missing, or all games, resolving targets from args or a config file."""
        kwargs: dict[str, Any] = {}
        if getattr(args, "target_dir", None):
            kwargs["target_root_dir"] = args.target_dir
        if getattr(args, "extra_args", None):
            kwargs["extra_args"] = args.extra_args

        game_ids = [args.game_id] if args.game_id else None

        self._get_game_orchestrator().run_batch_game_operation(
            game_mgr,
            "install_game",
            game_ids=game_ids,
            missing=args.missing,
            all_games=args.all,
            config_file=getattr(args, "config_file", None),
            **kwargs,
        )

    def handle_import(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Import unmanaged local game directories into the manifest."""
        targets = []

        if args.game_dir:
            if Path(args.game_dir).is_dir():
                targets.append(
                    {
                        "game_dir": args.game_dir,
                        "identifier": args.identifier,
                        "game_name": getattr(args, "game_name", None),
                    }
                )
            else:
                logger.error(f"Game directory not found: {args.game_dir}")
                return

        elif args.game_root_dir:
            if Path(args.game_root_dir).is_dir():
                targets.extend({"game_dir": str(path)} for path in Path(args.game_root_dir).iterdir() if path.is_dir())
            else:
                logger.error(f"Root directory not found: {args.game_root_dir}")
                return

        elif args.config_file:
            items = read_json(args.config_file) or []
            targets.extend(items)

        if not targets:
            logger.info("No games found to import")
            return

        logger.info(f"Processing {len(targets)} items for import...")
        for i, target in enumerate(targets):
            game_dir = target.get("game_dir")
            if not game_dir or not Path(game_dir).is_dir():
                logger.warning(f"  Skipping {game_dir}: Directory not found")
                continue

            logger.info(f"[{i + 1}/{len(targets)}] Importing {Path(game_dir).name}...")
            try:
                game_mgr.import_game(
                    game_dir,
                    **{k: v for k, v in target.items() if k != "game_dir" and v is not None},
                )
            except Exception as e:
                logger.error(f"Error importing {game_dir}: {e}")

    def handle_verify(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Verify file integrity for one or all games."""
        kwargs: dict[str, Any] = {}
        if getattr(args, "extra_args", None):
            kwargs["extra_args"] = args.extra_args

        if args.game_id:
            self._get_game_orchestrator().run_batch_game_operation(
                game_mgr,
                "verify_game",
                game_ids=[args.game_id],
                **kwargs,
            )
        else:
            game_mgr.verify_all_games(**kwargs)

    def handle_update(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Update game files for one, outdated, or all games, optionally applying explicit field updates."""
        updates = None
        if getattr(args, "updates", None):
            try:
                updates = json.loads(args.updates)
            except Exception:
                logger.warning("Invalid updates JSON")

        kwargs: dict[str, Any] = {"updates": updates}
        if getattr(args, "extra_args", None):
            kwargs["extra_args"] = args.extra_args

        game_ids = [args.game_id] if args.game_id else None

        self._get_game_orchestrator().run_batch_game_operation(
            game_mgr,
            "update_game",
            game_ids=game_ids,
            updated=args.updated,
            all_games=args.all,
            **kwargs,
        )

    def handle_move(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Move one or all game directories to a new root directory."""
        kwargs: dict[str, Any] = {"target_dir": args.target_dir}
        if getattr(args, "extra_args", None):
            kwargs["extra_args"] = args.extra_args

        game_ids = [args.game_id] if args.game_id else None

        self._get_game_orchestrator().run_batch_game_operation(
            game_mgr,
            "move_game",
            game_ids=game_ids,
            all_games=args.all,
            metadata_sources=getattr(self.config, "metadata_managers", None),
            media_sources=getattr(self.config, "media_managers", None),
            **kwargs,
        )

    def handle_remove(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Uninstall one or all games, optionally deleting files from disk."""
        kwargs: dict[str, Any] = {"delete_files": args.delete_files}

        if args.all and not args.force and not confirm("Are you sure you want to remove ALL items?"):
            logger.info("Cancelled")
            return

        game_ids = [args.game_id] if args.game_id else None

        self._get_game_orchestrator().run_batch_game_operation(
            game_mgr,
            "remove_game",
            game_ids=game_ids,
            all_games=args.all,
            **kwargs,
        )

    def handle_meta(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Download or import metadata and/or media for one, missing, or all games."""
        metadata_source = str(getattr(args, "metadata_source", None) or "").strip().lower()
        metadata_id = str(getattr(args, "metadata_id", None) or "").strip()
        media_source = str(getattr(args, "media_source", None) or "").strip().lower()
        media_id = str(getattr(args, "media_id", None) or "").strip()
        link_pairs = _parse_link_pairs(getattr(args, "link", None))
        if (metadata_source or metadata_id or media_source or media_id or link_pairs) and not args.game_id:
            raise ValueError(
                "--metadata-source, --metadata-id, --media-source, --media-id, and --link require --game-id."
            )

        game_orch = self._get_game_orchestrator()
        source_id = getattr(game_mgr, "source_id", "") or getattr(self.config, "source_id", "")
        metadata_only = bool(getattr(args, "metadata_only", False))
        media_only = bool(getattr(args, "media_only", False))
        caps = resolve_meta_capabilities(self.config)

        if not caps.has_any_meta:
            raise ValueError(f"Source '{source_id}' has no metadata_managers or media_managers configured.")
        if metadata_only and not caps.has_metadata:
            raise ValueError(f"Source '{source_id}' has no metadata_managers configured.")
        if media_only and not caps.has_media:
            raise ValueError(f"Source '{source_id}' has no media_managers configured.")

        if args.game_id and (metadata_source or metadata_id or media_source or media_id or link_pairs):
            manifest_entry = game_mgr.get_manifest_game(args.game_id)
            if metadata_source or media_source:
                pin_fields: dict[str, Any] = {}
                if metadata_source:
                    pin_fields["metadata_source"] = metadata_source
                if media_source:
                    pin_fields["media_source"] = media_source
                OverrideService.set_override(
                    source_id=source_id,
                    game_id=args.game_id,
                    overrides_dict=pin_fields,
                    game_mgr=None,
                    base_dir=self.config.base_dir,
                )
                game_mgr._overrides_data = None

            to_merge = dict(link_pairs)
            if metadata_id:
                eff_md_prov = (
                    metadata_source or str((manifest_entry or {}).get("metadata_source") or "").strip().lower()
                )
                if eff_md_prov and eff_md_prov not in to_merge:
                    to_merge[eff_md_prov] = metadata_id
            if media_id:
                eff_media_prov = media_source or str((manifest_entry or {}).get("media_source") or "").strip().lower()
                if eff_media_prov and eff_media_prov not in to_merge:
                    to_merge[eff_media_prov] = media_id
            if to_merge and manifest_entry and manifest_entry.get("global_id"):
                game_orch.get_meta_orchestrator().link_service.merge_links(
                    manifest_entry["global_id"],
                    to_merge,
                    source_id=source_id,
                    game_name=str(manifest_entry.get("game_name") or ""),
                    match_status="linked",
                    overwrite=True,
                )

        action = "meta_import_game" if args.import_meta else "meta_download_game"
        cfg_md = getattr(self.config, "metadata_managers", None)
        cfg_me = getattr(self.config, "media_managers", None)
        kwargs: dict[str, Any] = {
            "metadata_root_dir": getattr(args, "metadata_root_dir", None),
            "media_root_dir": getattr(args, "media_root_dir", None),
            "include_metadata": (not media_only) and caps.has_metadata,
            "include_media": (not metadata_only) and caps.has_media,
            "force_metadata": bool(getattr(args, "force_metadata", False)),
            "force_media": bool(getattr(args, "force_media", False)),
            "force_rederive": getattr(args, "force_rederive", False),
            "metadata_sources": list(cfg_md) if isinstance(cfg_md, (list, tuple)) else [],
            "media_sources": list(cfg_me) if isinstance(cfg_me, (list, tuple)) else [],
        }

        game_ids = [args.game_id] if args.game_id else None

        game_orch.run_batch_game_operation(
            game_mgr,
            action,
            game_ids=game_ids,
            missing=args.missing,
            all_games=args.all,
            **kwargs,
        )

    def handle_ignore(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Handle manually ignoring a game and re-syncing its manifest entry."""
        source_id = getattr(self.config, "source_id", "")
        entry = IgnoreService.add_manual_ignore(
            source_id=source_id,
            game_id=args.game_id,
            reason=args.reason,
            game_mgr=game_mgr,
            base_dir=self.config.base_dir,
        )
        logger.info(f"Ignored {source_id}:{args.game_id} ({entry.get('game_name')})")

    def handle_unignore(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Handle restoring an ignored game back to the manifest."""
        source_id = getattr(self.config, "source_id", "")
        success = IgnoreService.remove_manual_ignore(
            source_id=source_id,
            game_id=args.game_id,
            game_mgr=game_mgr,
            base_dir=self.config.base_dir,
        )
        if success:
            logger.info(f"Restored {source_id}:{args.game_id}")
        else:
            logger.warning(f"No manual ignore record found for {source_id}:{args.game_id}")

    def handle_clear_ignores(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Handle clearing ignore definitions for this source."""
        source_id = getattr(self.config, "source_id", "")
        duplicates_only = not args.all
        cleared = IgnoreService.clear_ignores(
            source_id=source_id,
            duplicates_only=duplicates_only,
            base_dir=self.config.base_dir,
            game_mgr=game_mgr,
        )
        logger.info(f"Cleared {cleared} ignore file(s) for {source_id} (duplicates_only={duplicates_only})")

    def handle_override(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Handle setting override fields and optional links for a game."""
        source_id = getattr(self.config, "source_id", "")
        fields: dict[str, Any] = {}
        for attr in (
            "game_name",
            "metadata_source",
            "media_source",
            *METADATA_LIST_FIELDS,
            "release_date",
            "critic_score",
            "community_score",
            "description",
            "application_path",
            "application_arguments",
        ):
            val = getattr(args, attr, None)
            if val is not None:
                if attr in METADATA_LIST_FIELDS:
                    allow_comma = attr not in ("developers", "publishers", "series")
                    cleaned_items = normalize_str_list(str(val), allow_comma=allow_comma)
                    if cleaned_items:
                        fields[attr] = cleaned_items
                elif attr in ("critic_score", "community_score"):
                    score = normalize_score(val)
                    if score is not None:
                        fields[attr] = score
                elif attr in ("metadata_source", "media_source"):
                    fields[attr] = str(val).strip().lower()
                else:
                    fields[attr] = val

        web_link_pairs = _parse_link_pairs(getattr(args, "web_link", None))
        if web_link_pairs:
            normalized_web = normalize_web_links(web_link_pairs)
            if normalized_web:
                fields["links"] = normalized_web

        manifest_entry = game_mgr.get_manifest_game(args.game_id)
        to_merge = dict(_parse_link_pairs(getattr(args, "link", None)))
        metadata_id = str(getattr(args, "metadata_id", None) or "").strip()
        if metadata_id:
            fallback_md = (manifest_entry or {}).get("metadata_source") or ""
            eff_md_prov = str(fields.get("metadata_source") or fallback_md).strip().lower()
            if eff_md_prov and eff_md_prov not in to_merge:
                to_merge[eff_md_prov] = metadata_id
        media_id = str(getattr(args, "media_id", None) or "").strip()
        if media_id:
            eff_media_prov = (
                str(fields.get("media_source") or (manifest_entry or {}).get("media_source") or "").strip().lower()
            )
            if eff_media_prov and eff_media_prov not in to_merge:
                to_merge[eff_media_prov] = media_id

        if not fields and not to_merge:
            logger.warning(
                "No override properties specified. Provide at least one flag "
                "(e.g. --game-name, --exe, --metadata-source, --media-source, --link)."
            )
            return

        if to_merge:
            global_id = str((manifest_entry or {}).get("global_id") or "").strip()
            if not global_id:
                logger.warning(f"Cannot set --link / provider ID for '{args.game_id}': no manifest global_id found.")
            else:
                LinkService(self.config.base_dir).merge_links(
                    global_id,
                    to_merge,
                    source_id=source_id,
                    game_name=str((manifest_entry or {}).get("game_name") or ""),
                    match_status="linked",
                    overwrite=True,
                )
                logger.info(f"Updated linked_ids for {source_id}:{args.game_id}: {to_merge}")

        if fields:
            res = OverrideService.set_override(
                source_id=source_id,
                game_id=args.game_id,
                overrides_dict=fields,
                game_mgr=game_mgr,
                base_dir=self.config.base_dir,
            )
            logger.info(f"Updated overrides for {source_id}:{args.game_id}: {res}")

    def handle_override_remove(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Handle removing overrides for a game and re-syncing its manifest entry."""
        source_id = getattr(self.config, "source_id", "")
        ok = OverrideService.remove_override(
            source_id=source_id,
            game_id=args.game_id,
            fields=args.field,
            game_mgr=game_mgr,
            base_dir=self.config.base_dir,
        )
        if ok:
            logger.info(f"Removed override for {source_id}:{args.game_id} (fields={args.field})")
        else:
            logger.warning(f"No override found for {source_id}:{args.game_id}")

    def handle_overrides_list(self, args: argparse.Namespace, game_mgr: BaseGameManager) -> None:
        """Handle listing all flat overrides for this source."""
        source_id = getattr(self.config, "source_id", "")
        overrides = OverrideService.get_overrides(source_id=source_id, base_dir=self.config.base_dir)
        if getattr(args, "json", False):
            print(json.dumps(overrides, indent=2))
            return

        if not overrides:
            print(f"No overrides configured for source '{source_id}'.")
            return

        print(f"Active overrides for '{source_id}' ({len(overrides)} total):")
        for gid, entry in sorted(overrides.items()):
            flat_items: list[str] = []
            for k, v in sorted(entry.items()):
                if k in ("metadata", "extras") and isinstance(v, dict):
                    for sub_k, sub_v in sorted(v.items()):
                        flat_items.append(f"{k}.{sub_k}={sub_v!r}")
                else:
                    flat_items.append(f"{k}={v!r}")
            ov_str = ", ".join(flat_items) if flat_items else "(no field overrides)"
            print(f"  [{gid}] {ov_str}")

    def run(self, handlers_module: Any = None, args: argparse.Namespace | None = None) -> None:
        """Parse arguments, resolve and dispatch to the appropriate handler."""
        args = args if args is not None else self.parser.parse_args()

        self._sanitize_args(args)

        handler = getattr(args, "handler", None)

        if not handler:
            handler_name = f"handle_{args.command.replace('-', '_')}"

            if handlers_module:
                if isinstance(handlers_module, dict):
                    handler = handlers_module.get(handler_name)
                else:
                    handler = getattr(handlers_module, handler_name, None)

            if not handler:
                handler = getattr(self, handler_name, None)

        if not handler:
            logger.error(f"No handler found for command: {args.command}")
            sys.exit(1)

        try:
            kwargs = {"args": args, "game_mgr": self.game_manager}

            sig = inspect.signature(handler)
            params = sig.parameters

            if self.meta_orchestrator and "meta_orchestrator" in params:
                kwargs["meta_orchestrator"] = self.meta_orchestrator

            handler(**kwargs)

        except Exception as e:
            logger.error(f"Execution failed: {e}")
            if os.getenv("DEBUG"):
                raise
            sys.exit(1)

    def _sanitize_args(self, args: argparse.Namespace) -> argparse.Namespace:
        """Strip surrounding quotes and normalize path values in parsed arguments."""
        for attr in [
            "game_id",
            "identifier",
            "game_dir",
            "game_root_dir",
            "target_dir",
            "metadata_root_dir",
            "media_root_dir",
            "config_file",
        ]:
            val = getattr(args, attr, None)
            if isinstance(val, str):
                val = val.strip('"').strip("'")
                if (
                    attr
                    in [
                        "game_dir",
                        "game_root_dir",
                        "target_dir",
                        "metadata_root_dir",
                        "media_root_dir",
                    ]
                    and val
                ):
                    val = str(Path(val).resolve())
                setattr(args, attr, val)

        return args
