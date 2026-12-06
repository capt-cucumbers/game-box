import ast
import glob
import logging
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame
from game_box.core.utils import read_json, run_command, split_cli_args, write_text_atomic
from game_box.sources.gog.auth import GOGRepocAuth
from game_box.sources.gog.config import GogConfig

logger = logging.getLogger(__name__)

SETUP_BAT_FILENAME = "!setup.bat"


def find_setup_installers(source_dir: str | Path) -> list[str]:
    """Glob for setup_*.exe installer files inside a GOG game directory."""
    if not Path(source_dir).is_dir():
        return []
    pattern = Path(glob.escape(str(source_dir))) / "setup_*.exe"
    return sorted(Path(f).name for f in glob.glob(str(pattern)))


def parse_installer_version(base_installer: str) -> str | None:
    """Extract a version string from a GOG setup_*.exe filename."""
    name = Path(base_installer).stem
    build_match = re.search(r"_\((\d+)\)$", name)
    build_no = build_match.group(1) if build_match else None

    parts = name.split("_")
    start_idx = 1 if parts[0].lower() == "setup" else 0
    for part in reversed(parts[start_idx:]):
        clean = part.strip("()")
        if re.match(r"^\d+(?:\.[0-9a-z][^_\s]*)*$", clean, re.I):
            return clean
    return build_no


def extract_gog_setup_info(installer_path: str | Path, innoextract_path: str | Path | None) -> dict[str, Any] | None:
    """Use innoextract to inspect a GOG setup executable and extract goggame-*.info."""
    if not innoextract_path or not Path(innoextract_path).exists():
        logger.warning(f"innoextract executable not found or not configured at: {innoextract_path}")
        return None

    parent_dir = Path(installer_path).parent
    with tempfile.TemporaryDirectory(dir=parent_dir) as temp_dir:
        try:
            list_cmd = [str(innoextract_path), "--list", str(installer_path)]
            result = run_command(list_cmd, capture_output=True, timeout=30)
            if not result["success"]:
                return None

            matches = re.findall(r'["\']?([^"\']*?goggame-.*\.info)["\']?', result["stdout"], re.IGNORECASE)
            if not matches:
                return None

            for target_file in matches:
                extract_cmd = [
                    str(innoextract_path),
                    "-e",
                    "-I",
                    str(target_file),
                    "-d",
                    str(temp_dir),
                    "-s",
                    str(installer_path),
                ]
                run_command(extract_cmd, capture_output=False, timeout=30)

                target_base = Path(target_file.replace("\\", "/")).name
                discover_pattern = Path(temp_dir) / "**" / target_base
                info_files = glob.glob(str(discover_pattern), recursive=True)

                if info_files and (data := read_json(info_files[0])):
                    for task in data.get("playTasks", []):
                        if task.get("isPrimary"):
                            data["path"] = task.get("path")
                            return data
        except Exception as e:
            logger.debug(f"Innoextract introspection failed: {e}")

    return None


def inspect_gog_installers(source_dir: str | Path, innoextract_path: str | Path | None) -> dict[str, Any]:
    """Scan GOG setup executables in source_dir and extract game metadata."""
    base_installer = None
    installer_info: dict[str, Any] = {}
    installers = find_setup_installers(source_dir)

    for installer in installers:
        extracted = extract_gog_setup_info(Path(source_dir) / installer, innoextract_path)
        if extracted:
            installer_info = extracted
            base_installer = installer
            break

    sorted_set = installers
    if base_installer:
        sorted_set = [base_installer] + [i for i in installers if i != base_installer]

    return {
        "game_id": installer_info.get("gameId"),
        "game_name": installer_info.get("name"),
        "application_path": installer_info.get("path"),
        "base_installer": base_installer,
        "sorted_installers": sorted_set,
        "game_version": parse_installer_version(base_installer) if base_installer else None,
        "raw": installer_info,
    }


