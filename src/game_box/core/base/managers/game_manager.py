import contextvars
import hashlib
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar

from game_box.core.base.config import BaseConfig
from game_box.core.base.models import (
    CONFIG_BAT_FILENAME,
    GAME_INFO_FILENAME,
    OVERRIDE_BOOL_ALL_FIELDS,
    CatalogGame,
    IgnoreEntry,
    ManifestGame,
    OverrideEntry,
    _as_bool,
    _as_opt_nonneg_int,
    normalize_asset_sources,
    normalize_catalog_data,
    normalize_ignores_data,
    normalize_manifest_data,
    normalize_overrides_data,
    reorder_manifest_game_keys,
)
from game_box.core.mixins.hooks import HookMixin
from game_box.core.protocols import IGameManager
from game_box.core.services.ignore_service import IgnoreService
from game_box.core.services.link_service import LinkService
from game_box.core.utils import (
    make_dir_if_none,
    now_iso,
    read_json,
    remove_dir_if_exists,
    split_cli_args,
    write_json,
    write_text_atomic,
)

logger = logging.getLogger(__name__)

_CANONICAL_STORE_LINK_TYPES: frozenset[str] = frozenset({"amazon", "epic", "gog", "steam", "xbox"})
_DEFER_AUTO_SYNC: contextvars.ContextVar[bool] = contextvars.ContextVar("defer_auto_sync", default=False)


@contextmanager
def defer_auto_sync() -> Iterator[None]:
    """Defer synchronous auto_sync inside BaseGameManager.__init__ within this context."""
    token = _DEFER_AUTO_SYNC.set(True)
    try:
        yield
    finally:
        _DEFER_AUTO_SYNC.reset(token)


