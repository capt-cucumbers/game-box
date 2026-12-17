import argparse
import logging
import sys
from typing import Any

from dotenv import load_dotenv

from game_box.core.base.cli import BaseCLI
from game_box.core.base.config import resolve_meta_capabilities
from game_box.core.logger import setup_logger
from game_box.core.orchestrators.game import GameOrchestrator
from game_box.core.orchestrators.meta import MetaOrchestrator
from game_box.core.plugin import SourcePlugin
from game_box.core.registry import load_global_modules, load_registry
from game_box.core.utils import enable_ansi_utf8

load_dotenv()

enable_ansi_utf8()

logger = logging.getLogger(__name__)

BULK_COMMANDS = {"sync", "verify", "meta", "link"}


def get_extended_cli(plugin: SourcePlugin, meta_orchestrator: MetaOrchestrator | None = None) -> BaseCLI:
    """Initialize and fully extend the CLI with managers, MetaOrchestrator, and module extensions."""
    return plugin.initialize_cli(meta_orchestrator=meta_orchestrator or MetaOrchestrator())


def _collect_valid_global_ids(registry: dict[str, SourcePlugin]) -> set[str] | None:
    """Collect active global_ids across all enabled sources; abort cleanly on any load failure."""
    valid: set[str] = set()
    for source_id, plugin in registry.items():
        try:
            _, game_mgr = plugin.initialize_managers()
            for entry in game_mgr.manifest.values():
                if gid := str(entry.get("global_id") or "").strip():
                    valid.add(gid)
        except Exception as e:
            logger.error(f"Aborting link prune: failed loading manifest for '{source_id}': {e}")
            return None
    return valid


def _handle_bulk_link(
    registry: dict[str, SourcePlugin],
    extra_args: list[str],
    meta_orch: MetaOrchestrator,
) -> None:
    """Execute global link resolution and/or orphaned global_id pruning."""
    parser = argparse.ArgumentParser(prog="game-box link", description="Manage cross-source linked IDs")
    parser.add_argument("-g", "--game-id", help="Restrict link resolution to a matching game_id")
    parser.add_argument("--force-rederive", action="store_true", help="Clear derived links before resolving")
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Remove orphaned global_id records absent from all enabled source manifests",
    )
    link_args = parser.parse_args(extra_args)

    should_resolve = not link_args.prune or bool(link_args.game_id or link_args.force_rederive)
    if should_resolve:
        total_resolved = 0
        for source_id, plugin in registry.items():
            try:
                _, game_mgr = plugin.initialize_managers()
                items = [
                    {
                        "manifest_entry": entry,
                        "catalog_entry": game_mgr.get_catalog_game(gid),
                        "override_entry": game_mgr._get_overrides(gid),
                    }
                    for gid, entry in game_mgr.manifest.items()
                    if not link_args.game_id or gid == link_args.game_id
                ]
                if not items:
                    continue
                logger.info(f"Linking cross-source IDs for {plugin.source_name} ({len(items)} game(s))...")
                resolved = meta_orch.resolve_links_batch(
                    items,
                    metadata_sources=plugin.metadata_managers,
                    media_sources=plugin.media_managers,
                    force_rederive=link_args.force_rederive,
                )
                total_resolved += len(resolved)
            except Exception as e:
                logger.exception(f"Failed resolving links for '{source_id}': {e}")
        logger.info(f"Processed link records for {total_resolved} game(s) across {len(registry)} source(s).")

    if link_args.prune:
        valid_ids = _collect_valid_global_ids(registry)
        if valid_ids is None:
            sys.exit(1)
        removed = meta_orch.link_service.prune(valid_ids)
        logger.info(f"Pruned {len(removed)} orphaned link record(s) from data/linked_ids.json.")


def _handle_bulk_meta(
    registry: dict[str, SourcePlugin],
    extra_args: list[str],
    game_orch: GameOrchestrator,
) -> None:
    """Parse bulk meta target/mode/scope flags and run across configured sources."""
    parser = argparse.ArgumentParser(
        prog="game-box meta",
        description="Download or import metadata and/or media across enabled sources",
    )
    tg = parser.add_mutually_exclusive_group()
    tg.add_argument("--missing", action="store_true", help="Process only games missing metadata/media (Default)")
    tg.add_argument("--all", action="store_true", help="Process all manifest games")

    ag = parser.add_mutually_exclusive_group()
    ag.add_argument("--download-meta", action="store_true", help="Download metadata/media directly via providers")
    ag.add_argument(
        "--import-meta",
        dest="import_meta",
        action="store_true",
        help="Import existing !metadata.info / !media.info sidecars from disk",
    )

    sg = parser.add_mutually_exclusive_group()
    sg.add_argument("--metadata-only", action="store_true", help="Process only metadata (!metadata.info)")
    sg.add_argument("--media-only", action="store_true", help="Process only media (!media.info, Images/)")

    parser.add_argument("--force-metadata", action="store_true", help="Bypass cached raw provider metadata payloads")
    parser.add_argument("--force-media", action="store_true", help="Re-download and re-process raw media assets")
    meta_args = parser.parse_args(extra_args)

    include_metadata = not meta_args.media_only
    include_media = not meta_args.metadata_only
    has_supported_source = any(
        (include_metadata and caps.has_metadata) or (include_media and caps.has_media)
        for plugin in registry.values()
        for caps in (resolve_meta_capabilities(plugin),)
    )
    if not has_supported_source:
        logger.error("No enabled sources configure providers for the requested meta scope.")
        sys.exit(1)

    action = "meta_import_game" if meta_args.import_meta else "meta_download_game"
    kwargs: dict[str, Any] = {"missing": not meta_args.all}
    if meta_args.metadata_only or meta_args.media_only:
        kwargs["include_metadata"] = include_metadata
        kwargs["include_media"] = include_media
    if meta_args.force_metadata:
        kwargs["force_metadata"] = True
    if meta_args.force_media:
        kwargs["force_media"] = True
    game_orch.run_bulk_game_operation(registry, action, **kwargs)