def write_setup_bat(
    base_dir: Path,
    game_dir: str | Path | None,
    innoextract_path: str | Path | None,
    filename: str = SETUP_BAT_FILENAME,
    sorted_installers: Iterable[str] | None = None,
) -> bool:
    """Write the !setup.bat installer script into a GOG game directory with CRLF line endings."""
    game_dir_path = Path(game_dir) if game_dir else None
    if not game_dir_path or not game_dir_path.is_dir():
        return False

    template_path = base_dir / "templates" / "setup-gog.bat.template"
    target_path = game_dir_path / filename

    try:
        if not template_path.exists():
            logger.error(f"Setup bat template not found at {template_path}")
            return False

        installers = [str(item).replace('"', "").strip() for item in (sorted_installers or ()) if str(item).strip()]
        if not installers:
            installers = find_setup_installers(game_dir_path)
        installer_list = " ".join(f'"{name}"' for name in installers) if installers else "setup_*.exe"

        content = template_path.read_text(encoding="utf-8")
        content = content.replace("{{INNOEXTRACT_PATH}}", str(innoextract_path))
        content = content.replace("{{SORTED_INSTALLERS}}", installer_list)
        return write_text_atomic(target_path, content, encoding="utf-8", newline="\r\n")
    except Exception as e:
        logger.error(f"Failed to write setup.bat at {target_path}: {e}")
    return False


