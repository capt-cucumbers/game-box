import json
import logging
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

from game_box.core.utils import run_command

logger = logging.getLogger(__name__)

DISPLAYCATALOG_PRODUCTS_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products"
DISPLAYCATALOG_LOOKUP_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products/lookup"
DISPLAYCATALOG_SEARCH_URL = "https://displaycatalog.mp.microsoft.com/v7.0/productFamilies/autosuggest"
HTTP_TIMEOUT_SECONDS = 15
EXPLORER_PATH = "C:/Windows/explorer.exe"

_POWERSHELL_SCAN_SCRIPT = r"""
$drives = @(Get-PSDrive -PSProvider FileSystem | Select-Object -ExpandProperty Root)
$gamingApp = Get-AppxPackage -Name 'Microsoft.GamingApp' -ErrorAction SilentlyContinue |
    Select-Object -First 1 Name, PackageFamilyName, Version, InstallLocation
$pkgs = @(
    Get-AppxPackage |
        Where-Object {
            -not $_.IsFramework -and
            -not $_.IsResourcePackage -and
            $_.SignatureKind -eq 'Store'
        } |
        Select-Object Name, PackageFamilyName, PackageFullName, Version, InstallLocation
)
$startApps = @(Get-StartApps | Select-Object Name, AppID)
[pscustomobject]@{
    Drives      = $drives
    GamingApp   = $gamingApp
    StorePkgs   = $pkgs
    StartApps   = $startApps
} | ConvertTo-Json -Depth 4 -Compress
"""


def normalize_displaycatalog_url(url: str | None) -> str:
    """Normalize DisplayCatalog URLs (including scheme-relative // links) to HTTPS."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    return cleaned


def build_xbox_store_uri(product_id: str) -> str:
    """Build an msxbox:// product URI for triggering installs or opening store pages."""
    pid = str(product_id or "").strip().upper()
    return f"msxbox://game/?productId={pid}" if pid else ""


def build_apps_folder_args(aumid: str) -> str:
    """Build shell:AppsFolder launch arguments for a Windows Store AUMID."""
    clean = str(aumid or "").strip()
    return f"shell:AppsFolder\\{clean}" if clean else ""


def win_to_host_path(raw_path: str) -> Path:
    """Convert a Windows drive path to a host Path usable on Windows or WSL."""
    cleaned = str(raw_path or "").strip().strip('"')
    if sys.platform != "win32" and len(cleaned) >= 2 and cleaned[1] == ":":
        drive = cleaned[0].lower()
        rest = cleaned[2:].replace("\\", "/").lstrip("/")
        return Path(f"/mnt/{drive}/{rest}")
    return Path(cleaned)


def read_gaming_root_folder(drive_root: Path) -> Path | None:
    """Parse `<Drive>\\.GamingRoot` when present and return the configured game root."""
    marker = drive_root / ".GamingRoot"
    if not marker.is_file():
        return None
    try:
        raw = marker.read_bytes()
        # Layout: 'RGBX' magic (4 bytes) + 4 flag/version bytes + UTF-16LE folder path.
        if len(raw) > 8 and raw[:4] == b"RGBX":
            folder_name = raw[8:].decode("utf-16-le", errors="ignore").rstrip("\x00").strip()
            if folder_name:
                return drive_root / folder_name
    except Exception as e:
        logger.debug(f"Failed to parse .GamingRoot at {marker}: {e}")
    return None


def parse_microsoft_game_config(config_path: Path) -> dict[str, Any] | None:
    """Extract StoreId, TitleId, Identity, and executables from MicrosoftGame.config."""
    try:
        tree = ET.parse(config_path)
    except Exception as e:
        logger.debug(f"Failed to parse MicrosoftGame.config at {config_path}: {e}")
        return None

    root = tree.getroot()
    identity_el = root.find("Identity")
    store_id_el = root.find("StoreId")
    title_id_el = root.find("TitleId")
    shell_el = root.find("ShellVisuals")

    executables: list[dict[str, str]] = [
        {
            "name": str(exe_el.attrib.get("Name", "") or ""),
            "id": str(exe_el.attrib.get("Id", "") or ""),
            "target": str(exe_el.attrib.get("TargetDeviceFamily", "") or ""),
        }
        for exe_el in root.findall("./ExecutableList/Executable")
    ]

    store_id = (store_id_el.text or "").strip().upper() if store_id_el is not None else ""
    title_id_hex = (title_id_el.text or "").strip() if title_id_el is not None else ""
    title_id_dec = ""
    if title_id_hex:
        try:
            title_id_dec = str(int(title_id_hex, 16))
        except ValueError:
            title_id_dec = title_id_hex

    return {
        "config_path": str(config_path),
        "install_dir": str(config_path.parent),
        "identity_name": str(identity_el.attrib.get("Name", "") if identity_el is not None else ""),
        "version": str(identity_el.attrib.get("Version", "") if identity_el is not None else ""),
        "store_id": store_id,
        "title_id_hex": title_id_hex,
        "title_id_dec": title_id_dec,
        "display_name": str(shell_el.attrib.get("DefaultDisplayName", "") if shell_el is not None else ""),
        "executables": executables,
    }


