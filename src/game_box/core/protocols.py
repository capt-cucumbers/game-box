from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any


class IGameManager(ABC):
    """Abstract interface for Game Managers owning catalog, manifest, and local install state."""

    @property
    @abstractmethod
    def auth(self) -> Any:
        """Return the active auth provider instance."""
        ...

    @abstractmethod
    def authenticate(self) -> bool:
        """Authenticate the platform source."""
        ...

    # -- Catalog & Manifest Queries --

    @abstractmethod
    def get_catalog_game(self, game_id: str) -> dict[str, Any] | None:
        """Retrieve a catalog game record by game_id."""
        ...

    @abstractmethod
    def get_catalog_games(self) -> list[dict[str, Any]]:
        """Return all catalog game records."""
        ...

    @abstractmethod
    def get_catalog_game_ids(self) -> list[str]:
        """Return all game_ids in the source catalog."""
        ...

    @abstractmethod
    def get_catalog_game_folders(self) -> list[str]:
        """Return all game folder names in the source catalog."""
        ...

    @abstractmethod
    def get_manifest_game(self, game_id: str) -> dict[str, Any] | None:
        """Retrieve a manifest game record by game_id."""
        ...

    @abstractmethod
    def get_manifest_games(self) -> list[dict[str, Any]]:
        """Return all manifest game records."""
        ...

    @abstractmethod
    def get_manifest_game_ids(self) -> list[str]:
        """Return all game_ids in the manifest."""
        ...

    @abstractmethod
    def get_manifest_game_folders(self) -> list[str]:
        """Return all game folder names in the manifest."""
        ...

    # -- Single-Game Operations --

    @abstractmethod
    def sync_game(self, game_id: str, force_reload: bool = False) -> bool:
        """Synchronize a single game's manifest entry against catalog and disk state."""
        ...

    @abstractmethod
    def launch_game(self, game_id: str, **kwargs: Any) -> bool:
        """Launch an installed game by game_id."""
        ...

    @abstractmethod
    def install_game(
        self,
        game_id: str,
        target_root_dir: str | Path | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Download or copy and install a game by game_id."""
        ...

    @abstractmethod
    def import_game(
        self,
        game_dir: str | Path,
        identifier: str | None = None,
        game_name: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Register an existing local installation into the manifest."""
        ...

    @abstractmethod
    def verify_game(
        self,
        game_id: str,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Verify the integrity of an installed game."""
        ...

    @abstractmethod
    def update_game(
        self,
        game_id: str,
        updates: dict[str, Any] | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """Update an installed game to a newer version."""
        ...

    @abstractmethod
    def move_game(
        self,
        game_id: str,
        target_root_dir: str | Path,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> bool:
        """Move game files to a different root directory."""
        ...

    @abstractmethod
    def remove_game(self, game_id: str, delete_files: bool = False, **kwargs: Any) -> bool:
        """Deregister and optionally delete an installed game."""
        ...

    # -- Batch Operations --

    @abstractmethod
    def sync_manifest(self, force_reload: bool = False) -> None:
        """Synchronize the manifest against the current catalog and disk state."""
        ...

    @abstractmethod
    def install_all_games(
        self,
        target_root_dir: str | Path | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Install all uninstalled games in the source catalog."""
        ...

    @abstractmethod
    def verify_all_games(self, extra_args: list[str] | None = None, **kwargs: Any) -> None:
        """Verify all installed games."""
        ...

    @abstractmethod
    def update_all_games(self, extra_args: list[str] | None = None, **kwargs: Any) -> None:
        """Update all games that have a newer catalog version."""
        ...

    @abstractmethod
    def move_all_games(self, target_root_dir: str | Path, extra_args: list[str] | None = None, **kwargs: Any) -> None:
        """Move all installed games to a new root directory."""
        ...

    @abstractmethod
    def remove_all_games(self, delete_files: bool = False, **kwargs: Any) -> None:
        """Deregister and optionally delete all installed games."""
        ...

    # -- Manager Queries --

    @abstractmethod
    def get_missing_manifest_game_ids(self) -> list[str]:
        """Return game_ids present in catalog but absent from the manifest."""
        ...

    @abstractmethod
    def get_installed_game_ids(self) -> list[str]:
        """Return game_ids for all installed games."""
        ...

    @abstractmethod
    def get_uninstalled_game_ids(self) -> list[str]:
        """Return game_ids for all uninstalled games."""
        ...

    @abstractmethod
    def get_updated_game_ids(self) -> list[str]:
        """Return game_ids for games whose catalog version differs from manifest."""
        ...

    @abstractmethod
    def get_missing_metadata_game_ids(self) -> list[str]:
        """Return game_ids for games with no metadata entry."""
        ...

    @abstractmethod
    def get_missing_media_game_ids(self) -> list[str]:
        """Return game_ids for games with no media entry."""
        ...

    # -- Additional Apps --

    @abstractmethod
    def get_additional_apps(self, game_id: str) -> list[dict[str, Any]]:
        """Return the list of additional apps configured for a manifest game."""
        ...

    @abstractmethod
    def get_additional_app(self, game_id: str, app_name: str) -> dict[str, Any] | None:
        """Return a specific additional app by name, or None if not found."""
        ...

    @abstractmethod
    def register_additional_app(
        self,
        game_id: str,
        app_data: dict[str, Any],
        overwrite: bool = True,
    ) -> bool:
        """Register or update an additional app for a manifest game."""
        ...

    @abstractmethod
    def remove_additional_app(self, game_id: str, app_name: str) -> bool:
        """Remove an additional app by name from a manifest game."""
        ...


class IMetaManager(ABC):
    """Abstract interface for filesystem-unaware single-provider Meta Managers."""

    @property
    @abstractmethod
    def meta_source(self) -> str:
        """Canonical provider identifier (e.g. 'steam', 'igdb', 'gog', 'epic', 'amazon')."""
        ...

    @property
    @abstractmethod
    def supports_metadata(self) -> bool:
        """Return True if this provider supplies game metadata fields."""
        ...

    @property
    @abstractmethod
    def supports_media(self) -> bool:
        """Return True if this provider supplies game media asset URLs or bytes."""
        ...

    @property
    @abstractmethod
    def supports_search(self) -> bool:
        """Return True if this provider supports interactive or ranked title search."""
        ...

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if required provider credentials or tools are available."""
        ...

    @abstractmethod
    def fetch_metadata(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch normalized metadata and raw snapshot for a provider-specific meta_id."""
        ...

    @abstractmethod
    def fetch_media_urls(
        self,
        meta_id: str,
        hints: dict[str, Any] | None = None,
        cached_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve media asset candidate URLs partitioned by slot for a meta_id."""
        ...

    @abstractmethod
    def fetch_asset_bytes(self, url: str) -> bytes | None:
        """Download raw asset bytes for a candidate URL returned by fetch_media_urls."""
        ...

    @abstractmethod
    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search this provider by title query and return normalized MetaSearchResult entries."""
        ...

    @abstractmethod
    def resolve_links_batch(self, items: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
        """Optional batch link resolution keyed by caller identifier; empty dict by default."""
        ...


class IAuthProvider(ABC):
    """Abstract interface representing a platform authentication provider."""

    @abstractmethod
    def is_authorized(self) -> bool:
        """Return True if the current session token is valid."""
        ...

    @abstractmethod
    def refresh(self) -> bool:
        """Attempt to refresh the session token; return True on success."""
        ...

    @abstractmethod
    def login(self, prompt_func: Callable[[str], str]) -> bool:
        """Perform an interactive login using the provided prompt callable."""
        ...

    @abstractmethod
    def get_session(self) -> Any:
        """Return the active authenticated session object."""
        ...


class ICLI(ABC):
    """Abstract interface for all Command Line Interfaces."""

    @abstractmethod
    def get_platform_commands(self) -> list[str]:
        """Return CLI command definitions specific to this platform."""
        ...

    @abstractmethod
    def get_game_commands(self) -> list[str]:
        """Return CLI command definitions for individual game actions."""
        ...

    @abstractmethod
    def setup_commands(self) -> None:
        """Register all CLI commands with the argument parser."""
        ...

    @abstractmethod
    def run(self, handlers_module: Any = None, args: Any = None) -> None:
        """Parse arguments and dispatch to the appropriate command handler."""
        ...


class IUI(ABC):
    """Abstract interface for all UI Controllers."""

    @abstractmethod
    def get_platform_options(self) -> list[dict[str, Any]]:
        """Return UI menu options specific to this platform."""
        ...

    @abstractmethod
    def get_game_options(self, game_data: dict[str, Any]) -> list[dict[str, Any]]:
        """Return UI menu options for a specific game."""
        ...


class IGlobalModule(ABC):
    """Abstract interface for all Global Modules acting as decorators."""

    @abstractmethod
    def extend_cli(self, parser: Any, bulk_commands: set[str]) -> Any:
        """Allow registering new global command-line options."""
        ...

    @abstractmethod
    def extend_ui(self, ui: Any) -> Any:
        """Allow extending the main Dashboard using hooks."""
        ...

    @abstractmethod
    def run_cli_command(self, command_name: str, args: Any, get_managers_cb: Callable[..., Any]) -> None:
        """Callback to execute global CLI commands."""
        ...


class ISourceModule(ABC):
    """Abstract interface for all Source Modules acting as decorators."""

    @abstractmethod
    def extend_game_manager(self, manager: Any) -> Any:
        """Apply module extensions to the game manager instance."""
        ...

    @abstractmethod
    def extend_cli(self, cli: Any) -> Any:
        """Apply module extensions to the CLI instance."""
        ...

    @abstractmethod
    def extend_ui(self, ui: Any) -> Any:
        """Apply module extensions to the UI instance."""
        ...
