import logging
from dataclasses import dataclass, field
from pathlib import Path

import game_box.core.base.config as base_config
from game_box.core.utils import get_abs_path

logger = logging.getLogger(__name__)


@dataclass
class IgnoresGeneratorConfig:
    priority: list[str] = field(default_factory=lambda: ["steam", "epic", "gog", "amazon", "xbox"])
    fuzzy_threshold: float = 0.82
    includes_dir: Path | None = None
    generated_dir: Path | None = None
    report_path: Path | None = None
    exceptions: dict[str, list[str]] = field(default_factory=dict)
    enabled: bool = True
    base_dir: Path = field(default_factory=lambda: base_config.BASE_DIR)

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "IgnoresGeneratorConfig":
        """Load and validate the module config from modules.toml."""
        resolved_base = Path(base_dir or base_config.BASE_DIR)
        config_path = resolved_base / "modules.toml"
        if not config_path.exists():
            raise FileNotFoundError(f"Missing required '{config_path.name}'. Please run setup first.")
        data = base_config.load_toml_cached(config_path)
        settings = data.get("ignoresgenerator") or {}
        if isinstance(settings, dict):
            base_config.warn_unknown_keys(
                "ignoresgenerator",
                settings,
                {"enabled", "priority", "fuzzy_threshold", "includes_dir", "exceptions"},
            )

        enabled = bool(settings.get("enabled", True))
        priority = settings.get("priority", ["steam", "epic", "gog", "amazon", "xbox"])
        fuzzy_threshold = settings.get("fuzzy_threshold", 0.82)
        raw_exceptions = settings.get("exceptions", {})
        exceptions = (
            {
                str(src): [str(x) for x in ids] if isinstance(ids, list) else [str(ids)]
                for src, ids in raw_exceptions.items()
            }
            if isinstance(raw_exceptions, dict)
            else {}
        )

        data_dir = resolved_base / "data" / "modules" / "ignoresgenerator"
        default_includes_dir = resolved_base / "modules" / "ignoresgenerator" / "includes"
        incl_dir = settings.get("includes_dir")
        if incl_dir:
            includes_dir = Path(get_abs_path(str(incl_dir), resolved_base)).resolve()
        else:
            includes_dir = default_includes_dir.resolve()

        generated_dir = (data_dir / "generated").resolve()
        report_path = (data_dir / "ignores_report.txt").resolve()

        return cls(
            priority=priority,
            fuzzy_threshold=fuzzy_threshold,
            includes_dir=includes_dir,
            generated_dir=generated_dir,
            report_path=report_path,
            exceptions=exceptions,
            enabled=enabled,
            base_dir=resolved_base,
        )