def _extract_powershell_list(raw: Any) -> list[dict[str, Any]]:
    """Normalize ConvertTo-Json single-object vs array outputs into a list of dicts."""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []


def run_powershell_scan() -> dict[str, Any]:
    """Query installed Store packages, StartApps AUMIDs, and drives via PowerShell."""
    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if sys.platform != "win32" and not ps_exe:
        logger.debug("PowerShell executable not available; skipping local Xbox package scan.")
        return {}

    command = [
        ps_exe or "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        _POWERSHELL_SCAN_SCRIPT,
    ]
    result = run_command(command, timeout=30)
    if not result.get("success"):
        return {}

    stdout = str(result.get("stdout") or "").strip()
    if not stdout:
        return {}
    try:
        parsed = json.loads(stdout)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError as e:
        logger.debug(f"Failed to decode PowerShell JSON output: {e}")
        return {}


def pick_primary_aumid(
    start_apps: list[dict[str, str]],
    executables: list[dict[str, str]] | None = None,
) -> str:
    """Select the primary Windows launch AUMID from StartApps entries."""
    if not start_apps:
        return ""
    exe_ids = [str(exe.get("id") or "").strip().lower() for exe in (executables or []) if exe.get("id")]
    for exe_id in exe_ids:
        suffix = f"!{exe_id}"
        for entry in start_apps:
            app_id = str(entry.get("app_id") or "")
            if app_id.lower().endswith(suffix):
                return app_id
    for entry in start_apps:
        app_id = str(entry.get("app_id") or "")
        if app_id.lower().endswith(("!app", "!game")):
            return app_id
    return str(start_apps[0].get("app_id") or "")


def scan_local_xbox(extra_game_roots: list[Path] | None = None) -> dict[str, Any]:
    """Discover installed Store packages, Xbox game roots, and MicrosoftGame.config manifests."""
    data = run_powershell_scan()

    start_apps_by_pfn: dict[str, list[dict[str, str]]] = {}
    for entry in _extract_powershell_list(data.get("StartApps")):
        app_id = str(entry.get("AppID") or "").strip()
        if "!" in app_id:
            pfn = app_id.split("!", 1)[0]
            start_apps_by_pfn.setdefault(pfn, []).append({"name": str(entry.get("Name") or ""), "app_id": app_id})

    raw_drives = data.get("Drives") or []
    if isinstance(raw_drives, str):
        raw_drives = [raw_drives]
    drives: list[Path] = [win_to_host_path(str(d)) for d in raw_drives if d]

    root_candidates: list[Path] = [win_to_host_path(str(root)) for root in extra_game_roots or []]
    for drive in drives:
        gaming_root = read_gaming_root_folder(drive)
        if gaming_root is not None:
            root_candidates.append(gaming_root)
        root_candidates.append(drive / "XboxGames")

    xbox_roots: list[Path] = []
    seen_roots: set[str] = set()
    for candidate in root_candidates:
        key = str(candidate).lower()
        if key not in seen_roots and candidate.is_dir():
            seen_roots.add(key)
            xbox_roots.append(candidate)

    game_configs: list[dict[str, Any]] = []
    seen_configs: set[str] = set()
    for root_dir in xbox_roots:
        try:
            children = list(root_dir.iterdir())
        except OSError:
            children = []
        for child in children:
            if not child.is_dir():
                continue
            for cfg_candidate in (child / "Content" / "MicrosoftGame.config", child / "MicrosoftGame.config"):
                if cfg_candidate.is_file():
                    cfg_key = str(cfg_candidate).lower()
                    if cfg_key not in seen_configs:
                        seen_configs.add(cfg_key)
                        parsed = parse_microsoft_game_config(cfg_candidate)
                        if parsed is not None:
                            game_configs.append(parsed)

    packages_by_pfn: dict[str, dict[str, Any]] = {}
    packages_by_name: dict[str, dict[str, Any]] = {}
    xbox_root_pfns: set[str] = set()

    for pkg in _extract_powershell_list(data.get("StorePkgs")):
        pkg_name = str(pkg.get("Name") or "").strip()
        pfn = str(pkg.get("PackageFamilyName") or "").strip()
        install_loc = str(pkg.get("InstallLocation") or "").strip()
        version = str(pkg.get("Version") or "").strip()
        local_install = win_to_host_path(install_loc) if install_loc else None

        pkg_record: dict[str, Any] = {
            "name": pkg_name,
            "package_family_name": pfn,
            "version": version,
            "install_location": install_loc,
            "start_apps": start_apps_by_pfn.get(pfn, []),
        }
        if pfn:
            packages_by_pfn[pfn] = pkg_record
        if pkg_name:
            packages_by_name[pkg_name] = pkg_record

        has_game_cfg = False
        if local_install is not None:
            for cfg in (local_install / "MicrosoftGame.config", local_install / "Content" / "MicrosoftGame.config"):
                if not cfg.is_file():
                    continue
                has_game_cfg = True
                cfg_key = str(cfg).lower()
                if cfg_key not in seen_configs:
                    seen_configs.add(cfg_key)
                    parsed = parse_microsoft_game_config(cfg)
                    if parsed is not None:
                        parsed["package_family_name"] = pfn
                        parsed["install_location"] = install_loc
                        parsed["start_apps"] = start_apps_by_pfn.get(pfn, [])
                        game_configs.append(parsed)

        in_xbox_root = False
        if install_loc:
            low_loc = str(local_install or install_loc).lower()
            in_xbox_root = "xboxgames" in low_loc or any(low_loc.startswith(rk) for rk in seen_roots)
        if pfn and (has_game_cfg or in_xbox_root):
            xbox_root_pfns.add(pfn)

    for cfg in game_configs:
        pfn = str(cfg.get("package_family_name") or "").strip()
        if not pfn:
            matched_pkg = packages_by_name.get(str(cfg.get("identity_name") or "").strip())
            if matched_pkg:
                pfn = str(matched_pkg.get("package_family_name") or "").strip()
                cfg["package_family_name"] = pfn
        if pfn and pfn in packages_by_pfn:
            pkg_info = packages_by_pfn[pfn]
            cfg.setdefault("install_location", pkg_info["install_location"])
            cfg["start_apps"] = pkg_info["start_apps"]
            if not cfg.get("version"):
                cfg["version"] = pkg_info["version"]
            xbox_root_pfns.add(pfn)
        else:
            cfg["start_apps"] = start_apps_by_pfn.get(pfn, []) if pfn else []

    return {
        "gaming_app": data.get("GamingApp"),
        "xbox_roots": [str(p) for p in xbox_roots],
        "packages_by_pfn": packages_by_pfn,
        "start_apps_by_pfn": start_apps_by_pfn,
        "game_configs": game_configs,
        "xbox_root_pfns": xbox_root_pfns,
    }