def main() -> None:
    """Parse --source-id and command arguments then dispatch to the appropriate source CLI or bulk operation."""
    registry = load_registry()

    # Load global modules
    global_mods = [mod for mod_class in load_global_modules() if getattr(mod := mod_class(registry), "enabled", True)]
    bulk_commands = set(BULK_COMMANDS)

    pre_parser = argparse.ArgumentParser(
        description="Centralized Game Manager CLI",
        add_help=False,
    )
    pre_parser.add_argument(
        "--source-id",
        "-s",
        choices=list(registry.keys()),
        metavar="SOURCE_ID",
    )
    pre_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose (DEBUG) logging",
    )

    # Let global modules extend CLI arguments and bulk command lists
    for mod in global_mods:
        pre_parser = mod.extend_cli(pre_parser, bulk_commands) or pre_parser

    # Only extract leading source/verbose flags before the first subcommand so global
    # modules like `ignores -s <source_id>` keep their own --source-id/-s argument.
    raw_argv = sys.argv[1:]
    leading_end = 0
    while leading_end < len(raw_argv):
        tok = raw_argv[leading_end]
        if tok in ("-s", "--source-id"):
            leading_end = min(leading_end + 2, len(raw_argv))
        elif tok.startswith("--source-id=") or tok in ("-v", "--verbose"):
            leading_end += 1
        else:
            break

    pre_args, lead_remaining = pre_parser.parse_known_args(raw_argv[:leading_end])
    verbose_parser = argparse.ArgumentParser(add_help=False)
    verbose_parser.add_argument("--verbose", "-v", action="store_true")
    trail_args, trail_remaining = verbose_parser.parse_known_args(raw_argv[leading_end:])
    pre_args.verbose = bool(pre_args.verbose or trail_args.verbose)
    remaining = [*lead_remaining, *trail_remaining]

    setup_logger(verbose=pre_args.verbose)

    if not pre_args.source_id:
        command = remaining[0].lower() if remaining else None
        if command not in bulk_commands or "-h" in remaining or "--help" in remaining:
            print("Usage: python -m game_box.cli -s <source_id> <command> [options]")
            print(f"Supported bulk commands: {', '.join(sorted(bulk_commands))}\n")
            print("Sources:")
            for s, plugin in registry.items():
                print(f"  {s.ljust(12)} - {plugin.source_name}")
            sys.exit(0 if ("-h" in remaining or "--help" in remaining) else 1)

    meta_orch = MetaOrchestrator()
    game_orch = GameOrchestrator(meta_orchestrator=meta_orch)

    if not pre_args.source_id:
        command = remaining[0].lower()
        extra_args = remaining[1:]

        def get_managers_cb(source_id: str) -> tuple[Any, Any, MetaOrchestrator, None]:
            plugin = registry[source_id]
            source_cfg, game_mgr = plugin.initialize_managers()
            return source_cfg, game_mgr, meta_orch, None

        # Check if a global module handles the custom command
        for mod in global_mods:
            if mod.run_cli_command(command, extra_args, get_managers_cb):
                return

        if command == "sync":
            game_orch.run_bulk_game_operation(registry, "sync_game")
        elif command == "verify":
            game_orch.run_bulk_game_operation(registry, "verify_game")
        elif command == "meta":
            _handle_bulk_meta(registry, extra_args, game_orch)
        elif command == "link":
            _handle_bulk_link(registry, extra_args, meta_orch)
        else:
            print(f"Error: Bulk command '{command}' is not supported.")
            sys.exit(1)
        return

    source_id = pre_args.source_id.lower()
    plugin = registry[source_id]

    cli = get_extended_cli(plugin, meta_orchestrator=meta_orch)
    cli.game_orchestrator = game_orch

    cli.setup_commands()
    args = cli.parser.parse_args(remaining)
    cli.run(args=args)


if __name__ == "__main__":
    main()
