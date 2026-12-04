# GameBox

[![CI](https://github.com/capt-cucumbers/game-box/actions/workflows/ci.yml/badge.svg)](https://github.com/capt-cucumbers/game-box/actions/workflows/ci.yml)
[![Python 3.11-3.13](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D6.svg)](https://www.microsoft.com/windows)

Python-based web console, desktop window, and CLI for managing PC games across Steam, Epic, GOG, Amazon, Xbox, and local/depot folders. It scans owned and installed games, links matching titles across stores, pulls metadata and artwork, tracks installs, and launches games from one local UI.

Developed primarily as a universal and highly extensible game library/installation manager, with a transparent data schema for game metadata and optional module integrations to push your games to any preferred launcher (e.g. LaunchBox, Playnite, or Steam).

## What It Does

- **Unified library management:** Scans owned and installed games across Steam, Epic, GOG, Amazon, Xbox, and local/archive folders into a consistent catalog and install manifest.
- **Web dashboard & desktop app:** Provides a local web UI and native desktop window with a live job terminal for syncing, interactive auth, filtering, link inspection, and per-game overrides.
- **Cross-store linking & metadata:** Matches titles across storefronts and automatically backfills missing metadata and artwork from configured providers while preserving custom overrides.
- **Extensible integrations & scheduling:** Supports optional modules for LaunchBox, Playnite, Steam non-Steam shortcuts, save backups, and duplicate-game ignores, with configurable background schedules.

---

## Requirements

**Windows only.** Depends on Windows process handling, filesystem paths, and Windows storefront tools.

- [Python](https://www.python.org/) 3.11–3.13 (in `PATH` or configured via `.python-path`)
- [Poetry](https://python-poetry.org/) (installed globally)
- **Bundled tools:** `Nile`, `Legendary`, and `gogrepoc` are vendored under `src/game_box/sources/`, and `innoextract` (used for GOG auto-extract) is bundled under `tools/innoextract/`.

## Installation

Run `setup.bat` from the repository root to create `.venv/`, install dependencies, download offline web client assets, set up the dedicated `gogrepoc` venv, and copy `.dist` config templates:

```powershell
setup.bat
```

Use `setup.bat --dev` to include `pytest` and `ruff`, or `setup.bat --config` to only create missing config files.

### Configuration & Data Layout

| Template | Live File | Purpose |
| :--- | :--- | :--- |
| `.env.dist` | `.env` | Web server host, port, and logging settings (`setup.bat`). |
| `config.dist.toml` | `config.toml` | `[global]` meta policy, `[meta.<manager>]`, and `[game.<manager>]` settings (`setup.bat`). |
| `registry.dist.toml` | `registry.toml` | Enabled `[source.<source_id>]` entries, manager wiring, modules, and source paths (`setup.bat`). |
| `modules.dist.toml` | `modules.toml` | Global module toggles, external tool paths, and defaults (`setup.bat`). |
| `schedule.dist.toml` | `schedule.toml` | Automated background sync, metadata, verify, and module schedules (`setup.bat`). |
| `ignores/*.dist.json` | `ignores/<source_id>.json` | Per-source manual ignore entries (`setup.bat`). |
| `overrides/*.dist.json` | `overrides/<source>.json` | Per-game metadata and execution path overrides (`setup.bat`). |
| `modules/backuphandler/profiles/*.dist.json` | `modules/backuphandler/profiles/<source>.json` | Optional per-source save-file backup profiles keyed by `game_id` (`setup.bat`). |
| `modules/ignoresgenerator/includes/*.dist.json` | `modules/ignoresgenerator/includes/<source>.json` | Optional `ignoresgenerator` manual/categorized include files (`<source>.json` and `<source>/*.json`, copied by `setup.bat`). |
| — | `data/linked_ids.json` | Cross-provider identity links keyed by `global_id`. |
| — | `data/sources/<source>/` | Source `catalog.json`, installed `manifest.json`, and cached auth tokens (e.g., `xbox`). |
| — | `data/app/jobs.db` | Web UI job history SQLite database. |

## Configuration

### 1. Web Server (`.env`)

Edit `.env` at the repository root to set the web server host, port, logging level, and optional API/job settings:

```dotenv
HOST=127.0.0.1
PORT=58000
LOG_LEVEL=INFO
# GAMEBOX_API_KEY=
```

### 2. Manager Settings (`config.toml`)

Edit `config.toml` to configure `[global]` meta policy defaults, `[meta.<manager>]` providers, and `[game.<manager>]` storefront credentials/tools:

```toml
[global]
backfill_metadata = true
backfill_media = true
search_min_confidence = 0.88
use_override_media = true

[meta.igdb]
enabled = true
igdb_client_id = ""
igdb_client_secret = ""

[meta.steam]
enabled = true
country = "US"
language = "english"
steamcmd_path = "C:/SteamCMD/steamcmd.exe"

[meta.xbox]
enabled = true
market = "US"
language = "en-us"

[game.steam]
steam_api_key = ""
steam_id = ""
steam_install_dir = "C:/Program Files (x86)/Steam"
steam_libraryfolders_vdf_path = "C:/Program Files (x86)/Steam/steamapps/libraryfolders.vdf"

[game.epic]
legendary_dir = "./src/game_box/sources/epic/legendary"
legendary_path = "./src/game_box/sources/epic/legendary/legendary.exe"
legendary_config_dir = "./data/sources/epic/legendary"

[game.xbox]
token_cache_dir = "./data/sources/xbox"
market = "US"
language = "en-us"
```

### 3. Xbox Source (`xbox`)

The built-in `xbox` source handles Microsoft Store / UWP and GDK PC games, resolving metadata and artwork through Microsoft Store DisplayCatalog (`[meta.xbox]`):

- **Authentication:** Run `.\run.bat cli -s xbox auth` (or sign in through the Web UI Terminal drawer). Uses Microsoft Live OAuth on `http://localhost:8080/auth/callback` (with manual callback URL/code fallback) and stores OAuth/XSTS tokens in `./data/sources/xbox/tokens.json`.
- **Catalog & local scan:** Pulls your Xbox Live TitleHub PC history and scans local installs via `Get-AppxPackage`, `Get-StartApps`, `<Drive>\.GamingRoot`, `MicrosoftGame.config`, and `game_root_dirs`.
- **Launching & store actions:** Launches installed games directly via AppX AUMID (`shell:AppsFolder\<PackageFamilyName>!<AppId>`), opens `msxbox://game/?productId=...` in the Xbox app for `install`, `verify`, `update`, `move`, and `--delete-files` uninstall operations, and skips writing `gamebox.info` / `config.bat` inside ACL-protected `WindowsApps` folders.

### 4. Custom & Folder Sources (`local` & `depot`)

GameBox includes two folder-based sources for games stored outside storefront clients. Both are **disabled by default (`enabled = false`)** in `registry.dist.toml`; you can enable them in `registry.toml` (`[source.local]` and `[source.depot]`):

- **`local`:** Scans already-installed game folders inside `game_root_dirs` directly into `manifest.json` (also supports `import`). Does not maintain a catalog or copy files from an archive root.
- **`depot`:** Scans archived/staged game folders in `source_root_dirs` into `catalog.json`, copies folders into `default_game_root_dir` on `install`, and tracks `verify`, `move`, and `remove` via `manifest.json`.

Example enabling `depot` (with directory paths) in `registry.toml`:

```toml
[source.local]
enabled = false
platform_id = "windows"
platform_name = "Windows"
source_id = "local"
source_name = "Local"
game_manager = "local"
metadata_managers = ["steam", "igdb"]
media_managers = ["steam", "igdb"]
source_modules = []
game_root_dirs = ["D:/Games/Local"]

[source.depot]
enabled = true
platform_id = "windows"
platform_name = "Windows"
source_id = "depot"
source_name = "Depot"
game_manager = "depot"
metadata_managers = ["steam", "igdb"]
media_managers = ["steam", "igdb"]
source_modules = ["launchboxupdater", "nonsteamupdater", "backuphandler"]
source_root_dirs = ["E:/GameArchive"]
default_game_root_dir = "D:/Games/Installed"
game_root_dirs = ["D:/Games/Installed"]
```

### 5. Extension Modules (`modules.toml`)

Configure tool paths, global source inclusion/exclusion (`global_sources` / `global_exclude_sources`), and enable or disable optional modules in `modules.toml` (per-source module availability is controlled in `registry.toml` via `[source.<id>].source_modules`, and global sweeps require each module in `[global].global_modules`):
- `launchboxupdater` — Syncs metadata and artwork to LaunchBox via the live **GameBox Sync Plugin (LaunchBox)** (`launchbox-gameboxsync-plugin`) HTTP bridge (`http://127.0.0.1:58100`), with optional auto-start of `LaunchBox.exe`.
- `playniteupdater` — Syncs metadata and artwork to Playnite 11 via the live **GameBox Sync Plugin (Playnite)** (`playnite-gameboxsync-plugin`) HTTP bridge (`http://127.0.0.1:58101`), with optional auto-start of `Playnite.DesktopApp.exe`.
- `nonsteamupdater` — Writes non-Steam shortcuts and grid artwork to Steam `shortcuts.vdf`.
- `backuphandler` — Runs save-file backup and restore profiles from `modules/backuphandler/profiles/<source_id>.json`.
- `ignoresgenerator` — Builds duplicate-game ignore lists using `LinkService` plus fuzzy title matching and `modules/ignoresgenerator/includes/`.

```toml
[launchboxupdater]
enabled = false
bridge_url = "http://127.0.0.1:58100"
bridge_token = ""
executable_path = ""
auto_start = false
check_launchbox_running = false
global_sources = []
global_exclude_sources = []

[playniteupdater]
enabled = false
bridge_url = "http://127.0.0.1:58101"
bridge_token = ""
executable_path = ""
auto_start = false
check_playnite_running = false
global_sources = []
global_exclude_sources = []

[nonsteamupdater]
enabled = false
non_steam_updater_dir = "C:/path/to/non-steam-game-updater"
check_steam_running = true
steam3_id = ""
global_sources = []
global_exclude_sources = []

[backuphandler]
enabled = false
backup_handler_dir = "C:/path/to/backup-handler"
profiles_dir = "modules/backuphandler/profiles"
mode = "versioning"
archive = true
archive_versions = true
archive_encrypt = false

[ignoresgenerator]
enabled = true
fuzzy_threshold = 0.82
priority = ["steam", "epic", "gog", "amazon", "xbox"]
includes_dir = "modules/ignoresgenerator/includes"
# exceptions = { steam = ["123456"] }
```

### 6. Background Schedules (`schedule.toml`)

Configure recurring and startup tasks (`sync`, `meta`, `verify`, and `module`) in `schedule.toml` (copied from `schedule.dist.toml`):

```toml
[global]
enabled = true
tick_seconds = 60
startup_delay_seconds = 15
skip_when_busy = true
max_catch_up_per_tick = 1

[task.source_sync]
enabled = true
operation = "sync"
sources = []
exclude_sources = ["xbox"]
run_on_startup = true
every = "6h"
min_interval = "2h"
catch_up = true

[task.meta_backfill]
enabled = true
operation = "meta"
every = "24h"
at = "04:00"
catch_up = true
```

---

## Usage

Run commands via `run.bat <command>` or open the app with `web.bat`:

### Desktop App & Web Dashboard

```powershell
# Launch native pywebview desktop window (http://127.0.0.1:58000)
.\run.bat desktop

# Start headless web server via launcher (http://127.0.0.1:58000)
.\run.bat web

# Launch or focus the desktop window, optionally filtered by source (-s) or search query (-g)
.\web.bat [-s <source_id>] [-g <query>]
```

When the UI opens during an active sync (including `startup_auto_sync`), the bottom **Terminal** drawer opens automatically to stream logs and handle interactive auth or management prompts.

### CLI Quick Commands

```powershell
# Sync libraries across all enabled sources
.\run.bat sync

# Sync a single source
.\run.bat cli -s epic sync

# Resolve cross-source links and prune orphaned records
.\run.bat cli link --prune

# List installed Steam titles
.\run.bat cli -s steam list --installed

# Download metadata and cover artwork for missing entries across all sources
.\run.bat meta

# Build duplicate-game ignore lists
.\run.bat ignores --fuzzy
```

## CLI Reference

### Bulk Commands (All Enabled Sources)

| Command | Description |
| :--- | :--- |
| `sync` | Sync owned (`catalog.json`) and installed (`manifest.json`) state across all sources. |
| `verify` | Verify installed game files across all sources. |
| `meta [--missing \| --all] [--download-meta \| --import-meta] [--metadata-only \| --media-only] [--force-metadata] [--force-media]` | Download or import metadata and artwork (`--all` re-runs every game). |
| `link [-g <game_id>] [--force-rederive] [--prune]` | Populate `data/linked_ids.json` across sources and optionally prune stale links. |
| `ignores [-s <source_id>] [--fuzzy] [--clear] [--skip-duplicates] [--skip-includes]` | Write duplicate-game ignores under `data/modules/ignoresgenerator/generated/` and `ignores_report.txt`. |

### Source-Specific Commands (`cli -s <source_id>`)

| Command | Description |
| :--- | :--- |
| `auth` | Authenticate with the storefront provider. |
| `sync [-g <game_id>]` | Sync `catalog.json` and `manifest.json` with disk or remote storefront state. |
| `list [--installed] [--not-installed] [--missing-manifest] [--missing-meta] [--updated]` | List games filtered by install, manifest, update, or metadata status. |
| `link [-g <game_id>] [--link provider=id ...] [--force-rederive]` | Derive or manually set cross-provider links for a source or game. |
| `launch -g <game_id>` | Launch an installed game executable (or AppX AUMID for Xbox). |
| `install -g <game_id> \| --missing \| --all` | Download or copy games into `default_game_root_dir`. |
| `import [--game-dir <path> \| --game-root-dir <path> \| --config-file <path>]` | Import existing local game folders into `manifest.json`. |
| `verify -g <game_id> \| --all` | Verify local game files. |
| `update -g <game_id> \| --updated \| --all` | Apply game updates or refresh manifest entries. |
| `move -g <game_id> --target-root-dir <path>` | Move game files and sidecars to a new root directory. |
| `remove -g <game_id> [--delete-files]` | Uninstall games or remove manifest records. |
| `meta -g <game_id> \| --missing \| --all` | Fetch/backfill (`--download-meta`) or import (`--import-meta`) metadata and media. |
| `ignore <game_id> [--reason <text>]` / `unignore <game_id>` / `clear-ignores [--all]` | Manage per-source ignores in `ignores/<source_id>.json`. |
| `override <game_id> [fields...]` / `override-remove <game_id> [--field <name>]` / `overrides-list [--json]` | Manage per-game overrides in `overrides/<source_id>.json`. |

### Module Operations (`cli -s <source_id> <module>`)

| Command | Description |
| :--- | :--- |
| `launchbox (-g <game_id> \| --all) [--import-game] [--update-media]` | Push metadata and artwork into LaunchBox via the GameBox Sync Plugin HTTP bridge. |
| `playnite (-g <game_id> \| --all) [--import-game] [--update-media]` | Push metadata and artwork into Playnite 11 via plugin HTTP bridge. |
| `nonsteam (-g <game_id> \| --all) --update-shortcut` | Update non-Steam shortcuts and grid art in Steam. |
| `backuphandler (-g <game_id> \| --all) [--backup \| --restore]` | Run save-game backup and restore profiles. |

See [CLI.md](CLI.md) for the full CLI parameter reference and [API.md](API.md) for the HTTP & SSE `/api/v1` API reference.

## Related Projects

- **[`launchbox-gameboxsync-plugin`](https://github.com/capt-cucumbers/launchbox-gameboxsync-plugin)** — LaunchBox plugin that pulls game manifest data over GameBox's HTTP API, triggers sync/metadata jobs, and receives live pushes.
- **[`playnite-gameboxsync-plugin`](https://github.com/capt-cucumbers/playnite-gameboxsync-plugin)** — Playnite 11 extension that pulls game manifest data over GameBox's HTTP API, triggers sync/metadata jobs, and receives live pushes.
- **[`launchbox-manifestsync-plugin`](https://github.com/capt-cucumbers/launchbox-manifestsync-plugin)** — Standalone LaunchBox plugin for syncing local manifest files and media.
- **[`playnite-manifestsync-plugin`](https://github.com/capt-cucumbers/playnite-manifestsync-plugin)** — Standalone Playnite 11 extension for syncing local manifest files and media.
- **[`launchbox-game-updater`](https://github.com/capt-cucumbers/launchbox-game-updater)** — Standalone CLI/TUI tool for pushing manifest records and artwork into LaunchBox.
- **[`non-steam-game-updater`](https://github.com/capt-cucumbers/non-steam-game-updater)** — Standalone CLI/TUI tool for managing non-Steam shortcuts and grid art in Steam.
- **[`backup-handler`](https://github.com/buswedg/backup-handler)** — Save-game backup and versioning CLI used by the `backuphandler` module.