def lookup_products_by_ids(
    product_ids: list[str],
    *,
    market: str = "US",
    language: str = "en-us",
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Fetch DisplayCatalog product records in batches of up to 20 Store ProductIds."""
    cleaned_ids = list(dict.fromkeys(pid.strip().upper() for pid in product_ids if str(pid or "").strip()))
    if not cleaned_ids:
        return []

    owned = session is None
    client = session or requests.Session()
    products: list[dict[str, Any]] = []
    try:
        for offset in range(0, len(cleaned_ids), 20):
            chunk = cleaned_ids[offset : offset + 20]
            try:
                resp = client.get(
                    DISPLAYCATALOG_PRODUCTS_URL,
                    params={"bigIds": ",".join(chunk), "market": market, "languages": language},
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
                if resp.status_code != 200:
                    logger.warning(f"DisplayCatalog batch lookup failed ({resp.status_code}) for {chunk}")
                    continue
                payload = resp.json()
                products.extend(p for p in (payload.get("Products") or []) if isinstance(p, dict))
            except Exception as e:
                logger.warning(f"DisplayCatalog batch lookup error for {chunk}: {e}")
    finally:
        if owned:
            client.close()
    return products


def lookup_product_by_alt_id(
    alt_type: str,
    value: str,
    *,
    market: str = "US",
    language: str = "en-us",
    session: requests.Session | None = None,
) -> dict[str, Any] | None:
    """Resolve a PackageFamilyName or decimal XboxTitleId via DisplayCatalog alternateId lookup."""
    clean_val = str(value or "").strip()
    if not clean_val:
        return None

    owned = session is None
    client = session or requests.Session()
    try:
        resp = client.get(
            DISPLAYCATALOG_LOOKUP_URL,
            params={"alternateId": alt_type, "Value": clean_val, "market": market, "languages": language},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            logger.warning(f"DisplayCatalog lookup ({alt_type}={clean_val}) returned HTTP {resp.status_code}")
            return None
        products = resp.json().get("Products") or []
        return products[0] if products and isinstance(products[0], dict) else None
    except Exception as e:
        logger.warning(f"DisplayCatalog lookup ({alt_type}={clean_val}) failed: {e}")
        return None
    finally:
        if owned:
            client.close()


def search_displaycatalog(
    query: str,
    *,
    market: str = "US",
    language: str = "en-us",
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Query Microsoft Store DisplayCatalog autosuggest restricted to Games."""
    clean_query = str(query or "").strip()
    if not clean_query:
        return []

    owned = session is None
    client = session or requests.Session()
    try:
        resp = client.get(
            DISPLAYCATALOG_SEARCH_URL,
            params={"market": market, "languages": language, "query": clean_query, "productFamilyNames": "Games"},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            logger.warning(f"DisplayCatalog search failed ({resp.status_code}) for '{clean_query}'")
            return []
        results = resp.json().get("Results") or []
        return [
            prod
            for bucket in results
            if isinstance(bucket, dict)
            for prod in (bucket.get("Products") or [])
            if isinstance(prod, dict)
        ]
    except Exception as e:
        logger.warning(f"DisplayCatalog search error for '{clean_query}': {e}")
        return []
    finally:
        if owned:
            client.close()
