from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from game_box.core.base.config import BaseConfig
from game_box.core.base.managers.game_manager import BaseGameManager, defer_auto_sync
from game_box.core.base.managers.meta_manager import BaseMetaManager
from game_box.core.base.modules.source_module import BaseSourceModule
from game_box.core.base.ui import BaseUI

if TYPE_CHECKING:
    from game_box.core.base.cli import BaseCLI

T = TypeVar("T")


@dataclass(frozen=True)
class MetaProvider:
    """Auto-discovered metadata/media provider singleton descriptor from managers/meta/*.py."""

    meta_source: str
    manager_class: type[BaseMetaManager]


class SourceApp(NamedTuple):
    """Instantiated config, game manager, meta orchestrator, and UI for a source plugin."""

    config: BaseConfig
    game_manager: BaseGameManager
    meta_orchestrator: Any
    ui: BaseUI


@dataclass
class SourcePlugin:
    """Resolved source plugin wiring config, GameManager, CLI, UI, and extension modules."""

    platform_id: str
    platform_name: str
    source_id: str
    source_name: str
    config_class: type[BaseConfig]
    cli_class: type["BaseCLI"]
    ui_class: type[BaseUI]
    game_manager_class: type[BaseGameManager]
    game_manager: str = ""
    metadata_managers: list[str] = field(default_factory=list)
    media_managers: list[str] = field(default_factory=list)
    module_classes: list[type[BaseSourceModule]] = field(default_factory=list)
    enabled: bool = True

    @property
    def manifest_key(self) -> str:
        """Canonical manifest filename stem for this platform and source."""
        return f"{self.platform_id}_{self.source_id}"

    @property
    def has_metadata(self) -> bool:
        """Return True when metadata_managers defines at least one provider."""
        return bool(self.metadata_managers)

    @property
    def has_media(self) -> bool:
        """Return True when media_managers defines at least one provider."""
        return bool(self.media_managers)

    @property
    def has_meta(self) -> bool:
        """Return True when both metadata_managers and media_managers are configured."""
        return self.has_metadata and self.has_media

    @property
    def has_any_meta(self) -> bool:
        """Return True when either metadata_managers or media_managers is configured."""
        return self.has_metadata or self.has_media

    def initialize(self, meta_orchestrator: Any = None, *, run_auto_sync: bool = True) -> SourceApp:
        """Instantiate config, game manager, and UI with all module extensions applied."""
        source_cfg = self.config_class.load(self.source_id)
        modules = self._build_modules(source_cfg)
        ctx = nullcontext() if run_auto_sync else defer_auto_sync()
        with ctx:
            game_mgr = self._build_game_manager(source_cfg, modules)
        ui = self._extend(modules, self.ui_class(source_cfg, game_mgr, meta_orchestrator), "extend_ui")
        return SourceApp(source_cfg, game_mgr, meta_orchestrator, ui)

    def initialize_managers(self, *, run_auto_sync: bool = True) -> tuple[BaseConfig, BaseGameManager]:
        """Instantiate source config and GameManager with all active module extensions applied."""
        source_cfg = self.config_class.load(self.source_id)
        modules = self._build_modules(source_cfg)
        ctx = nullcontext() if run_auto_sync else defer_auto_sync()
        with ctx:
            game_mgr = self._build_game_manager(source_cfg, modules)
        return source_cfg, game_mgr

    def initialize_cli(self, meta_orchestrator: Any = None) -> "BaseCLI":
        """Instantiate config, game manager, and CLI with all active module CLI extensions applied."""
        source_cfg = self.config_class.load(self.source_id)
        modules = self._build_modules(source_cfg)
        game_mgr = self._build_game_manager(source_cfg, modules)
        cli = self.cli_class(source_cfg, game_mgr, meta_orchestrator)
        return self._extend(modules, cli, "extend_cli")

    def initialize_ui(
        self,
        source_cfg: BaseConfig,
        game_mgr: BaseGameManager,
        meta_orchestrator: Any = None,
    ) -> BaseUI:
        """Instantiate the source UI with all active module UI extensions applied."""
        modules = self._build_modules(source_cfg)
        ui = self.ui_class(source_cfg, game_mgr, meta_orchestrator)
        return self._extend(modules, ui, "extend_ui")

    def _build_game_manager(self, source_cfg: BaseConfig, modules: list[BaseSourceModule]) -> BaseGameManager:
        """Instantiate GameManager and apply matching module extensions."""
        return self._extend(modules, self.game_manager_class(source_cfg), "extend_game_manager")

    def _build_modules(self, source_cfg: BaseConfig) -> list[BaseSourceModule]:
        """Instantiate each module class once per build, skipping disabled modules."""
        modules: list[BaseSourceModule] = []
        for mod_class in self.module_classes:
            mod = mod_class(source_cfg)
            if getattr(mod, "enabled", True):
                modules.append(mod)
        return modules

    @staticmethod
    def _extend(modules: list[BaseSourceModule], target: T, method: str) -> T:
        """Apply a named extend_* method from every module to target, keeping the last non-None result."""
        for mod in modules:
            target = getattr(mod, method)(target) or target
        return target