class GogGameManager(BaseGameManager):
    """Manages GOG.com library and installations using gogrepoc."""

    SETUP_BAT_FILENAME = SETUP_BAT_FILENAME

    def __init__(self, config: GogConfig) -> None:
        super().__init__(config)

    def _configure(self, config: Any) -> None:
        """Initialize gogrepoc/innoextract paths, authentication, and GOG hooks."""
        self.setup_bat_filename = self.SETUP_BAT_FILENAME
        self.game_root_dirs: list[Path] = list(getattr(config, "game_root_dirs", None) or [])

        self.gogrepoc_dir = getattr(config, "gogrepoc_dir", None)
        self.gogrepoc_venv_py = getattr(config, "gogrepoc_python_path", None)
        self.gogrepoc_path = getattr(config, "gogrepoc_path", None)
        self.gogrepoc_manifest_path = Path(self.gogrepoc_dir) / "gog-manifest.dat" if self.gogrepoc_dir else None
        self.innoextract_path = getattr(config, "innoextract_path", None)

        self.auth = GOGRepocAuth(
            gogrepoc_venv_py=self.gogrepoc_venv_py,
            gogrepoc_path=self.gogrepoc_path,
            gogrepoc_dir=self.gogrepoc_dir,
            gog_email=getattr(config, "gog_email", ""),
            gog_password=getattr(config, "gog_password", ""),
            gog_pass_path=getattr(config, "gog_pass_path", None),
        )

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)

        self.register_hook("post_update_manifest_game", self._on_post_update_manifest_game)
        self.register_hook("get_manifest_game_extra_fields", self._on_get_manifest_game_extra_fields)
        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)
        self.register_hook("get_uninstall_state_extra_fields", self._on_get_uninstall_state_extra_fields)

    # -- Data Management Helpers --

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame] | None:
        """Synchronize with GOG services via gogrepoc to rebuild the source catalog."""
        if not self._ensure_authorized():
            logger.warning("Auth failure; skipping catalog build.")
            return {}

        gog_assets = self._update_gogrepoc_data()
        if not gog_assets:
            return {}

        return self._parse_gogrepoc_data(gog_assets)

    def _update_gogrepoc_data(self) -> list[dict[str, Any]] | None:
        """Run gogrepoc update and return the parsed asset manifest."""
        logger.info("Syncing GOGREPOC asset cache...")
        if not self.gogrepoc_venv_py or not self.gogrepoc_path or not self.gogrepoc_manifest_path:
            logger.error("gogrepoc paths are not configured.")
            return None

        command = [
            str(self.gogrepoc_venv_py),
            str(self.gogrepoc_path),
            "update",
            "-os",
            "windows",
            "-lang",
            "en",
        ]

        try:
            result = run_command(command, cwd=str(Path(self.gogrepoc_path).parent), stream_output=True)
            if result["success"] and self.gogrepoc_manifest_path.exists():
                logger.info(f"Importing GOGREPOC manifest: {self.gogrepoc_manifest_path}")
                with Path(self.gogrepoc_manifest_path).open(encoding="utf-8") as f:
                    return ast.literal_eval(f.read())
        except Exception as e:
            logger.error(f"GOGREPOC manifest update failed: {e}")

        return None

    def _parse_gogrepoc_data(self, available_games: list[dict[str, Any]]) -> dict[str, CatalogGame]:
        """Normalize raw gogrepoc asset list into canonical CatalogGame entries."""
        catalog_data: dict[str, Any] = {}

        for game in available_games:
            game_id = str(game.get("id", ""))
            if not game_id:
                continue

            game_folder = game.get("folder_name") or game.get("slug") or game_id
            game_name = game.get("gog_data", {}).get("title") or game.get("long_title", game_folder)

            downloads = game.get("downloads", [])
            game_version = downloads[0].get("version") if downloads else ""

            catalog_data[game_id] = {
                "game_id": game_id,
                "source_id": self.source_id,
                "game_name": game_name or "Unknown",
                "game_folder": game_folder,
                "game_version": game_version or "",
                "hints": {"gog": game_id},
                "extras": {"source_folder": game_folder},
            }

        return catalog_data

    def _scan_installed_game(self, game_id: str) -> dict[str, Any] | None:
        """Optimized scan for a single GOG game installation directory."""
        game_folder = None
        if manifest_game := self.get_manifest_game(game_id):
            game_folder = manifest_game.get("game_folder")
        if not game_folder and (catalog_game := self.get_catalog_game(game_id)):
            game_folder = catalog_game.get("game_folder")
        if not game_folder:
            game_folder = str(game_id)

        for game_root in self.game_root_dirs:
            root_path = Path(game_root)
            if not root_path.exists():
                continue
            path = root_path / game_folder
            if path.is_dir():
                return {"game_dir": str(path), "game_folder": path.name}

        return None

    def _scan_installed_games(self) -> dict[str, Any]:
        """Scan configured game_root_dirs for installed GOG game directories."""
        folders = self.scan_root_folders(self.game_root_dirs)
        installed_games: dict[str, Any] = {}
        for folder_name, folder_path in folders.items():
            info = self._read_matching_game_info(folder_path)
            entry: dict[str, Any] = {
                "game_dir": str(folder_path),
                "game_folder": folder_name,
            }
            if info_id := str(info.get("game_id") or "").strip():
                entry["game_id"] = info_id
            installed_games[folder_name] = entry
        return installed_games

    def _get_installer_info(self, source_dir: str | Path) -> dict[str, Any]:
        """Inspect available GOG setup files in source_dir via innoextract."""
        return inspect_gog_installers(source_dir, self.innoextract_path)

    # -- Game Management Methods --

    def run_gogrepoc_command(self, extra_args: list[str] | None = None) -> bool:
        """Run an arbitrary gogrepoc CLI command."""
        logger.info("Running GOGREPOC command...")
        command = [str(self.gogrepoc_venv_py), str(self.gogrepoc_path)]
        for arg in extra_args or []:
            command.extend(split_cli_args(arg))

        result = run_command(command, cwd=str(Path(self.gogrepoc_path).parent), stream_output=True)
        return bool(result["success"])

    # -- Game Management Hooks --

    def _on_do_install(
        self,
        game_id: str,
        catalog_game: dict[str, Any],
        target_root_dir: str,
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Download a GOG game via gogrepoc into target_root_dir."""
        source_folder = (catalog_game.get("extras") or {}).get("source_folder") or catalog_game.get("game_folder")
        if not source_folder:
            result["error"] = f"Missing source folder metadata: {game_id}"
            return

        game_dir = str(Path(target_root_dir) / source_folder)
        command = [
            str(self.gogrepoc_venv_py),
            str(self.gogrepoc_path),
            "download",
            "-id",
            str(game_id),
            str(target_root_dir),
        ]
        if extra_args:
            command.extend(extra_args)

        cmd_result = run_command(command, cwd=str(Path(self.gogrepoc_path).parent), stream_output=True)
        if not cmd_result["success"]:
            result["error"] = f"GOGREPOC download failed: {game_id}"
            return

        if not Path(game_dir).exists():
            result["error"] = f"GOGREPOC download phase failed: {game_id}"
            return

        result["installed_info"] = {
            "game_dir": game_dir,
            "game_version": catalog_game.get("game_version", ""),
        }

    def _on_do_import(
        self,
        game_id: str,
        game_dir: str,
        catalog_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Register an existing local GOG installation without downloading."""
        result["installed_info"] = {"game_dir": game_dir}

    def _on_do_verify(
        self,
        game_id: str,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Verify a GOG installation via gogrepoc verify."""
        game_dir = manifest_game.get("game_dir") or ""
        game_root_dir = str(Path(game_dir).parent)

        command = [
            str(self.gogrepoc_venv_py),
            str(self.gogrepoc_path),
            "verify",
            game_root_dir,
            "-id",
            str(game_id),
        ]
        if extra_args:
            command.extend(extra_args)

        cmd_result = run_command(command, cwd=str(Path(self.gogrepoc_path).parent), stream_output=True)
        if not cmd_result["success"]:
            result["error"] = f"GOGREPOC verification failed: {game_id}"
            return

        result["installed_info"] = {"game_dir": game_dir}

    def _on_do_update(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Force-verify a GOG installation to apply pending updates."""
        game_dir = manifest_game.get("game_dir") or ""
        game_root_dir = str(Path(game_dir).parent)

        command = [
            str(self.gogrepoc_venv_py),
            str(self.gogrepoc_path),
            "verify",
            game_root_dir,
            "-id",
            str(game_id),
            "-forceverify",
        ]
        if extra_args:
            command.extend(extra_args)

        cmd_result = run_command(command, cwd=str(Path(self.gogrepoc_path).parent), stream_output=True)
        if not cmd_result["success"]:
            result["error"] = f"GOGREPOC update failed: {game_id}"
            return

        result["installed_info"] = {
            "game_dir": game_dir,
            "game_version": catalog_game.get("game_version", "") if catalog_game else "",
        }

    # -- Platform Hooks --

    def _on_get_manifest_game_extra_fields(
        self,
        game_id: str,
        overrides: dict[str, Any],
        manifest_game: dict[str, Any],
    ) -> None:
        """Initialize GOG installer fields inside manifest extras."""
        extras = dict(manifest_game.get("extras") or {})
        extras.setdefault("base_installer", "")
        extras.setdefault("sorted_installers", [])
        manifest_game["extras"] = extras

    def _on_get_install_state_extra_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None,
        state: dict[str, Any],
    ) -> None:
        """Populate installer info and application path inside manifest state/extras."""
        updates = updates or {}
        game_dir = updates.get("game_dir")
        if not game_dir:
            return

        installer_info = self._get_installer_info(game_dir)
        application_rel_path = ""
        if installer_info.get("application_path"):
            application_rel_path = "./" + str(Path("unpack") / installer_info["application_path"])

        extras = dict(state.get("extras") or {})
        extras.update(
            {
                "base_installer": installer_info.get("base_installer") or "",
                "sorted_installers": installer_info.get("sorted_installers", []),
            }
        )

        state.update(
            {
                "game_version": installer_info.get("game_version")
                or updates.get("game_version")
                or state.get("game_version", ""),
                "application_path": application_rel_path,
                "application_arguments": "",
                "extras": extras,
            }
        )

    def _on_get_uninstall_state_extra_fields(self, game_id: str, state: dict[str, Any]) -> None:
        """Clear GOG installer fields inside manifest extras on uninstall."""
        extras = dict(state.get("extras") or {})
        extras.update(
            {
                "base_installer": "",
                "sorted_installers": [],
            }
        )
        state["extras"] = extras

    def _on_post_update_manifest_game(
        self,
        game_id: str,
        game_data: dict[str, Any],
        game_dir: str | None,
        write_sidecars: bool,
    ) -> None:
        """Write the !setup.bat script into game_dir after each manifest update."""
        if game_dir and Path(game_dir).exists() and write_sidecars:
            extras = game_data.get("extras") or {}
            write_setup_bat(
                self.base_dir,
                game_dir,
                self.innoextract_path,
                self.setup_bat_filename,
                sorted_installers=extras.get("sorted_installers"),
            )