class BaseGameManager(HookMixin, IGameManager):
    """Base class for Game Managers owning catalog, manifest, ignores, overrides, and install state."""

    GAME_INFO_FILENAME: ClassVar[str] = GAME_INFO_FILENAME
    CONFIG_BAT_FILENAME: ClassVar[str] = CONFIG_BAT_FILENAME

    DEFAULT_SKIP_EXES: ClassVar[frozenset[str]] = frozenset(
        {
            "rapidcrc.exe",
            "unins000.exe",
            "bssndrpt64.exe",
            "bugsplathd64.exe",
            "unitycrashhandler64.exe",
            "crashreport.exe",
            "crashreporter.exe",
            "start_protected_game.exe",
        }
    )

    SYSTEM_MANAGED_KEYS: ClassVar[set[str]] = {
        "platform_id",
        "platform_name",
        "source_id",
        "source_name",
        "game_id",
        "added_at",
        "updated_at",
    }
    GAME_INFO_RETAINED_KEYS: ClassVar[set[str]] = {"global_id", "game_version"}
    GAME_INFO_FIELDS: ClassVar[tuple[str, ...]] = (
        "global_id",
        "platform_id",
        "platform_name",
        "source_id",
        "source_name",
        "game_id",
        "game_name",
        "game_folder",
        "game_version",
    )
    SCALAR_OVERRIDE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "game_name",
            "metadata_source",
            "metadata_id",
            "media_source",
            "media_id",
            "application_path",
            "application_arguments",
            "config_app_path",
            "config_app_arguments",
            "dosbox_config_path",
            "dosbox_version_path",
            "is_favorite",
            "is_broken",
            "is_portable",
            "is_hidden",
            "use_dosbox",
            "status",
            "progress",
        }
    )

    def __init__(self, config: BaseConfig, *, run_auto_sync: bool = True) -> None:
        self.config = config
        self._init_hooks()

        self.game_info_filename: str = self.GAME_INFO_FILENAME
        self.config_bat_filename: str = self.CONFIG_BAT_FILENAME

        self.platform_id: str = str(getattr(config, "platform_id", "") or "")
        self.platform_name: str = str(getattr(config, "platform_name", "") or "")
        self.source_id: str = str(getattr(config, "source_id", "") or "")
        self.source_name: str = str(getattr(config, "source_name", "") or "")

        raw_base = getattr(config, "base_dir", "")
        self.base_dir: Path = Path(raw_base) if raw_base else Path(".")
        self.catalog_path: Path | None = getattr(config, "catalog_path", None)
        self.manifest_path: Path | None = getattr(config, "manifest_path", None)
        self.ignores_path: Path | None = getattr(config, "ignores_path", None)
        self.overrides_path: Path | None = getattr(config, "overrides_path", None)
        self.default_game_root_dir: Path | str | None = getattr(config, "default_game_root_dir", None)

        self._auth: Any = None
        self._link_service: LinkService | None = getattr(config, "link_service", None)

        should_auto_sync = run_auto_sync and not _DEFER_AUTO_SYNC.get()
        self._data_lock: threading.RLock = threading.RLock()
        self._defer_catalog_build: bool = not should_auto_sync
        self._catalog_data: dict[str, CatalogGame] | None = None
        self._catalog_build_checked: bool = False
        self._manifest_data: dict[str, ManifestGame] | None = None
        self._ignores_data: dict[str, IgnoreEntry] | None = None
        self._overrides_data: dict[str, OverrideEntry] | None = None

        self.prompt_callback: Callable[[str], Any] = input
        self.confirm_callback: Callable[[str], Any] = input

        self._configure(config)

        if should_auto_sync and getattr(config, "auto_sync", False):
            self.sync_manifest(force_reload=True)

    def _configure(self, config: Any) -> None:
        """Template hook for subclasses to set source fields, auth, and register hooks before auto_sync."""
        return None

    def _confirm_action(self, prompt: str) -> bool:
        """Invoke confirm_callback and return False when declined, cancelled, or timed out (None)."""
        try:
            response = self.confirm_callback(prompt)
        except EOFError:
            return False
        if response is None or response is False:
            return False
        if isinstance(response, str):
            normalized = response.strip().lower()
            return normalized not in {"n", "no", "false", "0", "cancel", "abort", "q", "quit"}
        return bool(response)

    # -- Properties --

    @property
    def auth(self) -> Any:
        """Return the active auth provider instance."""
        return self._auth

    @auth.setter
    def auth(self, value: Any) -> None:
        """Set the active auth provider instance."""
        self._auth = value

    @property
    def link_service(self) -> LinkService:
        """Return the active LinkService owning data/linked_ids.json."""
        if self._link_service is None:
            self._link_service = LinkService(base_dir=self.base_dir)
        return self._link_service

    @link_service.setter
    def link_service(self, value: LinkService) -> None:
        """Inject a LinkService instance."""
        self._link_service = value

    def _get_data_lock(self) -> threading.RLock:
        """Return the instance lock protecting manifest and catalog cache swaps."""
        lock = getattr(self, "_data_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._data_lock = lock
        return lock

    @property
    def catalog(self) -> dict[str, CatalogGame]:
        """Source catalog games database mapping."""
        return self._get_catalog_data()

    @property
    def manifest(self) -> dict[str, ManifestGame]:
        """Managed game manifest database mapping."""
        with self._get_data_lock():
            return dict(self._get_manifest_data())

    @property
    def ignores(self) -> dict[str, IgnoreEntry]:
        """Game IDs excluded from this source catalog and manifest."""
        if self._ignores_data is None:
            merged: dict[str, Any] = {}
            if self.source_id:
                merged.update(IgnoreService.get_ignores(self.source_id, base_dir=self.base_dir))
            if self.ignores_path:
                ign_path = Path(self.ignores_path)
                default_man_path = (self.base_dir / "ignores" / f"{self.source_id}.json") if self.source_id else None
                if ign_path.is_file() and (default_man_path is None or ign_path != default_man_path):
                    merged.update(normalize_ignores_data(read_json(ign_path, default={})))
            self._ignores_data = merged  # type: ignore[assignment]
        return self._ignores_data

    @property
    def overrides(self) -> dict[str, OverrideEntry]:
        """Manual flat game overrides keyed by game_id."""
        if self._overrides_data is None:
            raw = read_json(self.overrides_path, default={}) if self.overrides_path else {}
            self._overrides_data = normalize_overrides_data(raw)  # type: ignore[assignment]
        return self._overrides_data

    # -- Shared Discovery & Identity Helpers --

    @staticmethod
    def generate_game_id(game_name: str, game_folder: str, source_id: str) -> str:
        """Build a deterministic <slug>-<8hex> game_id unique per (source_id, folder)."""
        raw_title = (game_name or game_folder or "").strip().lower()
        slug = re.sub(r"[^a-z0-9]+", "-", raw_title).strip("-")[:64] or "game"
        norm_source = (source_id or "").strip().lower()
        norm_folder = (game_folder or "").strip().lower()
        digest = hashlib.sha256(f"{norm_source}:{norm_folder}".encode()).hexdigest()[:8]
        return f"{slug}-{digest}"

    @staticmethod
    def clean_folder_title(folder_name: str) -> str:
        """Convert a directory name into a human-readable title."""
        return re.sub(r"\s+", " ", (folder_name or "").replace("_", " ")).strip() or folder_name

    @classmethod
    def detect_launcher_rel_path(
        cls,
        game_dir: str | Path | None,
        extra_skip_exes: Iterable[str] | None = None,
    ) -> str | None:
        """Detect the most likely launch executable path relative to game_dir."""
        if not game_dir:
            return None

        p_dir = Path(game_dir)
        if not p_dir.is_dir():
            return None

        skip = set(cls.DEFAULT_SKIP_EXES)
        if extra_skip_exes:
            skip.update(name.strip().lower() for name in extra_skip_exes if name and name.strip())

        def is_skipped(exe_path: Path) -> bool:
            return exe_path.name.lower() in skip

        dosbox_path = p_dir / "DOSBOX" / "DOSBox.exe"
        if dosbox_path.exists() and not is_skipped(dosbox_path):
            return "./" + dosbox_path.relative_to(p_dir).as_posix()

        scummvm_path = p_dir / "ScummVM" / "scummvm.exe"
        if scummvm_path.exists() and not is_skipped(scummvm_path):
            return "./" + scummvm_path.relative_to(p_dir).as_posix()

        root_exes = [exe for exe in p_dir.glob("*.exe") if exe.is_file() and not is_skipped(exe)]
        if root_exes:
            largest_root = max(root_exes, key=lambda x: x.stat().st_size if x.exists() else 0)
            return "./" + largest_root.relative_to(p_dir).as_posix()

        sub_exes = [
            exe for exe in p_dir.rglob("*.exe") if exe.parent != p_dir and exe.is_file() and not is_skipped(exe)
        ]
        if sub_exes:
            largest_sub = max(sub_exes, key=lambda x: x.stat().st_size if x.exists() else 0)
            return "./" + largest_sub.relative_to(p_dir).as_posix()

        return None

    @staticmethod
    def read_steam_appid_hint(folder_path: str | Path | None) -> str:
        """Read a numeric Steam AppID from steam_appid.txt inside folder_path when present."""
        if not folder_path:
            return ""
        appid_file = Path(folder_path) / "steam_appid.txt"
        if not appid_file.is_file():
            return ""
        try:
            text = appid_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""
        first_token = text.split()[0] if text else ""
        return first_token if first_token.isdigit() else ""

    @staticmethod
    def scan_root_folders(root_dirs: Iterable[str | Path] | None) -> dict[str, Path]:
        """Scan configured root directories and return top-level game folders keyed by name."""
        folders: dict[str, Path] = {}
        if not root_dirs:
            return folders

        for root in root_dirs:
            if not root:
                continue
            root_path = Path(root)
            if not root_path.is_dir():
                continue
            for entry in sorted(root_path.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir() and entry.name not in folders:
                    folders[entry.name] = entry
        return folders

    def resolve_folder_identity(
        self,
        folder_path: Path,
        default_name: str = "",
        seen_ids: set[str] | None = None,
    ) -> tuple[str, str, dict[str, str]]:
        """Resolve (game_id, game_name, hints) for a game directory, honoring valid !game.info IDs."""
        clean_name = default_name.strip() if default_name else self.clean_folder_title(folder_path.name)
        info = self._read_game_info(str(folder_path))
        info_source = str(info.get("source_id") or "").strip()
        info_game_id = str(info.get("game_id") or "").strip()

        if info_game_id and info_source == self.source_id and (seen_ids is None or info_game_id not in seen_ids):
            game_id = info_game_id
        else:
            game_id = self.generate_game_id(clean_name, folder_path.name, self.source_id)

        if seen_ids is not None:
            seen_ids.add(game_id)

        hints: dict[str, str] = {}
        if steam_hint := self.read_steam_appid_hint(folder_path):
            hints["steam"] = steam_hint

        return game_id, clean_name, hints

    # -- Catalog & Manifest Queries --

    def get_catalog_game(self, identifier: str) -> CatalogGame | None:
        """Retrieve a catalog game record by game_id or folder name."""
        catalog_data = self._get_catalog_data()
        ident = str(identifier)

        if ident in catalog_data:
            return catalog_data[ident]

        for game in catalog_data.values():
            extras = game.get("extras") or {}
            if extras.get("source_folder") == ident or game.get("game_folder") == ident:
                return game

        return None

    def get_catalog_games(self) -> list[CatalogGame]:
        """Return all catalog game records."""
        return list(self._get_catalog_data().values())

    def get_catalog_game_ids(self) -> list[str]:
        """Return all game_ids in the source catalog."""
        return list(self._get_catalog_data().keys())

    def get_catalog_game_folders(self) -> list[str]:
        """Return all game folder names in the source catalog."""
        folders: list[str] = []
        for game in self._get_catalog_data().values():
            folder = game.get("game_folder") or (game.get("extras") or {}).get("source_folder")
            if folder:
                folders.append(folder)
        return folders

    def get_manifest_game(self, identifier: str) -> ManifestGame | None:
        """Retrieve a manifest game record by game_id or folder name."""
        manifest_data = self._get_manifest_data()
        ident = str(identifier)

        if ident in manifest_data:
            return manifest_data[ident]

        for game in manifest_data.values():
            extras = game.get("extras") or {}
            if game.get("game_folder") == ident or extras.get("source_folder") == ident:
                return game

        return None

    def get_manifest_games(self) -> list[ManifestGame]:
        """Return all manifest game records."""
        return list(self.manifest.values())

    def get_manifest_game_ids(self) -> list[str]:
        """Return all game_ids in the game manifest."""
        return list(self.manifest.keys())

    def get_manifest_game_folders(self) -> list[str]:
        """Return all game folder names in the game manifest."""
        return [g["game_folder"] for g in self.get_manifest_games() if g.get("game_folder")]

    def _is_ignored(self, game_id: str) -> bool:
        """Check whether a game_id is ignored for this source_id."""
        if not self.ignores:
            return False
        return str(game_id) in self.ignores

    def _get_overrides(self, game_id: str) -> dict[str, Any]:
        """Retrieve flat manual overrides for game_id."""
        if not game_id:
            return {}
        entry = self.overrides.get(str(game_id))
        return dict(entry) if isinstance(entry, dict) else {}

    def _get_display_name(self, game_id: str) -> str:
        """Determine the most legible title for log output."""
        if (manifest_game := self.get_manifest_game(game_id)) and (title := manifest_game.get("game_name")):
            return f"'{title}' ({game_id})"
        if catalog_game := self.get_catalog_game(game_id):
            display_id = catalog_game.get("game_id", game_id)
            if title := catalog_game.get("game_name"):
                return f"'{title}' ({display_id})"
        return f"Unknown ({game_id})"

    def _resolve_effective_game_name(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None = None,
        manifest_game: dict[str, Any] | None = None,
        fallback_name: str | None = None,
    ) -> str:
        """Resolve display title: overrides.game_name > manifest.metadata.title > catalog.game_name."""
        overrides = self._get_overrides(game_id)
        if override_name := str(overrides.get("game_name") or "").strip():
            return override_name

        metadata = (manifest_game or {}).get("metadata") or {}
        if isinstance(metadata, dict) and (meta_title := str(metadata.get("title") or "").strip()):
            return meta_title

        if catalog_game and (cat_name := str(catalog_game.get("game_name") or "").strip()):
            return cat_name

        if fallback_name and fallback_name.strip():
            return fallback_name.strip()

        if manifest_game and (man_name := str(manifest_game.get("game_name") or "").strip()):
            return man_name

        return "Unknown"

    def _read_matching_game_info(self, game_dir: str | Path | None, game_id: str | None = None) -> dict[str, Any]:
        """Read !game.info only if it belongs to this source_id (and optional game_id)."""
        info = self._read_game_info(str(game_dir) if game_dir else None)
        if not info:
            return {}
        info_source = str(info.get("source_id") or "").strip()
        if info_source and self.source_id and info_source != self.source_id:
            return {}
        info_id = str(info.get("game_id") or "").strip()
        if game_id and info_id and info_id != str(game_id):
            return {}
        return info

    def _resolve_global_id(
        self,
        game_id: str,
        game_dir: str | Path | None = None,
        manifest_game: dict[str, Any] | None = None,
    ) -> str:
        """Resolve stable global_id: !game.info -> existing manifest -> LinkService -> new uuid4."""
        info = self._read_matching_game_info(game_dir, game_id=game_id)
        if info_gid := str(info.get("global_id") or "").strip():
            return info_gid

        existing = manifest_game or self.get_manifest_game(game_id)
        if existing and (existing_gid := str(existing.get("global_id") or "").strip()):
            return existing_gid

        if (
            self.source_id
            and (link_rec := self.link_service.find_by_source_game(self.source_id, str(game_id)))
            and (link_gid := str(link_rec.get("global_id") or "").strip())
        ):
            return link_gid

        return str(uuid.uuid4())

    def _collect_link_hints(self, game_id: str, catalog_game: dict[str, Any] | None) -> dict[str, str]:
        """Collect provider ID hints from catalog entry and canonical store types."""
        hints: dict[str, str] = {}
        if catalog_game and isinstance(catalog_game.get("hints"), dict):
            for k, v in catalog_game["hints"].items():
                if k and v:
                    hints[str(k).strip().lower()] = str(v).strip()

        if self.source_id in _CANONICAL_STORE_LINK_TYPES and self.source_id not in hints:
            hints[self.source_id] = str(game_id)

        return hints

    def _seed_link_record(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None,
        manifest_game: dict[str, Any] | None,
    ) -> None:
        """Seed LinkService offline without overwriting existing linked IDs."""
        if not manifest_game or not self.source_id or not game_id:
            return
        global_id = str(manifest_game.get("global_id") or "").strip()
        if not global_id:
            return
        hints = self._collect_link_hints(game_id, catalog_game)
        self.link_service.seed_from_game(
            global_id=global_id,
            source_id=self.source_id,
            game_id=str(game_id),
            game_name=str(manifest_game.get("game_name") or (catalog_game or {}).get("game_name") or ""),
            hints=hints or None,
        )

    # -- General Management Methods --

    def authenticate(self) -> bool:
        """Authenticate this game manager's platform source."""
        if self.auth:
            return bool(self.auth.authenticate(self.prompt_callback))
        return False

    def sync_game(self, game_id: str, force_reload: bool = False) -> bool:
        """Synchronize a single game's manifest entry against catalog and disk state."""
        if not self._ensure_authorized():
            logger.warning(f"Authorization check failed for {self.source_name}; skipping single-game sync")
            return False

        logger.info(f"Synchronizing {self.source_name} manifest state for game: {game_id}...")

        if force_reload:
            self._get_catalog_data(force_reload=True)
            self._get_manifest_data(force_reload=True)

        catalog_game = self.get_catalog_game(game_id)
        manifest_game = self.get_manifest_game(game_id)

        if not catalog_game and not manifest_game:
            logger.warning(f"Game not found in {self.source_name} catalog or manifest: {game_id}")
            return False

        installed_info = self._scan_installed_game(game_id)
        updated = self._reconcile_sync_item(game_id, catalog_game, installed_info, save_manifest=False)
        self._save_manifest_data()

        with self.link_service.batch():
            self._seed_link_record(game_id, catalog_game, self.get_manifest_game(game_id))

        display_name = self._get_display_name(game_id)
        logger.info(f"Successfully synced {display_name}")
        return updated

    def sync_manifest(self, force_reload: bool = False) -> None:
        """Synchronize the game manifest with current catalog and installed status."""
        if not self._ensure_authorized():
            logger.warning(f"Authorization check failed for {self.source_name}; skipping sync")
            return

        logger.info(f"Synchronizing {self.source_name} manifest state...")

        catalog_data = self._get_catalog_data(force_reload=force_reload)
        manifest_data = self._get_manifest_data(force_reload=force_reload)
        installed_games = self._scan_installed_games()

        installed_by_folder = {
            info["game_folder"]: info for info in installed_games.values() if info.get("game_folder")
        }
        installed_by_id = {str(info["game_id"]): info for info in installed_games.values() if info.get("game_id")}

        processed_ids: set[str] = set()
        processed_folders: set[str] = set()

        # Pass 1: Reconcile known catalog & manifest entries
        all_ids = sorted(catalog_data.keys() | manifest_data.keys())
        total_items = len(all_ids)
        for idx, game_id in enumerate(all_ids):
            catalog_game = catalog_data.get(game_id)
            manifest_game = manifest_data.get(game_id)

            game_folder = (manifest_game or {}).get("game_folder") or (catalog_game or {}).get("game_folder")
            installed_info = (
                installed_games.get(game_id)
                or installed_by_id.get(game_id)
                or (installed_by_folder.get(game_folder) if game_folder else None)
            )

            display_name = self._get_display_name(game_id)
            logger.info(f"  [{idx + 1}/{total_items}] Syncing {display_name}...")

            self._reconcile_sync_item(game_id, catalog_game, installed_info, save_manifest=False)
            processed_ids.add(game_id)

            if installed_info and installed_info.get("game_folder"):
                processed_folders.add(installed_info["game_folder"])

        # Pass 2: Orphaned installed folders not matched in Pass 1
        orphan_folders = sorted(installed_by_folder.keys() - processed_folders)
        for idx, folder_name in enumerate(orphan_folders):
            info = installed_by_folder[folder_name]
            catalog_game = self.get_catalog_game(folder_name)
            orphan_id = (
                str(info.get("game_id") or "").strip()
                or (str(catalog_game["game_id"]) if catalog_game and catalog_game.get("game_id") else "")
                or (
                    self.generate_game_id(
                        str(info.get("game_name") or self.clean_folder_title(folder_name)),
                        folder_name,
                        self.source_id,
                    )
                    if self.source_id
                    else folder_name
                )
            )

            if self._is_ignored(orphan_id):
                continue

            if orphan_id not in processed_ids:
                display_name = self._get_display_name(orphan_id)
                logger.info(f"  [Orphan {idx + 1}/{len(orphan_folders)}] Syncing {display_name}...")
                self._reconcile_sync_item(orphan_id, catalog_game, info, save_manifest=False)
                processed_ids.add(orphan_id)

        # Pass 3: Prune ignored or absent non-reconciled games from manifest
        catalog_build_failed = bool(getattr(self, "_last_catalog_build_failed", False))
        if catalog_build_failed:
            logger.warning(
                f"Catalog rebuild failed/unreachable for {self.source_name}; "
                "preserving existing manifest entries instead of pruning."
            )
        with self._get_data_lock():
            manifest_data = self._get_manifest_data(force_reload=False)
            for game_id, _manifest_game in list(manifest_data.items()):
                display_name = self._get_display_name(game_id)
                if self._is_ignored(game_id):
                    logger.info(f"  [Ignored] Pruning {display_name} from manifest...")
                    del manifest_data[game_id]
                elif not catalog_build_failed and game_id not in catalog_data and game_id not in processed_ids:
                    logger.info(f"  [Missing] Pruning {display_name} from manifest...")
                    del manifest_data[game_id]

            self._manifest_data = manifest_data
            manifest_snapshot = dict(manifest_data)
        self._save_manifest_data()

        with self.link_service.batch():
            for game_id, manifest_game in manifest_snapshot.items():
                self._seed_link_record(game_id, catalog_data.get(game_id), manifest_game)

        logger.info(f"Sync complete for {self.source_name}. (Processed: {len(processed_ids)})")
        self._fire_hooks("post_sync_manifest", self)

    def _scan_installed_game(self, game_id: str) -> dict[str, Any] | None:
        """Scan installation directories to get status of a single game."""
        installed = self._scan_installed_games()
        if res := (installed.get(game_id) or installed.get(str(game_id))):
            return res

        for info in installed.values():
            if str(info.get("game_id") or "") == str(game_id):
                return info

        game = self.get_manifest_game(game_id) or self.get_catalog_game(game_id) or {}
        folder = game.get("game_folder") or (Path(game["game_dir"]).name if game.get("game_dir") else None)
        return installed.get(folder) if folder else None

    def _scan_installed_games(self) -> dict[str, Any]:
        """Override point returning discovered local installations."""
        return {}

    def _reconcile_sync_item(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None,
        installed_info: dict[str, Any] | None,
        save_manifest: bool = True,
    ) -> bool:
        """Reconcile a single manifest entry against catalog, overrides, and disk info."""
        manifest_game = self.get_manifest_game(game_id)
        game_dir_hint = (installed_info or {}).get("game_dir") or (manifest_game or {}).get("game_dir")

        if manifest_game is None:
            initial_name = self._resolve_effective_game_name(
                game_id,
                catalog_game=catalog_game,
                fallback_name=(installed_info or {}).get("game_name"),
            )
            manifest_game = self._create_manifest_game(
                game_id,
                game_name=initial_name,
                game_dir=game_dir_hint,
                catalog_game=catalog_game,
                save_manifest=save_manifest,
            )
            if not manifest_game:
                return False

        state_updates = (
            self._get_install_state_fields(
                game_id,
                updates=installed_info,
                catalog_game=catalog_game,
                manifest_game=manifest_game,
            )
            if installed_info
            else self._get_uninstall_state_fields(
                game_id,
                catalog_game=catalog_game,
                manifest_game=manifest_game,
            )
        )

        effective_name = self._resolve_effective_game_name(
            game_id,
            catalog_game=catalog_game,
            manifest_game=manifest_game,
            fallback_name=(installed_info or {}).get("game_name"),
        )
        if effective_name:
            state_updates["game_name"] = effective_name

        updated = self._update_manifest_game(
            manifest_game,
            updates=state_updates,
            preserve_keys=True,
            write_sidecars=bool(installed_info),
            save_manifest=save_manifest,
        )
        return updated is not None

    # -- Game Management Methods --

    def launch_game(self, game_id: str, **kwargs: Any) -> bool:
        """Launch an installed game using its configured executable or URI."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        display_name = self._get_display_name(game_id)
        logger.info(f"Launching {display_name}...")

        app_path = manifest_game.get("application_path")
        app_args = manifest_game.get("application_arguments", "")

        if not app_path:
            logger.error(f"No application launch path defined for {display_name}")
            return False

        game_dir = manifest_game.get("game_dir")
        if game_dir and not Path(app_path).is_absolute() and not (":" in app_path or app_path.startswith("\\\\")):
            resolved_path = str(Path(game_dir, app_path).resolve())
        else:
            resolved_path = app_path

        for app in manifest_game.get("addl_apps", []):
            if app.get("auto_run_before"):
                self._run_additional_app(app, game_dir, wait=True)

        try:
            argv = [str(resolved_path), *split_cli_args(app_args)]
            proc = subprocess.Popen(argv, cwd=game_dir or str(Path(resolved_path).parent), shell=False)

            after_apps = [app for app in manifest_game.get("addl_apps", []) if app.get("auto_run_after")]
            if after_apps:

                def wait_and_run_after() -> None:
                    proc.wait()
                    for app in after_apps:
                        self._run_additional_app(app, game_dir, wait=bool(app.get("wait_for_exit", False)))

                threading.Thread(target=wait_and_run_after, daemon=True).start()

            return True
        except Exception as e:
            logger.error(f"Failed to launch game {display_name}: {e}")
            return False

    def install_game(
        self,
        game_id: str,
        target_root_dir: str | Path | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Install a game by firing the do_install hook and syncing the manifest."""
        if not (catalog_game := self.get_catalog_game(game_id)):
            logger.error(f"Game not found in catalog: {game_id}")
            return None

        if not (game_name := catalog_game.get("game_name")):
            logger.error(f"Game name undefined in catalog: {game_id}")
            return None

        manifest_game = self.get_manifest_game(game_id)
        if manifest_game and manifest_game.get("is_installed"):
            logger.error(f"Game already marked as installed: {game_id}")
            return None

        resolved_root = target_root_dir or self.default_game_root_dir
        if not resolved_root:
            logger.error("No target_root_dir or default_game_root_dir configured for installation.")
            return None

        display_name = self._get_display_name(game_id)
        logger.info(f"Installing {display_name}...")

        target_root_str = str(Path(resolved_root).resolve())
        make_dir_if_none(target_root_str)

        result: dict[str, Any] = {}
        self._fire_hooks("do_install", game_id, catalog_game, target_root_str, extra_args, result)
        if result.get("error") or not result.get("installed_info"):
            logger.error(result.get("error") or f"Install hook produced no result for {display_name}")
            return None

        installed_info = result["installed_info"]
        inst_game_dir = installed_info.get("game_dir")
        if not inst_game_dir or not Path(inst_game_dir).exists():
            logger.error(f"Failed to verify installation for {display_name}")
            return None

        if not manifest_game:
            manifest_game = self._create_manifest_game(
                game_id,
                game_name=game_name,
                game_dir=inst_game_dir,
                catalog_game=catalog_game,
            )
            if not manifest_game:
                logger.error(f"Failed to create manifest entry for {display_name}")
                return None

        write_sidecars = bool(kwargs.get("write_sidecars", True))
        state_updates = self._get_install_state_fields(
            game_id,
            updates=installed_info,
            catalog_game=catalog_game,
            manifest_game=manifest_game,
            force_size_refresh=True,
        )
        installed = self._update_manifest_game(manifest_game, updates=state_updates, write_sidecars=write_sidecars)
        if not installed:
            logger.error(f"Failed to update manifest entry for {display_name}")
            return None

        self._seed_link_record(game_id, catalog_game, installed)
        logger.info(f"Successfully installed {display_name}")
        return installed

    def import_game(
        self,
        game_dir: str | Path,
        identifier: str | None = None,
        game_name: str | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Import an existing game directory by firing do_import and syncing the manifest."""
        if not game_dir or not Path(game_dir).exists():
            logger.error(f"Game directory not found: {game_dir}")
            return None

        game_folder = Path(game_dir).name
        if not (catalog_game := self.get_catalog_game(identifier or game_folder)):
            logger.error(f"Game not found in catalog: {identifier or game_folder}")
            return None

        if not (game_id := catalog_game.get("game_id")):
            logger.error(f"Game identifier undefined in catalog: {identifier or game_folder}")
            return None

        resolved_name = catalog_game.get("game_name") or game_name
        if not resolved_name:
            logger.error(f"Game name undefined in catalog: {game_id}")
            return None

        if self.get_manifest_game(game_id):
            logger.error(f"Game already in manifest: {game_id}")
            return None

        display_name = self._get_display_name(game_id)
        logger.info(f"Importing {display_name} from {game_dir}...")

        result: dict[str, Any] = {"installed_info": {"game_dir": str(game_dir)}}
        self._fire_hooks("do_import", game_id, str(game_dir), catalog_game, extra_args, result)
        if result.get("error"):
            logger.error(result["error"])
            return None

        installed_info = result.get("installed_info") or {}
        inst_game_dir = installed_info.get("game_dir", str(game_dir))
        if not inst_game_dir or not Path(inst_game_dir).exists():
            logger.error(f"Failed to verify import for {display_name}")
            return None

        manifest_game = self._create_manifest_game(
            game_id,
            game_name=resolved_name,
            game_dir=inst_game_dir,
            catalog_game=catalog_game,
        )
        if not manifest_game:
            logger.error(f"Failed to create manifest entry for {display_name}")
            return None

        state_updates = self._get_install_state_fields(
            game_id,
            updates=installed_info,
            catalog_game=catalog_game,
            manifest_game=manifest_game,
        )
        imported = self._update_manifest_game(manifest_game, updates=state_updates)
        if not imported:
            logger.error(f"Failed to update manifest entry for {display_name}")
            return None

        self._seed_link_record(game_id, catalog_game, imported)
        logger.info(f"Successfully imported {display_name}")
        return imported

    def verify_game(
        self,
        game_id: str,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Verify an installed game by firing do_verify and syncing the manifest."""
        if not (catalog_game := self.get_catalog_game(game_id)):
            logger.error(f"Game not found in catalog: {game_id}")
            return None

        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return None

        game_dir = manifest_game.get("game_dir")
        if not game_dir or not Path(game_dir).exists():
            logger.error(f"Game directory missing for verification: {game_id}")
            self._update_manifest_game(manifest_game, updates={"is_broken": True})
            return None

        display_name = self._get_display_name(game_id)
        logger.info(f"Verifying {display_name}...")

        result: dict[str, Any] = {"installed_info": {"game_dir": game_dir}}
        self._fire_hooks("do_verify", game_id, manifest_game, extra_args, result)
        if result.get("error"):
            logger.error(result["error"])
            self._update_manifest_game(manifest_game, updates={"is_broken": True})
            return None

        installed_info = result.get("installed_info") or {"game_dir": game_dir}
        state_updates = self._get_install_state_fields(
            game_id,
            updates=installed_info,
            catalog_game=catalog_game,
            manifest_game=manifest_game,
            force_size_refresh=True,
        )
        state_updates["is_broken"] = False
        verified = self._update_manifest_game(manifest_game, updates=state_updates)
        if not verified:
            logger.error(f"Failed to update manifest entry for {display_name}")
            return None

        logger.info(f"Successfully verified {display_name}")
        return verified

    def update_game(
        self,
        game_id: str,
        updates: dict[str, Any] | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Update an installed game by firing do_update and syncing the manifest."""
        if not (catalog_game := self.get_catalog_game(game_id)):
            logger.error(f"Game not found in catalog: {game_id}")
            return None

        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return None

        display_name = self._get_display_name(game_id)
        logger.info(f"Updating {display_name}...")

        result: dict[str, Any] = {}
        self._fire_hooks("do_update", game_id, catalog_game, manifest_game, extra_args, result)
        if result.get("error"):
            logger.error(result["error"])
            return None

        installed_info = result.get("installed_info") or {"game_dir": manifest_game.get("game_dir")}
        if updates:
            installed_info.update(updates)

        inst_game_dir = installed_info.get("game_dir")
        if not inst_game_dir or not Path(inst_game_dir).exists():
            logger.error(f"Failed to verify installation for {display_name}")
            return None

        state_updates = self._get_install_state_fields(
            game_id,
            updates=installed_info,
            catalog_game=catalog_game,
            manifest_game=manifest_game,
            force_size_refresh=True,
        )
        updated = self._update_manifest_game(manifest_game, updates=state_updates)
        if not updated:
            logger.error(f"Failed to update manifest entry for {display_name}")
            return None

        logger.info(f"Successfully updated {display_name}")
        return updated

    def move_game(
        self,
        game_id: str,
        target_root_dir: str | Path,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> bool:
        """Move game directory to target_root_dir, fire do_move, and update manifest."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        if not (game_dir := manifest_game.get("game_dir")):
            logger.error(f"Game directory undefined in manifest: {game_id}")
            return False

        if not (game_folder := manifest_game.get("game_folder")):
            logger.error(f"Game folder undefined in manifest: {game_id}")
            return False

        if not Path(game_dir).exists():
            logger.error(f"Source game directory not found: {game_dir}")
            return False

        resolved_root = str(Path(target_root_dir).resolve())
        target_game_dir = str(Path(resolved_root, game_folder))

        if str(Path(game_dir).resolve()).lower() == str(Path(target_game_dir).resolve()).lower():
            logger.warning(f"Source and destination are the same: {target_game_dir}")
            return True

        if Path(target_game_dir).exists():
            logger.error(f"Target path already exists: {target_game_dir}")
            return False

        display_name = self._get_display_name(game_id)
        logger.info(f"Moving {display_name} to {target_game_dir}...")

        try:
            make_dir_if_none(resolved_root)
            shutil.move(game_dir, target_game_dir)
        except Exception as e:
            logger.error(f"Failed to move game: {e}")
            return False

        def _rollback_move() -> None:
            if Path(target_game_dir).exists() and not Path(game_dir).exists():
                try:
                    shutil.move(target_game_dir, game_dir)
                except Exception as rollback_err:
                    logger.error(f"Failed to roll back game move for {display_name}: {rollback_err}")

        result: dict[str, Any] = {}
        self._fire_hooks("do_move", game_id, resolved_root, target_game_dir, extra_args, result)
        if result.get("error"):
            logger.error(result["error"])
            _rollback_move()
            return False

        if not self._update_manifest_game(manifest_game, updates={"game_dir": target_game_dir}):
            logger.error(f"Failed to update manifest entry for {display_name}")
            _rollback_move()
            return False

        logger.info(f"Successfully moved {display_name} to {target_game_dir}")
        return True

    def remove_game(self, game_id: str, delete_files: bool = False, **kwargs: Any) -> bool:
        """Deregister an installed game via do_remove hook, optionally deleting files."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        if not (game_dir := manifest_game.get("game_dir")):
            logger.error(f"Game directory undefined in manifest: {game_id}")
            return False

        display_name = self._get_display_name(game_id)
        logger.info(f"Removing {display_name}...")

        result: dict[str, Any] = {}
        self._fire_hooks("do_remove", game_id, game_dir, delete_files, result)
        if result.get("error"):
            logger.error(result["error"])
            return False

        if delete_files and not result.get("files_handled"):
            logger.info("  Deleting game files...")
            remove_dir_if_exists(game_dir)

        write_sidecars = not delete_files
        state_updates = self._get_uninstall_state_fields(
            game_id,
            catalog_game=self.get_catalog_game(game_id),
            manifest_game=manifest_game,
        )
        if not self._update_manifest_game(manifest_game, updates=state_updates, write_sidecars=write_sidecars):
            logger.error(f"Failed to update manifest entry for {display_name}")
            return False

        logger.info(f"Successfully removed {display_name}")
        return True

    # -- Batch Management Methods --

    def install_all_games(
        self,
        target_root_dir: str | Path | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Install all uninstalled games in the manifest."""
        if not (uninstalled_ids := self.get_uninstalled_game_ids()):
            logger.info(f"No uninstalled games to process for {self.source_name}")
            return

        logger.info(f"Installing {len(uninstalled_ids)} games in {self.source_name}...")
        for idx, game_id in enumerate(uninstalled_ids):
            display_name = self._get_display_name(game_id)
            logger.info(f"[{idx + 1}/{len(uninstalled_ids)}] Installing {display_name}...")
            try:
                self.install_game(game_id, target_root_dir=target_root_dir, extra_args=extra_args, **kwargs)
            except Exception as e:
                logger.error(f"Failed to install {display_name}: {e}")

    def verify_all_games(self, extra_args: list[str] | None = None, **kwargs: Any) -> None:
        """Verify all installed games."""
        if not (installed_ids := self.get_installed_game_ids()):
            logger.info(f"No installed games found to verify for {self.source_name}")
            return

        logger.info(f"Verifying {len(installed_ids)} installed games in {self.source_name}...")
        for idx, game_id in enumerate(installed_ids):
            display_name = self._get_display_name(game_id)
            logger.info(f"[{idx + 1}/{len(installed_ids)}] Verifying {display_name}...")
            try:
                self.verify_game(game_id, extra_args=extra_args, **kwargs)
            except Exception as e:
                logger.error(f"Failed to verify {display_name}: {e}")

    def update_all_games(self, extra_args: list[str] | None = None, **kwargs: Any) -> None:
        """Update all installed games that have a pending version change."""
        if not (updated_ids := self.get_updated_game_ids()):
            logger.info(f"No pending game updates for {self.source_name}")
            return

        logger.info(f"Updating {len(updated_ids)} games in {self.source_name}...")
        for idx, game_id in enumerate(updated_ids):
            display_name = self._get_display_name(game_id)
            logger.info(f"[{idx + 1}/{len(updated_ids)}] Updating {display_name}...")
            try:
                self.update_game(game_id, extra_args=extra_args, **kwargs)
            except Exception as e:
                logger.error(f"Failed to update {display_name}: {e}")

    def move_all_games(self, target_root_dir: str | Path, extra_args: list[str] | None = None, **kwargs: Any) -> None:
        """Move all installed games to target_root_dir."""
        if not (installed_ids := self.get_installed_game_ids()):
            logger.info(f"No installed games to move for {self.source_name}")
            return

        logger.info(f"Moving {len(installed_ids)} games to {target_root_dir} for {self.source_name}...")
        for idx, game_id in enumerate(installed_ids):
            display_name = self._get_display_name(game_id)
            logger.info(f"[{idx + 1}/{len(installed_ids)}] Moving {display_name}...")
            try:
                self.move_game(game_id, target_root_dir, extra_args=extra_args, **kwargs)
            except Exception as e:
                logger.error(f"Failed to move {display_name}: {e}")

    def remove_all_games(self, delete_files: bool = False, **kwargs: Any) -> None:
        """Deregister all installed games, optionally deleting files."""
        if not (installed_ids := self.get_installed_game_ids()):
            logger.info(f"No installed games to remove for {self.source_name}")
            return

        logger.info(f"Removing {len(installed_ids)} games from {self.source_name}...")
        for idx, game_id in enumerate(installed_ids):
            display_name = self._get_display_name(game_id)
            logger.info(f"[{idx + 1}/{len(installed_ids)}] Removing {display_name}...")
            try:
                self.remove_game(game_id, delete_files=delete_files, **kwargs)
            except Exception as e:
                logger.error(f"Failed to remove {display_name}: {e}")

    # -- Manager Queries --

    def get_missing_manifest_game_ids(self) -> list[str]:
        """Return game_ids present in catalog but absent from manifest."""
        catalog_ids = set(self.get_catalog_game_ids())
        manifest_ids = set(self.get_manifest_game_ids())
        return list(catalog_ids - manifest_ids)

    def get_installed_game_ids(self) -> list[str]:
        """Return game_ids for all games marked as installed."""
        return [game_id for game_id, game in self._get_manifest_data().items() if game.get("is_installed")]

    def get_uninstalled_game_ids(self) -> list[str]:
        """Return game_ids for all games not marked as installed."""
        return [game_id for game_id, game in self._get_manifest_data().items() if not game.get("is_installed")]

    def get_updated_game_ids(self) -> list[str]:
        """Return game_ids for installed games with a newer catalog version."""
        catalog_data = self._get_catalog_data()
        manifest_data = self._get_manifest_data()
        updated: list[str] = []

        for game_id in manifest_data.keys() & catalog_data.keys():
            manifest_game = manifest_data[game_id]
            if not manifest_game.get("is_installed"):
                continue
            manifest_ver = manifest_game.get("game_version")
            catalog_ver = catalog_data[game_id].get("game_version")
            if catalog_ver and manifest_ver != catalog_ver:
                updated.append(game_id)

        return updated

    def get_missing_metadata_game_ids(self) -> list[str]:
        """Return game_ids for games with no metadata record."""
        return [game_id for game_id, game in self._get_manifest_data().items() if not game.get("metadata")]

    def get_missing_media_game_ids(self) -> list[str]:
        """Return game_ids for games with no media record."""
        return [game_id for game_id, game in self._get_manifest_data().items() if not game.get("media")]

    # -- Low-Level Persistence Helpers --

    def _ensure_authorized(self) -> bool:
        """Return True if authorized, or attempt a token refresh first."""
        if self.auth:
            return bool(self.auth.is_authorized() or self.auth.refresh())
        return True

    def _get_catalog_data(self, force_reload: bool = False) -> dict[str, CatalogGame]:
        """Load or rebuild the source catalog database, filtering ignores."""
        data_lock = self._get_data_lock()
        with data_lock:
            if force_reload:
                self._ignores_data = None
                self._overrides_data = None
                self._defer_catalog_build = False
                self._catalog_build_checked = False
                raw = read_json(self.catalog_path) if self.catalog_path else {}
                current_catalog: dict[str, CatalogGame] = normalize_catalog_data(raw)  # type: ignore[assignment]
            else:
                if self._catalog_data is None:
                    raw = read_json(self.catalog_path) if self.catalog_path else {}
                    self._catalog_data = normalize_catalog_data(raw)  # type: ignore[assignment]
                    self._catalog_build_checked = False
                current_catalog = dict(self._catalog_data)

            defer_build = getattr(self, "_defer_catalog_build", False)
            if force_reload or (not current_catalog and not self._catalog_build_checked and not defer_build):
                self._catalog_build_checked = True
                rebuilt = self._build_catalog_data(current_data=current_catalog)
                if rebuilt is None:
                    self._last_catalog_build_failed = True
                    self._catalog_data = current_catalog
                else:
                    self._last_catalog_build_failed = False
                    self._save_catalog_data(rebuilt)
            elif force_reload and self._catalog_data is None:
                self._catalog_data = current_catalog

            catalog_items = list((self._catalog_data or {}).items())
        return {game_id: data for game_id, data in catalog_items if not self._is_ignored(game_id)}

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame] | None:
        """Override point for source-specific catalog construction."""
        return None

    def _save_catalog_data(self, data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame] | None:
        """Persist catalog data to disk and update the in-memory cache."""
        with self._get_data_lock():
            if data is not None:
                self._catalog_data = data
            snapshot = dict(self._catalog_data or {}) if self._catalog_data is not None else None
        if self.catalog_path and snapshot is not None:
            write_json(self.catalog_path, snapshot)
        return snapshot

    def _get_manifest_data(self, force_reload: bool = False) -> dict[str, ManifestGame]:
        """Load the manifest from disk into the in-memory cache."""
        with self._get_data_lock():
            if force_reload:
                self._ignores_data = None
                self._overrides_data = None
                self._manifest_data = None

            if self._manifest_data is None:
                raw = read_json(self.manifest_path) if self.manifest_path else {}
                self._manifest_data = normalize_manifest_data(raw)  # type: ignore[assignment]

            return self._manifest_data

    def _save_manifest_data(self, data: dict[str, ManifestGame] | None = None) -> dict[str, ManifestGame] | None:
        """Persist the in-memory manifest cache to disk."""
        with self._get_data_lock():
            if data is not None:
                self._manifest_data = data
            snapshot = dict(self._manifest_data or {}) if self._manifest_data is not None else None
        if self.manifest_path and snapshot is not None:
            write_json(self.manifest_path, snapshot)
            return snapshot
        return None

    def _run_additional_app(self, app: dict[str, Any], game_dir: str | None, wait: bool = False) -> None:
        """Launch an additional app defined in addl_apps."""
        app_path = app.get("app_path")
        app_args = app.get("app_arguments", "")
        if not app_path:
            return

        if game_dir and not Path(app_path).is_absolute() and not (":" in app_path or app_path.startswith("\\\\")):
            resolved_path = str(Path(game_dir, app_path).resolve())
        else:
            resolved_path = app_path

        try:
            argv = [str(resolved_path), *split_cli_args(app_args)]
            logger.info(f"Running additional app '{app.get('app_name')}'...")
            proc = subprocess.Popen(argv, cwd=game_dir or str(Path(resolved_path).parent), shell=False)
            if wait:
                proc.wait()
        except Exception as e:
            logger.error(f"Failed to run additional app {app.get('app_name')}: {e}")

    # -- Additional Apps --

    def get_additional_apps(self, game_id: str) -> list[dict[str, Any]]:
        """Return the list of additional apps configured for a manifest game."""
        game = self.get_manifest_game(game_id)
        if not game:
            return []
        return list(game.get("addl_apps") or [])

    def get_additional_app(self, game_id: str, app_name: str) -> dict[str, Any] | None:
        """Return a specific additional app by name, or None if not found."""
        for app in self.get_additional_apps(game_id):
            if app.get("app_name") == app_name:
                return app
        return None

    def register_additional_app(
        self,
        game_id: str,
        app_data: dict[str, Any],
        overwrite: bool = True,
    ) -> bool:
        """Register or update an additional app for a manifest game."""
        app_name = app_data.get("app_name")
        if not app_name:
            logger.warning(f"Cannot register additional app without 'app_name' for {game_id}")
            return False

        game = self.get_manifest_game(game_id)
        if not game:
            return False

        addl_apps = list(game.get("addl_apps") or [])
        for idx, existing in enumerate(addl_apps):
            if existing.get("app_name") == app_name:
                if not overwrite:
                    return False
                if existing != app_data:
                    addl_apps[idx] = dict(app_data)
                    game["addl_apps"] = addl_apps
                    game["updated_at"] = now_iso()
                    self._save_manifest_game(game_id, game)
                    logger.info(f"Updated '{app_name}' additional app for {game.get('game_name', game_id)}")
                    return True
                return False

        addl_apps.append(dict(app_data))
        game["addl_apps"] = addl_apps
        game["updated_at"] = now_iso()
        self._save_manifest_game(game_id, game)
        logger.info(f"Added '{app_name}' additional app for {game.get('game_name', game_id)}")
        return True

    def remove_additional_app(self, game_id: str, app_name: str) -> bool:
        """Remove an additional app by name from a manifest game."""
        game = self.get_manifest_game(game_id)
        if not game:
            return False

        addl_apps = list(game.get("addl_apps") or [])
        initial_len = len(addl_apps)
        filtered = [app for app in addl_apps if app.get("app_name") != app_name]

        if len(filtered) < initial_len:
            game["addl_apps"] = filtered
            game["updated_at"] = now_iso()
            self._save_manifest_game(game_id, game)
            logger.info(f"Removed '{app_name}' additional app for {game.get('game_name', game_id)}")
            return True
        return False

    # -- Standard Manifest Lifecycle --

    def _get_manifest_game_fields(
        self,
        game_id: str,
        game_name: str | None = None,
        game_dir: str | Path | None = None,
        catalog_game: dict[str, Any] | None = None,
    ) -> ManifestGame:
        """Build the canonical default manifest game dict for a new entry."""
        overrides = self._get_overrides(game_id)
        manager_path, manager_args = self._get_manager_info(game_id)
        global_id = self._resolve_global_id(game_id, game_dir=game_dir)
        catalog_extras = dict((catalog_game or {}).get("extras") or {})
        now = now_iso()

        manifest_game: dict[str, Any] = {
            "global_id": global_id,
            "platform_id": self.platform_id,
            "platform_name": self.platform_name,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "game_id": str(game_id),
            "game_name": overrides.get("game_name") or game_name or "Unknown",
            "game_folder": (catalog_game or {}).get("game_folder", ""),
            "game_dir": "",
            "game_version": "",
            "application_path": manager_path,
            "application_arguments": manager_args,
            "config_app_path": "",
            "config_app_arguments": "",
            "is_installed": False,
            "is_favorite": False,
            "is_broken": False,
            "is_portable": False,
            "is_hidden": False,
            "use_dosbox": False,
            "dosbox_config_path": "",
            "dosbox_version_path": "",
            "install_size_bytes": None,
            "status": "",
            "progress": "",
            "metadata_source": "",
            "metadata_id": "",
            "media_source": "",
            "media_id": "",
            "metadata": {},
            "media": {},
            "addl_apps": [],
            "extras": catalog_extras,
            "added_at": now,
            "updated_at": now,
        }

        self._fire_hooks("get_manifest_game_extra_fields", game_id, overrides, manifest_game)
        return manifest_game  # type: ignore[return-value]

    @staticmethod
    def calculate_dir_size_bytes(game_dir: str | Path | None) -> int | None:
        """Compute total recursive file bytes for a readable local directory, else None."""
        if not game_dir:
            return None
        raw = str(game_dir).strip()
        if not raw or raw.startswith(("\\\\", "//")):
            return None
        root = Path(raw)
        if any(part.lower() == "windowsapps" for part in root.parts):
            return None
        if not root.is_dir():
            return None

        total = 0
        stack: list[str] = [str(root)]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                if current == str(root):
                    return None
                continue
        return total

    def _get_install_state_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None = None,
        catalog_game: dict[str, Any] | None = None,
        manifest_game: dict[str, Any] | None = None,
        *,
        force_size_refresh: bool = False,
    ) -> dict[str, Any]:
        """Build the state update dict for a game that is installed."""
        updates = updates or {}
        if not (game_dir := updates.get("game_dir")):
            return {}

        cat = catalog_game or self.get_catalog_game(game_id) or {}
        man = manifest_game or self.get_manifest_game(game_id) or {}
        merged_extras = dict(man.get("extras") or {})
        if isinstance(cat.get("extras"), dict):
            merged_extras.update(cat["extras"])
        if isinstance(updates.get("extras"), dict):
            merged_extras.update(updates["extras"])

        existing_info = self._read_matching_game_info(game_dir, game_id=game_id)
        installed_version = (
            str(updates.get("game_version") or "").strip()
            or str(existing_info.get("game_version") or "").strip()
            or (str(man.get("game_version") or "").strip() if man.get("is_installed") else "")
        )
        new_version = installed_version or str(cat.get("game_version") or "").strip()
        if "install_size_bytes" in updates:
            install_size_bytes = _as_opt_nonneg_int(updates.get("install_size_bytes"))
        else:
            existing_size = _as_opt_nonneg_int(man.get("install_size_bytes"))
            prev_dir = str(man.get("game_dir") or "")
            prev_version = str(man.get("game_version") or "")
            should_compute = (
                force_size_refresh
                or existing_size is None
                or str(game_dir) != prev_dir
                or (bool(new_version) and str(new_version) != prev_version)
            )
            if should_compute:
                calculated = self.calculate_dir_size_bytes(game_dir)
                install_size_bytes = calculated if calculated is not None else existing_size
            else:
                install_size_bytes = existing_size

        state: dict[str, Any] = {
            "game_folder": Path(game_dir).name,
            "game_dir": str(game_dir),
            "game_version": new_version,
            "application_path": "",
            "application_arguments": "",
            "install_size_bytes": install_size_bytes,
            "is_installed": True,
            "is_broken": False,
            "extras": merged_extras,
        }
        self._fire_hooks("get_install_state_extra_fields", game_id, updates, state)
        return state

    def _get_uninstall_state_fields(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None = None,
        manifest_game: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the state update dict for a game that is uninstalled."""
        cat = catalog_game or self.get_catalog_game(game_id) or {}
        man = manifest_game or self.get_manifest_game(game_id) or {}
        merged_extras = dict(man.get("extras") or {})
        if isinstance(cat.get("extras"), dict):
            merged_extras.update(cat["extras"])

        state: dict[str, Any] = {
            "game_folder": cat.get("game_folder", ""),
            "game_dir": "",
            "game_version": cat.get("game_version", ""),
            "config_app_path": "",
            "config_app_arguments": "",
            "install_size_bytes": None,
            "is_installed": False,
            "extras": merged_extras,
        }
        self._fire_hooks("get_uninstall_state_extra_fields", game_id, state)
        return state

    def _create_manifest_game(
        self,
        game_id: str,
        game_name: str | None = None,
        game_dir: str | Path | None = None,
        catalog_game: dict[str, Any] | None = None,
        save_manifest: bool = True,
    ) -> ManifestGame:
        """Create and persist a new manifest entry for a game."""
        manifest_game = self._get_manifest_game_fields(
            game_id,
            game_name=game_name,
            game_dir=game_dir,
            catalog_game=catalog_game,
        )
        self._save_manifest_game(game_id, manifest_game, save_manifest=save_manifest)
        return manifest_game

    def _save_manifest_game(self, game_id: str, game_data: ManifestGame, save_manifest: bool = True) -> bool:
        """Persist a single game record to the manifest."""
        with self._get_data_lock():
            manifest_data = self._get_manifest_data()
            existing = manifest_data.get(game_id)
            if existing is not game_data and existing == game_data:
                return False

            manifest_data[game_id] = game_data

        if save_manifest:
            self._save_manifest_data()
        return True

    @staticmethod
    def _apply_media_overrides(base_media: Any, media_override: dict[str, Any]) -> dict[str, Any]:
        """Merge OverrideMedia path overrides and 'override' asset_sources provenance onto manifest.media."""
        merged_media = dict(base_media) if isinstance(base_media, dict) else {}
        asset_sources = normalize_asset_sources(merged_media.get("asset_sources"))

        if isinstance(raw_imgs := media_override.get("image_paths"), dict):
            merged_imgs = dict(merged_media.get("image_paths") or {})
            for slot, path_val in raw_imgs.items():
                clean_slot = str(slot).strip().lower()
                clean_val = str(path_val or "").strip()
                if clean_slot and clean_val:
                    merged_imgs[clean_slot] = clean_val
                    asset_sources["image_paths"][clean_slot] = "override"
            merged_media["image_paths"] = merged_imgs

        if isinstance(raw_vids := media_override.get("video_paths"), dict):
            merged_vids = dict(merged_media.get("video_paths") or {})
            for key, path_val in raw_vids.items():
                clean_key = str(key).strip()
                clean_val = str(path_val or "").strip()
                if clean_key and clean_val:
                    merged_vids[clean_key] = clean_val
                    asset_sources["video_paths"][clean_key] = "override"
            merged_media["video_paths"] = merged_vids

        for str_key in ("manual_path", "music_path"):
            val = media_override.get(str_key)
            if val is not None and str(val).strip():
                merged_media[str_key] = str(val).strip()
                asset_sources[str_key] = "override"

        merged_media["asset_sources"] = asset_sources
        return merged_media

    def _apply_manifest_update(
        self,
        manifest_game: dict[str, Any],
        updates: dict[str, Any],
        existing_info: dict[str, Any],
        overrides: dict[str, Any],
    ) -> dict[str, Any]:
        """Apply retained sidecar keys, updates, and overrides onto manifest_game."""
        result = dict(manifest_game)

        for k, v in existing_info.items():
            if k in result and k not in self.SYSTEM_MANAGED_KEYS and k in self.GAME_INFO_RETAINED_KEYS:
                result[k] = v

        for k, v in updates.items():
            if k in self.SYSTEM_MANAGED_KEYS:
                continue
            if k == "extras" and isinstance(v, dict):
                merged_extras = dict(result.get("extras") or {})
                merged_extras.update(v)
                result["extras"] = merged_extras
            elif k in result or k == "install_size_bytes":
                result[k] = v

        for k, v in overrides.items():
            if k == "metadata" and isinstance(v, dict):
                merged_meta = dict(result.get("metadata") or {})
                merged_meta.update({mk: mv for mk, mv in v.items() if mk not in self.SYSTEM_MANAGED_KEYS})
                result["metadata"] = merged_meta
                continue
            if k == "media" and isinstance(v, dict):
                result["media"] = self._apply_media_overrides(result.get("media"), v)
                continue
            if k == "extras" and isinstance(v, dict):
                merged_extras = dict(result.get("extras") or {})
                merged_extras.update(v)
                result["extras"] = merged_extras
                continue
            if k in self.SCALAR_OVERRIDE_FIELDS and k in result and k not in self.SYSTEM_MANAGED_KEYS:
                result[k] = _as_bool(v) if k in OVERRIDE_BOOL_ALL_FIELDS else v

        return result

    def _update_manifest_game(
        self,
        manifest_game: dict[str, Any],
        updates: dict[str, Any] | None = None,
        preserve_keys: bool = False,
        write_sidecars: bool = True,
        save_manifest: bool = True,
    ) -> dict[str, Any] | None:
        """Apply state updates to a manifest game record and optionally write !game.info and !config.bat."""
        if not (game_id := manifest_game.get("game_id")):
            logger.error("Cannot update manifest: Unable to resolve game_id")
            return None

        state_updates = dict(updates or {})
        game_dir = state_updates.get("game_dir") or manifest_game.get("game_dir")
        existing_info = self._read_matching_game_info(game_dir, game_id=game_id)

        if preserve_keys:
            if existing_info.get("global_id"):
                state_updates["global_id"] = existing_info["global_id"]
            if existing_info.get("game_version") and not state_updates.get("game_version"):
                state_updates["game_version"] = existing_info["game_version"]

        overrides = self._get_overrides(game_id)
        game_data = self._apply_manifest_update(manifest_game, state_updates, existing_info, overrides)

        game_dir = game_data.get("game_dir")
        is_installed = bool(game_data.get("is_installed"))
        manager_path, manager_args = self._get_manager_info(game_id)

        if is_installed:
            default_config_path = str(Path(game_dir, self.config_bat_filename)) if game_dir else manager_path
            game_data["config_app_path"] = overrides.get("config_app_path", default_config_path)
            game_data["config_app_arguments"] = overrides.get("config_app_arguments", manager_args)
        else:
            game_data["application_path"] = overrides.get("application_path", manager_path)
            game_data["application_arguments"] = overrides.get("application_arguments", manager_args)

        if "application_path" in overrides:
            game_data["application_path"] = overrides["application_path"]
        if "application_arguments" in overrides:
            game_data["application_arguments"] = overrides["application_arguments"]
        if "config_app_path" in overrides:
            game_data["config_app_path"] = overrides["config_app_path"]
        if "config_app_arguments" in overrides:
            game_data["config_app_arguments"] = overrides["config_app_arguments"]

        if not game_data.get("added_at"):
            game_data["added_at"] = str(manifest_game.get("added_at") or manifest_game.get("updated_at") or now_iso())
        if game_data != manifest_game or not game_data.get("updated_at"):
            game_data["updated_at"] = now_iso()

        game_data = reorder_manifest_game_keys(game_data)
        saved = self._save_manifest_game(game_id, game_data, save_manifest=save_manifest)  # type: ignore[arg-type]

        if saved and write_sidecars and is_installed and game_dir:
            self._write_game_info(game_dir, game_data)
            self._write_config_bat(game_dir, manager_path)

        self._fire_hooks("post_update_manifest_game", game_id, game_data, game_dir, write_sidecars)
        return game_data

    def _get_manager_info(self, game_id: str) -> tuple[str, str]:
        """Return the web.bat path and CLI arguments for launching the Game Box manager UI."""
        manager_path = str(self.base_dir / "web.bat")
        return manager_path, f"--source-id {self.source_id} --game-id {game_id}"

    def _read_game_info(self, game_dir: str | None) -> dict[str, Any]:
        """Read the !game.info sidecar JSON from the game directory."""
        if not game_dir:
            return {}
        return read_json(Path(game_dir) / self.game_info_filename, default={})

    def _write_game_info(self, game_dir: str | None, game_data: dict[str, Any]) -> bool:
        """Write the lean !game.info sidecar JSON into the game directory."""
        if not game_dir or not Path(game_dir).is_dir():
            return False

        info_path = Path(game_dir) / self.game_info_filename
        try:
            payload = {field: game_data.get(field, "") for field in self.GAME_INFO_FIELDS}
            return write_json(info_path, payload)
        except Exception as e:
            logger.error(f"Failed to write game info at {info_path}: {e}")
        return False

    def _write_config_bat(self, game_dir: str | None, manager_path: str) -> bool:
        """Write the !config.bat launcher script into the game directory."""
        game_dir_path = Path(game_dir) if game_dir else None
        if not game_dir_path or not game_dir_path.is_dir():
            return False

        template_path = self.base_dir / "templates" / "config.bat.template"
        target_path = game_dir_path / self.config_bat_filename

        try:
            if not template_path.exists():
                logger.error(f"Config bat template not found at {template_path}")
                return False

            content = template_path.read_text(encoding="utf-8")
            content = content.replace("{manager_path}", manager_path)
            return write_text_atomic(target_path, content, encoding="utf-8", newline="\r\n")
        except Exception as e:
            logger.error(f"Failed to write config.bat at {target_path}: {e}")
        return False
