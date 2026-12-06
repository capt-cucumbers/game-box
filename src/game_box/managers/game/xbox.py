import logging
import os
from pathlib import Path
from typing import Any

import requests

from game_box.core.base.managers.game_manager import BaseGameManager
from game_box.core.base.models import CatalogGame
from game_box.core.utils import sanitize_filename
from game_box.sources.xbox.auth import XboxAuth
from game_box.sources.xbox.config import XboxConfig
from game_box.sources.xbox.helpers import (
    EXPLORER_PATH,
    HTTP_TIMEOUT_SECONDS,
    build_apps_folder_args,
    build_xbox_store_uri,
    lookup_product_by_alt_id,
    parse_microsoft_game_config,
    pick_primary_aumid,
    scan_local_xbox,
    win_to_host_path,
)

logger = logging.getLogger(__name__)

TITLEHUB_URL_TEMPLATE = (
    "https://titlehub.xboxlive.com/users/xuid({xuid})/titles/titlehistory/decoration/detail,gamePass"
)


def _is_protected_install_dir(game_dir: str | Path | None) -> bool:
    """Return True when game_dir points into WindowsApps protected MSIX storage."""
    if not game_dir:
        return False
    return "windowsapps" in str(game_dir).lower()


def _extract_last_played(title_entry: dict[str, Any]) -> str:
    """Extract lastTimePlayed ISO timestamp from a TitleHub entry if available."""
    history = title_entry.get("titleHistory")
    if isinstance(history, dict):
        return str(history.get("lastTimePlayed") or "").strip()
    return str(title_entry.get("lastTimePlayed") or "").strip()


