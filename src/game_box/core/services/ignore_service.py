import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from game_box.core.base.config import BASE_DIR, load_toml_cached
from game_box.core.base.models import normalize_ignore_entry, normalize_ignores_data
from game_box.core.utils import get_abs_path, read_json, write_json

logger = logging.getLogger(__name__)


class IgnoreService:
    """Centralized service for reading, writing, and clearing manual, module, and generated ignores."""

    DEFAULT_INCLUDES_REL = Path("modules") / "ignoresgenerator" / "includes"

    @staticmethod
    def get_manual_ignores_path(source_id: str, base_dir: Path | None = None) -> Path:
        """Return the path to the root human-editable ignores file for a source_id."""
        base = Path(base_dir or BASE_DIR)
        return base / "ignores" / f"{source_id}.json"

    @staticmethod
    def get_generated_ignores_path(source_id: str, base_dir: Path | None = None) -> Path:
        """Return the path to the generated duplicate ignores file under data/modules/ignoresgenerator."""
        base = Path(base_dir or BASE_DIR)
        return base / "data" / "modules" / "ignoresgenerator" / "generated" / f"{source_id}.json"

    @classmethod
    def get_includes_dir(
        cls,
        base_dir: Path | None = None,
        includes_dir: Path | str | None = None,
    ) -> Path:
        """Resolve the ignoresgenerator includes directory from an explicit path, modules.toml, or default."""
        base = Path(base_dir or BASE_DIR)
        if includes_dir is not None:
            return Path(get_abs_path(str(includes_dir), base)).resolve()
        _, resolved = cls._get_ignoresgenerator_settings(base)
        return resolved

    @classmethod
    def _get_ignoresgenerator_settings(cls, base: Path) -> tuple[bool, Path]:
        """Return (enabled, resolved_includes_dir) for ignoresgenerator from modules.toml."""
        default_includes = (base / cls.DEFAULT_INCLUDES_REL).resolve()
        mod_path = base / "modules.toml"
        if not mod_path.is_file():
            return True, default_includes
        try:
            mod_data = load_toml_cached(mod_path)
            sec = mod_data.get("ignoresgenerator") or {}
            enabled = bool(sec.get("enabled", True))
            incl_dir = sec.get("includes_dir")
            includes_dir = Path(get_abs_path(str(incl_dir), base)).resolve() if incl_dir else default_includes
            return enabled, includes_dir
        except Exception as e:
            logger.warning(f"Failed reading ignoresgenerator settings from {mod_path}: {e}")
            return True, default_includes

    @staticmethod
    def _parse_include_entries(raw: Any) -> dict[str, dict[str, Any]]:
        """Normalize include entries from JSON, accepting dict objects or shorthand string reasons."""
        if not isinstance(raw, dict):
            return {}
        parsed: dict[str, dict[str, Any]] = {}
        for key, value in raw.items():
            gid = str(key).strip()
            if not gid:
                continue
            if isinstance(value, dict):
                entry = normalize_ignore_entry(value)
                entry.setdefault("reason", "Manual ignore")
                parsed[gid] = entry
            else:
                parsed[gid] = {"reason": str(value) if value is not None else "Manual ignore"}
        return parsed

    @classmethod
    def load_includes_for_source(
        cls,
        source_id: str,
        base_dir: Path | None = None,
        includes_dir: Path | str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Load module-level ignore includes from <source>/**/*.json and <source>.json (skipping *.dist.json)."""
        resolved_dir = cls.get_includes_dir(base_dir=base_dir, includes_dir=includes_dir)
        if not resolved_dir.is_dir():
            return {}

        candidate_files: list[Path] = []
        source_subdir = resolved_dir / source_id
        if source_subdir.is_dir():
            candidate_files.extend(
                sorted(p for p in source_subdir.rglob("*.json") if p.is_file() and not p.name.endswith(".dist.json"))
            )

        top_file = resolved_dir / f"{source_id}.json"
        if top_file.is_file() and not top_file.name.endswith(".dist.json"):
            candidate_files.append(top_file)

        merged: dict[str, dict[str, Any]] = {}
        for inc_file in candidate_files:
            raw = read_json(inc_file, default={})
            merged.update(cls._parse_include_entries(raw))
        return merged

    @classmethod
    def get_ignores(cls, source_id: str, base_dir: Path | None = None) -> dict[str, dict[str, Any]]:
        """Return active ignores for source_id: generated duplicates -> module includes -> core manual ignores."""
        base = Path(base_dir or BASE_DIR)
        gen_path = cls.get_generated_ignores_path(source_id, base_dir=base)
        man_path = cls.get_manual_ignores_path(source_id, base_dir=base)
        enabled, includes_dir = cls._get_ignoresgenerator_settings(base)

        merged: dict[str, dict[str, Any]] = {}
        if enabled:
            if gen_path.is_file():
                merged.update(normalize_ignores_data(read_json(gen_path, default={})))
            merged.update(cls.load_includes_for_source(source_id, base_dir=base, includes_dir=includes_dir))

        if man_path.is_file():
            merged.update(normalize_ignores_data(read_json(man_path, default={})))

        return merged

    @classmethod
    def add_manual_ignore(
        cls,
        source_id: str,
        game_id: str,
        reason: str = "Manual ignore",
        game_name: str | None = None,
        game_mgr: Any = None,
        base_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Add or update a manual ignore entry in ignores/<source_id>.json without altering LinkService."""
        man_path = cls.get_manual_ignores_path(source_id, base_dir=base_dir)
        man_path.parent.mkdir(parents=True, exist_ok=True)

        data = normalize_ignores_data(read_json(man_path, default={}) if man_path.is_file() else {})
        gid = str(game_id).strip()

        if not game_name and game_mgr:
            game = game_mgr.get_manifest_game(gid) or game_mgr.get_catalog_game(gid)
            if isinstance(game, dict):
                game_name = game.get("game_name")

        entry: dict[str, Any] = {
            "game_name": game_name or gid,
            "reason": reason or "Manual ignore",
            "ignored_at": datetime.now().isoformat(timespec="seconds"),
        }
        data[gid] = entry
        write_json(man_path, data)

        logger.info(f"Added manual ignore for {source_id}:{gid} ({entry['game_name']}) -> {man_path}")

        if game_mgr:
            game_mgr._ignores_data = None
            game_mgr.sync_game(gid)

        return entry

    @classmethod
    def remove_manual_ignore(
        cls,
        source_id: str,
        game_id: str,
        game_mgr: Any = None,
        base_dir: Path | None = None,
    ) -> bool:
        """Remove a manual ignore entry from ignores/<source_id>.json and re-sync the game."""
        man_path = cls.get_manual_ignores_path(source_id, base_dir=base_dir)
        if not man_path.is_file():
            return False

        data = normalize_ignores_data(read_json(man_path, default={}))
        gid = str(game_id).strip()
        if gid not in data:
            return False

        del data[gid]
        write_json(man_path, data)
        logger.info(f"Removed manual ignore for {source_id}:{gid} -> {man_path}")

        if game_mgr:
            game_mgr._ignores_data = None
            game_mgr.sync_game(gid)

        return True

    @classmethod
    def clear_ignores(
        cls,
        source_id: str | None = None,
        duplicates_only: bool = True,
        base_dir: Path | None = None,
        game_mgr: Any = None,
    ) -> int:
        """Clear generated duplicate ignores (and optionally root manual ignores) for a source_id."""
        cleared_count = 0
        base = Path(base_dir or BASE_DIR)

        gen_dir = base / "data" / "modules" / "ignoresgenerator" / "generated"
        if gen_dir.exists():
            if source_id:
                target_file = gen_dir / f"{source_id}.json"
                if target_file.is_file():
                    target_file.unlink()
                    cleared_count += 1
            else:
                for target_file in gen_dir.glob("*.json"):
                    target_file.unlink()
                    cleared_count += 1

        if not duplicates_only:
            ign_dir = base / "ignores"
            if ign_dir.exists():
                if source_id:
                    target_file = ign_dir / f"{source_id}.json"
                    if target_file.is_file():
                        target_file.unlink()
                        cleared_count += 1
                else:
                    for target_file in ign_dir.glob("*.json"):
                        if target_file.name.endswith(".dist.json"):
                            continue
                        target_file.unlink()
                        cleared_count += 1

        if game_mgr:
            game_mgr._ignores_data = None

        logger.info(f"Cleared {cleared_count} ignore file(s) (duplicates_only={duplicates_only})")
        return cleared_count
