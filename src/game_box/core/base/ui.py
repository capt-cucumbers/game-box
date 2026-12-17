import threading
from collections.abc import Collection
from typing import Any

from game_box.core.base.config import (
    GAME_META_IMPORT_SCOPES,
    META_GROUP_TITLES,
    META_SCOPE_SPECS,
    PLATFORM_META_IMPORT_SCOPES,
    BaseConfig,
    MetaCapabilities,
    resolve_meta_capabilities,
)
from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.mixins.hooks import HookMixin
from game_box.core.protocols import IUI


def build_meta_options(
    caps: MetaCapabilities,
    *,
    targets: tuple[tuple[str, str], ...] = (("", ""),),
    id_prefix: str = "opt_",
    label_prefix: str = "",
    include_command: bool = False,
    import_scopes: Collection[str] = GAME_META_IMPORT_SCOPES,
) -> list[dict[str, Any]]:
    """Build Metadata, Media, and Meta (Metadata & Media) UI menu entries matching configured capabilities."""
    scope_enabled = {
        "meta": caps.has_meta,
        "metadata": caps.has_metadata,
        "media": caps.has_media,
    }
    opts: list[dict[str, Any]] = []
    for scope, action_label, _, _ in META_SCOPE_SPECS:
        if not scope_enabled[scope]:
            continue
        group_title = META_GROUP_TITLES[scope]
        for mode, mode_label in (("download", "Download"), ("import", "Import")):
            if mode == "import" and scope not in import_scopes:
                continue
            for target_id_suffix, target_label_suffix in targets:
                opt_id = f"{id_prefix}{scope}_{mode}{target_id_suffix}"
                entry: dict[str, Any] = {
                    "label": f"{label_prefix}{mode_label} {action_label}{target_label_suffix}",
                    "id": opt_id,
                    "group": group_title,
                }
                if include_command:
                    entry["command"] = opt_id.removeprefix("opt_")
                    entry["category"] = "meta"
                opts.append(entry)
    return opts


class BaseUI(HookMixin, IUI):
    """Base class for configuring source UI options and routing actions."""

    def __init__(
        self,
        config: BaseConfig,
        game_manager: BaseGameManager,
        meta_orchestrator: Any = None,
        title: str = "GAME MANAGER UI",
    ) -> None:
        self.config = config
        self.game_manager = game_manager
        self.meta_orchestrator = meta_orchestrator
        self.title = title

        self._action_callbacks: dict[str, Any] = {}
        self._action_lock: threading.RLock = threading.RLock()

        self._init_hooks()

    def capture_platform_options(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Collect platform options and a fresh scoped callback map under an isolation lock."""
        with self._action_lock:
            saved = self._action_callbacks
            scoped: dict[str, Any] = {}
            self._action_callbacks = scoped
            try:
                opts = self.get_platform_options()
                return opts, dict(scoped)
            finally:
                self._action_callbacks = saved

    def capture_game_options(self, game_data: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Collect game options and a fresh scoped callback map under an isolation lock."""
        with self._action_lock:
            saved = self._action_callbacks
            scoped: dict[str, Any] = {}
            self._action_callbacks = scoped
            try:
                opts = self.get_game_options(game_data)
                return opts, dict(scoped)
            finally:
                self._action_callbacks = saved

    def get_platform_options(self) -> list[dict[str, Any]]:
        """Default menu options shown on the platform's landing dashboard."""
        with self._action_lock:
            opts = []

            if getattr(self.game_manager, "auth", None):
                opts.append({"label": "Authenticate", "id": "opt_auth"})

            opts.extend(
                [
                    {"label": "Sync Games", "id": "opt_sync_manifest"},
                    {"label": "Update Games (Has Update)", "id": "opt_update_installed"},
                    {"label": "Verify Games (Installed)", "id": "opt_verify_installed"},
                ]
            )

            if self.meta_orchestrator:
                caps = resolve_meta_capabilities(self.config)
                opts.extend(
                    build_meta_options(
                        caps,
                        targets=(("_missing", " (Missing)"), ("_all", " (All)")),
                        import_scopes=PLATFORM_META_IMPORT_SCOPES,
                    )
                )

            # Allow hooks to modify/extend the raw list
            self._fire_hooks("platform_options", opts, self)
            return opts

    def get_game_options(self, game_data: dict[str, Any]) -> list[dict[str, Any]]:
        """Default options shown on the game details context screen."""
        with self._action_lock:
            opts = [{"label": "Sync Game", "id": "opt_sync_game"}]

            is_installed = game_data.get("is_installed", False)
            is_ignored = "ignored" in game_data.get("states", [])

            if is_ignored:
                opts.append({"label": "Unignore Game", "id": "opt_unignore_game"})
            elif not is_installed:
                opts.append({"label": "Install Game", "id": "opt_install_game"})
            else:
                opts.append({"label": "Launch Game", "id": "opt_launch_game"})
                opts.append({"label": "Update Game", "id": "opt_update_game"})
                opts.append({"label": "Verify Game", "id": "opt_verify_game"})
                opts.append({"label": "Move Game", "id": "opt_move_game"})
                opts.append({"label": "Remove Game", "id": "opt_remove_game"})

            if not is_ignored:
                opts.append({"label": "Ignore Game", "id": "opt_ignore_game"})

            if self.meta_orchestrator and not is_ignored:
                caps = resolve_meta_capabilities(self.config)
                opts.extend(
                    build_meta_options(
                        caps,
                        targets=(("_game", ""),),
                    )
                )

            # Allow hooks to modify/extend the raw list
            self._fire_hooks("game_options", opts, game_data, self)
            return opts