class XboxGameManager(BaseGameManager):
    """Manages Xbox Live PC catalog sync and local UWP/GDK game installations."""

    def __init__(self, config: XboxConfig, *, run_auto_sync: bool = True) -> None:
        super().__init__(config, run_auto_sync=run_auto_sync)

    def _configure(self, config: Any) -> None:
        """Initialize Xbox configuration, OAuth provider, local roots, and hooks."""
        self.market: str = str(getattr(config, "market", "US") or "US").strip()
        self.language: str = str(getattr(config, "language", "en-us") or "en-us").strip()
        self.game_root_dirs: list[Path] = [Path(p) for p in (getattr(config, "game_root_dirs", None) or [])]

        token_dir = getattr(config, "token_cache_dir", None) or (
            self.base_dir / "data" / "sources" / (self.source_id or "xbox")
        )
        self.token_path: Path = Path(token_dir) / "tokens.json"
        client_id = str(getattr(config, "client_id", "") or "").strip() or None
        self.auth = XboxAuth(token_path=self.token_path, client_id=client_id)

        self.session: requests.Session = requests.Session()
        self._pfn_product_id_cache: dict[str, str] = {}

        self.register_hook("do_install", self._on_do_install)
        self.register_hook("do_import", self._on_do_import)
        self.register_hook("do_verify", self._on_do_verify)
        self.register_hook("do_update", self._on_do_update)
        self.register_hook("do_remove", self._on_do_remove)

        self.register_hook("get_manifest_game_extra_fields", self._on_get_manifest_game_extra_fields)
        self.register_hook("get_install_state_extra_fields", self._on_get_install_state_extra_fields)

    # -- Shell & Permission Helpers --

    @staticmethod
    def _open_uri(uri: str) -> None:
        """Launch a Windows shell URI or AppsFolder target via os.startfile."""
        startfile = getattr(os, "startfile", None)
        if startfile is None:
            raise OSError("os.startfile is unavailable on this platform.")
        startfile(uri)

    def _write_game_info(self, game_dir: str | None, game_data: dict[str, Any]) -> bool:
        """Write gamebox.info unless the package resides inside ACL-protected WindowsApps."""
        if _is_protected_install_dir(game_dir):
            return False
        try:
            return super()._write_game_info(game_dir, game_data)
        except OSError as e:
            logger.debug(f"Skipping gamebox.info write in protected directory {game_dir}: {e}")
            return False

    def _write_config_bat(self, game_dir: str | None, manager_path: str) -> bool:
        """Write config.bat unless the package resides inside ACL-protected WindowsApps."""
        if _is_protected_install_dir(game_dir):
            return False
        try:
            return super()._write_config_bat(game_dir, manager_path)
        except OSError as e:
            logger.debug(f"Skipping config.bat write in protected directory {game_dir}: {e}")
            return False

    # -- Game Management Hooks --

    def install_game(
        self,
        game_id: str,
        target_root_dir: str | Path | None = None,
        **kwargs: Any,
    ) -> Any:
        """Open the Xbox app install flow without requiring a pre-created root folder."""
        if target_root_dir is None:
            default_root = Path(self.default_game_root_dir) if self.default_game_root_dir else None
            if default_root is None or not default_root.exists():
                target_root_dir = self.base_dir
        return super().install_game(game_id, target_root_dir=target_root_dir, **kwargs)

    def _on_do_install(
        self,
        game_id: str,
        catalog_game: dict[str, Any],
        target_root_dir: str,
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Trigger an Xbox Store/App install via msxbox:// URI and wait for sync confirmation."""
        display_name = self._get_display_name(game_id)
        store_uri = build_xbox_store_uri(game_id) or "msxbox://home"
        logger.info(f"Triggering Xbox app installation for {display_name}...")

        self._open_uri(store_uri)
        if not self._confirm_action(
            f"Complete installation for {display_name} in the Xbox app, then press Enter/Confirm to sync..."
        ):
            result["error"] = f"Xbox install cancelled or timed out waiting for confirmation for {display_name}."
            return

        installed_info = self._scan_installed_game(game_id)
        if not installed_info:
            result["error"] = f"Failed to detect installed Xbox package for {display_name}."
            return

        result["installed_info"] = installed_info

    def _on_do_import(
        self,
        game_id: str,
        game_dir: str,
        catalog_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Import an already-installed Xbox/Store game directory or registered package."""
        display_name = self._get_display_name(game_id)
        installed_info = self._scan_installed_game(game_id)
        if installed_info:
            result["installed_info"] = installed_info
            return

        host_dir = win_to_host_path(game_dir)
        cfg = None
        for candidate in (host_dir / "MicrosoftGame.config", host_dir / "Content" / "MicrosoftGame.config"):
            if candidate.is_file():
                cfg = parse_microsoft_game_config(candidate)
                if cfg is not None:
                    break

        if cfg is None:
            result["error"] = f"No installed Xbox package or MicrosoftGame.config found for {display_name}."
            return

        cat_extras = (catalog_game or {}).get("extras") or {}
        cat_pfn = str(cat_extras.get("pfn") or "").strip()
        cat_tid = str(cat_extras.get("title_id") or "").strip()
        cfg_store_id = str(cfg.get("store_id") or "").strip().upper()
        cfg_tid = str(cfg.get("title_id_dec") or "").strip()
        cfg_identity = str(cfg.get("identity_name") or "").strip()

        matches = (
            (cfg_store_id and cfg_store_id == str(game_id).strip().upper())
            or (cat_tid and cfg_tid == cat_tid)
            or (cat_pfn and cfg_identity and cat_pfn.lower().startswith(f"{cfg_identity.lower()}_"))
        )
        if not matches:
            result["error"] = f"MicrosoftGame.config in {game_dir} does not match {display_name} ({game_id})."
            return

        result["installed_info"] = {
            "game_dir": str(cfg.get("install_dir") or game_dir),
            "game_version": str(cfg.get("version") or ""),
            "application_path": build_xbox_store_uri(game_id),
            "application_arguments": "",
            "extras": {
                "pfn": cat_pfn,
                "title_id": cfg_tid or cat_tid,
                "aumid": "",
            },
        }

    def _on_do_verify(
        self,
        game_id: str,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Open Xbox store page for file verification/repair and re-scan local state."""
        display_name = self._get_display_name(game_id)
        logger.info(f"Opening Xbox app verification page for {display_name}...")

        self._open_uri(build_xbox_store_uri(game_id) or "msxbox://home")
        if not self._confirm_action(
            f"Use 'Verify and Repair' under Manage for {display_name} in the Xbox app, then confirm to sync..."
        ):
            result["error"] = f"Xbox verify cancelled or timed out waiting for confirmation for {display_name}."
            return

        installed_info = self._scan_installed_game(game_id)
        if not installed_info:
            result["error"] = f"Failed to verify Xbox installation state for {display_name}."
            return

        result["installed_info"] = installed_info

    def _on_do_update(
        self,
        game_id: str,
        catalog_game: dict[str, Any] | None,
        manifest_game: dict[str, Any],
        extra_args: list[str] | None,
        result: dict[str, Any],
    ) -> None:
        """Open Xbox store page to check/apply updates and re-scan local state."""
        display_name = self._get_display_name(game_id)
        logger.info(f"Opening Xbox app update page for {display_name}...")

        self._open_uri(build_xbox_store_uri(game_id) or "msxbox://home")
        if not self._confirm_action(f"Confirm once updates are complete for {display_name} in the Xbox app to sync..."):
            result["error"] = f"Xbox update cancelled or timed out waiting for confirmation for {display_name}."
            return

        installed_info = self._scan_installed_game(game_id)
        if not installed_info:
            result["error"] = f"Failed to verify updated Xbox installation for {display_name}."
            return

        result["installed_info"] = installed_info

    def _on_do_remove(self, game_id: str, game_dir: str, delete_files: bool, result: dict[str, Any]) -> None:
        """Prompt user to uninstall MSIX/Xbox packages safely without direct directory deletion."""
        display_name = self._get_display_name(game_id)
        if delete_files:
            logger.info(f"Opening Xbox app for uninstalling {display_name}...")
            self._open_uri(build_xbox_store_uri(game_id) or "ms-settings:appsfeatures")
            if not self._confirm_action(f"Confirm once {display_name} has been uninstalled in the Xbox app/Windows..."):
                result["error"] = f"Xbox uninstall cancelled or timed out waiting for confirmation for {display_name}."
                return
        result["files_handled"] = True

    def _on_get_manifest_game_extra_fields(
        self,
        game_id: str,
        overrides: dict[str, Any],
        manifest_game: dict[str, Any],
    ) -> None:
        """Populate default Xbox extras and store URI on manifest entries."""
        catalog_game = self.get_catalog_game(game_id) or {}
        cat_extras = catalog_game.get("extras")
        merged_extras = dict(manifest_game.get("extras") or {})
        if isinstance(cat_extras, dict):
            for key, value in cat_extras.items():
                if key not in merged_extras or merged_extras[key] in ("", None):
                    merged_extras[key] = value
        if merged_extras:
            manifest_game["extras"] = merged_extras

        if not overrides.get("application_path") and not manifest_game.get("application_path"):
            manifest_game["application_path"] = build_xbox_store_uri(game_id)

    def _on_get_install_state_extra_fields(
        self,
        game_id: str,
        updates: dict[str, Any] | None,
        state: dict[str, Any],
    ) -> None:
        """Populate AUMID / Explorer launch path and Xbox extras on installed state."""
        existing = self.get_manifest_game(game_id) or {}
        catalog_game = self.get_catalog_game(game_id) or {}

        merged_extras: dict[str, Any] = {}
        for source_dict in (catalog_game, existing, updates or {}):
            raw_extras = source_dict.get("extras")
            if isinstance(raw_extras, dict):
                merged_extras.update(raw_extras)
        if merged_extras:
            state["extras"] = merged_extras

        aumid = str(merged_extras.get("aumid") or "").strip()
        if aumid:
            state["application_path"] = EXPLORER_PATH
            state["application_arguments"] = build_apps_folder_args(aumid)
        elif updates and updates.get("application_path"):
            state["application_path"] = str(updates["application_path"])
            state["application_arguments"] = str(updates.get("application_arguments") or "")
        elif not state.get("application_path"):
            state["application_path"] = build_xbox_store_uri(game_id)
            state["application_arguments"] = ""

    # -- Game Management Methods --

    def launch_game(self, game_id: str, **kwargs: Any) -> bool:
        """Launch an installed Xbox game via shell:AppsFolder\\<AUMID> or custom override."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        app_path = str(manifest_game.get("application_path") or "").strip()
        app_args = str(manifest_game.get("application_arguments") or "").strip()
        norm_app_path = app_path.replace("\\", "/").lower()

        if app_path and norm_app_path != EXPLORER_PATH.lower() and not norm_app_path.startswith("msxbox:"):
            return super().launch_game(game_id, **kwargs)

        display_name = self._get_display_name(game_id)
        game_dir = manifest_game.get("game_dir")
        for app in manifest_game.get("addl_apps", []):
            if app.get("auto_run_before"):
                self._run_additional_app(app, game_dir, wait=True)

        aumid = str((manifest_game.get("extras") or {}).get("aumid") or "").strip()
        if not aumid and "shell:appsfolder\\" in app_args.lower():
            idx = app_args.lower().find("shell:appsfolder\\")
            aumid = app_args[idx + len("shell:appsfolder\\") :].strip().strip('"')

        launch_target = build_apps_folder_args(aumid) if aumid else build_xbox_store_uri(game_id)
        if not launch_target:
            logger.error(f"No AUMID or Store ProductId available to launch {display_name}.")
            return False

        logger.info(f"Launching {display_name} via {launch_target}...")
        try:
            self._open_uri(launch_target)
            return True
        except Exception as e:
            logger.error(f"Failed to launch {display_name}: {e}")
            return False

    def move_game(
        self,
        game_id: str,
        target_root_dir: str | Path | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> bool:
        """Recognize an Xbox drive relocation after user moves the package in the Xbox app."""
        if not (manifest_game := self.get_manifest_game(game_id)) or not manifest_game.get("is_installed"):
            logger.error(f"Game not found in manifest or not marked as installed: {game_id}")
            return False

        current_dir = str(manifest_game.get("game_dir") or "")
        display_name = self._get_display_name(game_id)

        self._open_uri(build_xbox_store_uri(game_id) or "ms-settings:appsfeatures")
        if not self._confirm_action(
            f"Move {display_name} in the Xbox app (Manage > Files > Change drive), then confirm to sync..."
        ):
            logger.warning(f"Xbox move cancelled or timed out waiting for confirmation for {display_name}.")
            return False

        installed_info = self._scan_installed_game(game_id)
        if not installed_info:
            logger.error(f"Failed to locate {display_name} after move.")
            return False

        new_game_dir = str(installed_info.get("game_dir") or "")
        if not new_game_dir or Path(new_game_dir) == Path(current_dir):
            logger.error("Game directory has not changed after Xbox move.")
            return False

        if not self._update_manifest_game(manifest_game, updates={"game_dir": new_game_dir}):
            logger.error(f"Failed to update manifest entry for {display_name}")
            return False

        logger.info(f"Successfully moved {display_name} to {new_game_dir}")
        return True

    # -- Catalog & Installed Package Discovery --

    def _build_known_id_maps(
        self,
        current_data: dict[str, Any] | None = None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Build PFN -> ProductId and TitleId -> ProductId lookup maps from known catalog/manifest."""
        pfn_to_id: dict[str, str] = {}
        tid_to_id: dict[str, str] = {}

        sources: list[dict[str, Any]] = []
        if isinstance(current_data, dict):
            sources.append(current_data)
        if self._catalog_data:
            sources.append(self._catalog_data)
        if self._manifest_data:
            sources.append(self._manifest_data)

        for store in sources:
            for gid, entry in store.items():
                if not isinstance(entry, dict):
                    continue
                extras = entry.get("extras") or {}
                pfn = str(extras.get("pfn") or "").strip()
                tid = str(extras.get("title_id") or "").strip()
                if pfn and gid and pfn not in pfn_to_id:
                    pfn_to_id[pfn] = str(gid)
                if tid and gid and tid not in tid_to_id:
                    tid_to_id[tid] = str(gid)

        return pfn_to_id, tid_to_id

    def _resolve_store_id_for_package(
        self,
        *,
        store_id: str,
        pfn: str,
        title_id: str,
        pfn_to_id: dict[str, str],
        tid_to_id: dict[str, str],
    ) -> str:
        """Resolve canonical 12-char Store ProductId via config, local cache, or DisplayCatalog."""
        clean_store_id = str(store_id or "").strip().upper()
        if clean_store_id:
            if pfn:
                self._pfn_product_id_cache[pfn] = clean_store_id
            return clean_store_id

        if pfn:
            if pfn in self._pfn_product_id_cache:
                return self._pfn_product_id_cache[pfn]
            if pfn in pfn_to_id:
                resolved = pfn_to_id[pfn]
                self._pfn_product_id_cache[pfn] = resolved
                return resolved

        if title_id and title_id in tid_to_id:
            resolved = tid_to_id[title_id]
            if pfn:
                self._pfn_product_id_cache[pfn] = resolved
            return resolved

        product: dict[str, Any] | None = None
        if pfn:
            product = lookup_product_by_alt_id(
                "PackageFamilyName",
                pfn,
                market=self.market,
                language=self.language,
                session=self.session,
            )
        if product is None and title_id:
            product = lookup_product_by_alt_id(
                "XboxTitleId",
                title_id,
                market=self.market,
                language=self.language,
                session=self.session,
            )

        resolved_pid = str((product or {}).get("ProductId") or "").strip().upper()
        if resolved_pid:
            if pfn:
                self._pfn_product_id_cache[pfn] = resolved_pid
            return resolved_pid

        return pfn or title_id

    def _build_catalog_data(self, current_data: dict[str, CatalogGame] | None = None) -> dict[str, CatalogGame]:
        """Fetch Xbox TitleHub PC Store history and merge local Xbox installations."""
        if not self._ensure_authorized():
            logger.warning("Xbox auth failure; skipping catalog build.")
            return {}

        headers = self.auth.get_auth_headers("2") if self.auth else {}
        xuid = self.auth.xuid if self.auth else ""
        if not headers or not xuid:
            logger.warning("Missing Xbox authorization headers or XUID; skipping catalog build.")
            return {}

        pfn_to_id, tid_to_id = self._build_known_id_maps(current_data=current_data)
        local_scan = scan_local_xbox(extra_game_roots=self.game_root_dirs)
        for cfg in local_scan.get("game_configs") or []:
            cfg_pfn = str(cfg.get("package_family_name") or "").strip()
            cfg_store_id = str(cfg.get("store_id") or "").strip().upper()
            cfg_tid = str(cfg.get("title_id_dec") or "").strip()
            if cfg_pfn and cfg_store_id:
                pfn_to_id.setdefault(cfg_pfn, cfg_store_id)
            if cfg_tid and cfg_store_id:
                tid_to_id.setdefault(cfg_tid, cfg_store_id)

        titles = self._fetch_titlehub_pc_titles(xuid=xuid, headers=headers)
        catalog_data: dict[str, Any] = {}

        for entry in titles:
            pfn = str(entry.get("pfn") or "").strip()
            title_id = str(entry.get("titleId") or "").strip()
            name = str(entry.get("name") or "").strip()
            if not pfn or not name:
                continue

            game_id = self._resolve_store_id_for_package(
                store_id="",
                pfn=pfn,
                title_id=title_id,
                pfn_to_id=pfn_to_id,
                tid_to_id=tid_to_id,
            )
            if not game_id:
                continue

            game_pass_block = entry.get("gamePass")
            is_gp = bool(isinstance(game_pass_block, dict) and game_pass_block.get("isGamePass"))

            catalog_data[game_id] = {
                "game_id": game_id,
                "source_id": self.source_id,
                "game_name": name,
                "game_folder": sanitize_filename(name) or game_id,
                "hints": {"xbox": game_id},
                "extras": {
                    "pfn": pfn,
                    "title_id": title_id,
                    "last_played": _extract_last_played(entry),
                    "on_game_pass_now": is_gp,
                },
            }

        # Include locally installed Xbox PC games that have not yet appeared in TitleHub history.
        installed_local = self._scan_installed_games_from_snapshot(
            local_scan=local_scan,
            pfn_to_id=pfn_to_id,
            tid_to_id=tid_to_id,
        )
        for game_id, info in installed_local.items():
            if game_id in catalog_data:
                continue
            name = str(info.get("game_name") or game_id)
            extras = dict(info.get("extras") or {})
            catalog_data[game_id] = {
                "game_id": game_id,
                "source_id": self.source_id,
                "game_name": name,
                "game_folder": str(info.get("game_folder") or sanitize_filename(name) or game_id),
                "hints": {"xbox": game_id},
                "extras": {
                    "pfn": str(extras.get("pfn") or ""),
                    "title_id": str(extras.get("title_id") or ""),
                    "last_played": "",
                    "on_game_pass_now": False,
                },
            }

        logger.info(f"Xbox catalog build complete ({len(catalog_data)} PC titles)")
        return catalog_data  # type: ignore[return-value]

    def _fetch_titlehub_pc_titles(self, *, xuid: str, headers: dict[str, str]) -> list[dict[str, Any]]:
        """Query Xbox TitleHub history and keep Store PFN-tagged titles."""
        url = TITLEHUB_URL_TEMPLATE.replace("{xuid}", xuid)
        try:
            resp = self.session.get(url, params={"maxItems": 500}, headers=headers, timeout=HTTP_TIMEOUT_SECONDS)
            if not resp.ok:
                logger.error(f"Xbox TitleHub request failed ({resp.status_code}): {resp.text[:250]}")
                return []
            raw_titles = resp.json().get("titles") or []
        except Exception as e:
            logger.error(f"Xbox TitleHub request error: {e}")
            return []

        return [item for item in raw_titles if isinstance(item, dict) and str(item.get("pfn") or "").strip()]

    def _scan_installed_games(self) -> dict[str, Any]:
        """Scan local PowerShell Appx/StartApps/GamingRoot state for installed Xbox titles."""
        local_scan = scan_local_xbox(extra_game_roots=self.game_root_dirs)
        pfn_to_id, tid_to_id = self._build_known_id_maps()
        return self._scan_installed_games_from_snapshot(
            local_scan=local_scan,
            pfn_to_id=pfn_to_id,
            tid_to_id=tid_to_id,
        )

    def _scan_installed_games_from_snapshot(
        self,
        *,
        local_scan: dict[str, Any],
        pfn_to_id: dict[str, str],
        tid_to_id: dict[str, str],
    ) -> dict[str, Any]:
        """Convert a scan_local_xbox snapshot into BaseGameManager installed_info records."""
        installed: dict[str, Any] = {}
        packages_by_pfn: dict[str, dict[str, Any]] = local_scan.get("packages_by_pfn") or {}
        xbox_root_pfns: set[str] = set(local_scan.get("xbox_root_pfns") or set())
        seen_pfns: set[str] = set()

        def _folder_for_dir(raw_dir: str, fallback_name: str) -> str:
            if raw_dir:
                p = Path(raw_dir)
                if p.name.lower() == "content" and p.parent.name:
                    return p.parent.name
                if p.name:
                    return p.name
            return sanitize_filename(fallback_name) or "XboxGame"

        for cfg in local_scan.get("game_configs") or []:
            pfn = str(cfg.get("package_family_name") or "").strip()
            title_id = str(cfg.get("title_id_dec") or "").strip()
            store_id = str(cfg.get("store_id") or "").strip().upper()
            game_id = self._resolve_store_id_for_package(
                store_id=store_id,
                pfn=pfn,
                title_id=title_id,
                pfn_to_id=pfn_to_id,
                tid_to_id=tid_to_id,
            )
            if not game_id:
                continue

            install_dir = str(cfg.get("install_location") or cfg.get("install_dir") or "").strip()
            name = str(cfg.get("display_name") or cfg.get("identity_name") or game_id).strip()
            aumid = pick_primary_aumid(cfg.get("start_apps") or [], cfg.get("executables") or [])
            app_path = EXPLORER_PATH if aumid else build_xbox_store_uri(game_id)
            app_args = build_apps_folder_args(aumid) if aumid else ""

            installed[game_id] = {
                "game_id": game_id,
                "game_name": name,
                "game_dir": install_dir,
                "game_folder": _folder_for_dir(install_dir, name),
                "game_version": str(cfg.get("version") or "").strip(),
                "application_path": app_path,
                "application_arguments": app_args,
                "extras": {
                    "pfn": pfn,
                    "title_id": title_id,
                    "aumid": aumid,
                },
            }
            if pfn:
                seen_pfns.add(pfn)

        # Match UWP/Store packages without MicrosoftGame.config (in Xbox roots or known TitleHub catalog).
        candidate_pfns = sorted((xbox_root_pfns | (set(pfn_to_id) & set(packages_by_pfn))) - seen_pfns)
        for pfn in candidate_pfns:
            pkg = packages_by_pfn.get(pfn)
            if not pkg:
                continue
            game_id = self._resolve_store_id_for_package(
                store_id="",
                pfn=pfn,
                title_id="",
                pfn_to_id=pfn_to_id,
                tid_to_id=tid_to_id,
            )
            if not game_id or game_id in installed:
                continue

            install_dir = str(pkg.get("install_location") or "").strip()
            start_apps = pkg.get("start_apps") or []
            start_name = str(start_apps[0].get("name") or "").strip() if start_apps else ""
            name = start_name or str(pkg.get("name") or game_id).strip()
            aumid = pick_primary_aumid(start_apps)
            app_path = EXPLORER_PATH if aumid else build_xbox_store_uri(game_id)
            app_args = build_apps_folder_args(aumid) if aumid else ""

            installed[game_id] = {
                "game_id": game_id,
                "game_name": name,
                "game_dir": install_dir,
                "game_folder": _folder_for_dir(install_dir, name),
                "game_version": str(pkg.get("version") or "").strip(),
                "application_path": app_path,
                "application_arguments": app_args,
                "extras": {
                    "pfn": pfn,
                    "title_id": "",
                    "aumid": aumid,
                },
            }

        return installed

    def _scan_installed_game(self, game_id: str) -> dict[str, Any] | None:
        """Scan for a single installed Xbox title by ProductId."""
        scanned = self._scan_installed_games()
        clean = str(game_id or "").strip()
        return scanned.get(clean.upper()) or scanned.get(clean)
