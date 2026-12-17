# GameBox CLI Reference

This document provides a detailed overview of the Command Line Interface (CLI) options, commands, parameters, and invocation variations.

---

## Invocation Syntax

The GameBox CLI uses a root router (`cli.py`) that delegates commands to active source managers or cross-source orchestrators.

```bash
# Run a command for a specific source:
run.bat cli --source-id <source_id> <command> [options]

# Run a bulk command across all enabled sources:
run.bat cli <command> [options]
```

### Global Options

* **`-s`**, **`--source-id`** `<source_id>`
  - Targets a specific configured game source (e.g., `steam`, `gog`, `epic`, `amazon`, `xbox`, or enabled `local` / `depot` from `registry.toml`).
  - Required for single-source commands. Omit `--source-id` / `-s` for bulk commands.
* **`-v`**, **`--verbose`**
  - Enables DEBUG log verbosity.

---

## Commands Summary

### Core Commands

| Command | Bulk Allowed | Description |
| :--- | :---: | :--- |
| **`auth`** | No | Authenticates with the source storefront provider when supported. |
| **`sync`** | Yes | Syncs remote/client libraries and local installs into `catalog.json` and `manifest.json`. |
| **`list`** | No | Displays games for a source with optional status filters. |
| **`link`** | Yes | Resolves or manually pins cross-provider links in `data/linked_ids.json`. |
| **`launch`** | No | Launches an installed game using the source's platform launcher. |
| **`install`** | No | Downloads (or copies for `depot`) and installs games into `default_game_root_dir`. |
| **`import`** | No | Registers unmanaged local game directories into `manifest.json`. |
| **`verify`** | Yes | Verifies installation directory file integrity. |
| **`update`** | No | Applies pending storefront client updates or manual manifest field updates. |
| **`move`** | No | Relocates installed game directories and sidecars across drives/roots. |
| **`remove`** | No | Uninstalls files and/or removes entries from `manifest.json`. |
| **`meta`** | Yes | Fetches/backfills or imports metadata (`!metadata.info`) and media (`!media.info`, `Images/`). |
| **`ignore`** / **`unignore`** / **`clear-ignores`** | No | Manages per-source ignores in `ignores/<source_id>.json`. |
| **`override`** / **`override-remove`** / **`overrides-list`** | No | Manages flat per-game overrides in `overrides/<source_id>.json`. |

### Global Module Commands (Cross-Source)

| Command | Description |
| :--- | :--- |
| **`ignores`** | Detects duplicate ignores using `LinkService` + fuzzy matching and writes `data/modules/ignoresgenerator/ignores_report.txt`. |
| **`launchbox`** | Synchronizes manifest metadata and media assets with LaunchBox across globally eligible sources. |
| **`playnite`** | Synchronizes manifest metadata and media assets with Playnite 11 across globally eligible sources. |
| **`nonsteam`** | Updates Steam non-Steam shortcuts and artwork across globally eligible sources. |

### Source Module Subcommands (Requires `-s <source_id>`)

| Subcommand | Description |
| :--- | :--- |
| **`launchbox`** | Synchronizes manifest metadata and media assets for one source with LaunchBox via the live bridge. |
| **`playnite`** | Synchronizes manifest metadata and media assets for one source with Playnite 11 via the live bridge. |
| **`nonsteam`** | Manages non-Steam shortcuts and grid artwork for one source in Steam `shortcuts.vdf`. |
| **`backuphandler`** | Executes save-file backup and restoration profiles. |

---

## Core Command Reference

### `auth`
Runs the interactive or browser-assisted authentication flow for sources with configured auth providers (`amazon`, `epic`, `gog`, `xbox`).

* **Usage**:
  ```bash
  run.bat cli -s <source_id> auth
  ```

---

### `sync`
Synchronizes `data/sources/<source_id>/catalog.json` and `manifest.json` with storefront client state and on-disk directories.

* **Usage**:
  ```bash
  # Single source (or single game)
  run.bat cli -s <source_id> sync [-g <game_id>]

  # Bulk across all enabled sources
  run.bat cli sync
  ```
* **Options**:
  - **`-g`**, **`--game-id`** `<game_id>`
    Sync a single specific game ID instead of the full source library.

---

### `list`
Lists games matching specific installation, manifest, update, or metadata states.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> list [filters]
  ```
* **Filters**:
  - **`--installed`** — Installed games only.
  - **`--not-installed`** — Owned/catalog games not currently installed.
  - **`--missing-manifest`** — Games missing from `manifest.json`.
  - **`--missing-meta`** — Installed games missing metadata.
  - **`--updated`** — Games with pending updates available.

---

### `link`
Resolves cross-provider IDs into `data/linked_ids.json` across sources or pins explicit provider links for a single game.

* **Usage**:
  ```bash
  # Bulk resolve (all sources) and optionally prune orphaned records
  run.bat cli link [-g <game_id>] [--force-rederive] [--prune]

  # Source-level resolve or manual pin
  run.bat cli -s <source_id> link [-g <game_id>] [--link provider=id ...] [--force-rederive]
  ```
* **Options**:
  - **`-g`**, **`--game-id`** `<game_id>`
    Restrict resolution to a specific `game_id` (required when using `--link`).
  - **`--link`** `<provider=id ...>`
    Explicitly pin one or more provider IDs (e.g., `--link igdb=1942 steam=400`).
  - **`--force-rederive`**
    Clear previously derived links before re-deriving cross-source matches.
  - **`--prune`** *(Bulk only)*
    Remove orphaned `global_id` records absent from all enabled source manifests.

---

### `launch`
Launches an installed game via its source platform or configured executable override.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> launch -g <game_id>
  ```
* **Required Parameters**:
  - **`-g`**, **`--game-id`** `<game_id>`
    The unique game identifier within `<source_id>`.

---

### `install`
Installs or unpacks/copies a game from your source catalog to a target folder.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> install [options]
  ```
* **Targets (Mutually Exclusive - Required)**:
  - **`-g`**, **`--game-id`** `<game_id>` — Install a specific game.
  - **`--missing`** — Install all catalog games missing from `manifest.json`.
  - **`--all`** — Process installations for all catalog games.
  - **`--config-file`** `<path>` — JSON file listing game objects/IDs to install.
* **Additional Parameters**:
  - **`--target-root-dir`** `<path>` — Destination root directory overriding `default_game_root_dir`.
  - **`--extra-args`** `<args...>` — Extra arguments forwarded to the underlying downloader/utility.

---

### `import`
Registers existing unmanaged local game directories directly into `manifest.json`.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> import [options]
  ```
* **Targets (Mutually Exclusive - Required)**:
  - **`--game-dir`** `<path>` — Path to a single game folder to import.
  - **`--game-root-dir`** `<path>` — Path containing multiple game subfolders to import.
  - **`--config-file`** `<path>` — JSON file listing directories/games to import.
* **Single Game Options (`--game-dir`)**:
  - **`--identifier`** `<game_id>` — Assign an explicit custom `game_id`.
  - **`--game-name`** `<name>` — Assign an explicit game title.

---

### `verify`
Performs integrity verification on installed game directories.

* **Usage**:
  ```bash
  # Single source
  run.bat cli -s <source_id> verify (-g <game_id> | --all) [--extra-args ...]

  # Bulk across all sources
  run.bat cli verify
  ```

---

### `update`
Checks for and applies storefront client updates or updates manifest attributes.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> update (-g <game_id> | --updated | --all) [--updates <json>] [--extra-args ...]
  ```
* **Additional Parameters**:
  - **`--updates`** `<json_string>` — Raw JSON fields to merge into a single game's manifest entry (`-g` required).
  - **`--extra-args`** `<args...>` — Extra arguments passed to the source client.

---

### `move`
Relocates a game folder (plus local sidecars when configured) to a new root directory.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> move (-g <game_id> | --all) --target-root-dir <path> [--extra-args ...]
  ```

---

### `remove`
Removes manifest entries and optionally deletes installed game files from disk.

* **Usage**:
  ```bash
  run.bat cli -s <source_id> remove (-g <game_id> | --all) [--delete-files] [--force]
  ```

---

### `meta`
Downloads/backfills or imports game metadata and media assets via `MetaOrchestrator`.

* **Usage**:
  ```bash
  # Single source
  run.bat cli -s <source_id> meta [options]

  # Bulk across all enabled sources (skips sources without configured providers)
  run.bat cli meta [--missing | --all] [--download-meta | --import-meta] [--metadata-only | --media-only] [--force-metadata] [--force-media]
  ```
* **Targets (Mutually Exclusive - Required for Single Source)**:
  - **`-g`**, **`--game-id`** `<game_id>` — Process metadata for a single game.
  - **`--missing`** — Process all games missing metadata.
  - **`--all`** — Process all manifest games.
* **Actions & Flags**:
  - **`--download-meta`** — Query configured APIs (Steam, Epic, GOG, Amazon, Xbox DisplayCatalog, IGDB) and backfill missing fields/artwork (Default).
  - **`--import-meta`** — Import existing local `!metadata.info` / `!media.info` sidecar files offline.
  - **`--metadata-only`** — Fetch/import and update only metadata (`!metadata.info` + `manifest.metadata`).
  - **`--media-only`** — Fetch/import and update only media (`!media.info`, `Images/`, + `manifest.media`).
  - **`--metadata-source`** `<provider>` — Pin preferred primary metadata provider (requires `--game-id`).
  - **`--metadata-id`** `<id>` — Pin explicit metadata provider ID (requires `--game-id`).
  - **`--media-source`** `<provider>` — Pin preferred primary media provider (requires `--game-id`).
  - **`--media-id`** `<id>` — Pin explicit media provider ID (requires `--game-id`).
  - **`--link`** `<provider=id ...>` — Pin cross-provider ID(s) in `data/linked_ids.json` before running (requires `--game-id`).
  - **`--metadata-root-dir`** `<path>` — Override centralized metadata root directory.
  - **`--media-root-dir`** `<path>` — Override centralized media root directory.
  - **`--force-metadata`** — Ignore cached raw JSON payloads under `<metadata_dir>/raw/<provider>.json`.
  - **`--force-media`** — Re-download `Images/raw/` assets and re-process `Images/processed/` (preserves `Images/override/` when `[meta].use_override_media = true`).
  - **`--force-rederive`** — Re-derive cross-provider links before fetching metadata/media.

---

### `ignore` / `unignore` / `clear-ignores`
Manages ignored games in `ignores/<source_id>.json`.

```bash
run.bat cli -s <source_id> ignore <game_id> [--reason "Duplicate on Steam"]
run.bat cli -s <source_id> unignore <game_id>
run.bat cli -s <source_id> clear-ignores [--all]
```

---

### `override` / `override-remove` / `overrides-list`
Manages flat per-game overrides in `overrides/<source_id>.json`.

```bash
run.bat cli -s <source_id> override <game_id> \
  [--game-name "Custom Title"] [--metadata-source igdb] [--metadata-id 1942] \
  [--media-source steam] [--media-id 2344520] \
  [--link igdb=1942] [--developers "Studio A; Studio B"] [--publishers "Pub"] \
  [--date YYYY-MM-DD] [--genres "Action; RPG"] [--play-modes "Single-player"] \
  [--features "Controller Support"] [--tags "Sci-Fi"] [--series "Series"] \
  [--age-ratings "ESRB M"] [--critic-score 88] [--community-score 91] \
  [--web-link wikipedia=https://en.wikipedia.org/...] [--description "..."] \
  [--exe "Binaries/Game.exe"] [--args "-dx12"]

run.bat cli -s <source_id> override-remove <game_id> [--field <field_name> ...]
run.bat cli -s <source_id> overrides-list [--json]
```

---

## Global Module Reference

### `ignores`
Detects cross-source duplicate ignores using `LinkService` (`data/linked_ids.json`) and fuzzy title matching, writing duplicates to `data/modules/ignoresgenerator/generated/<source_id>.json` and generating `data/modules/ignoresgenerator/ignores_report.txt` (including module includes under `modules/ignoresgenerator/includes/`).

* **Usage**:
  ```bash
  run.bat cli ignores [options]
  ```
* **Options**:
  - **`-s`**, **`--source-id`** `<source_id>` — Restrict generated duplicate ignores to a specific source.
  - **`--clear`** — Clear generated duplicate ignore files (preserves `modules/ignoresgenerator/includes/` and root `ignores/`).
  - **`--fuzzy`** — Enable fuzzy matching for unlinked duplicate detection.
  - **`--skip-duplicates`** — Skip automatic duplicate detection (refreshes report from includes only).
  - **`--skip-includes`** — Skip reporting `modules/ignoresgenerator/includes/` entries.

### `launchbox`
Synchronizes game metadata and media assets across all globally eligible sources (`registry.toml` `[global].global_modules`, filtered by each source's `source_modules` plus optional `[launchboxupdater].global_sources` / `global_exclude_sources` in `modules.toml`).

```bash
run.bat cli launchbox [--all] [--import-game] [--update-media] [-s <source_id>] [-g <game_id>]
```

### `playnite`
Synchronizes game metadata and media assets across all globally eligible sources via the Playnite 11 bridge plugin.

```bash
run.bat cli playnite [--all] [--import-game] [--update-media] [-s <source_id>] [-g <game_id>]
```

### `nonsteam`
Updates Steam non-Steam shortcuts and artwork across all globally eligible sources (skipping sources such as `steam` that do not enable `"nonsteamupdater"` in `source_modules`, plus optional `global_sources` / `global_exclude_sources` filters).

```bash
run.bat cli nonsteam [--all] [--update-shortcut] [-s <source_id>] [-g <game_id>]
```

---

## Source Module Reference (Requires `-s <source_id>`)

### `launchbox`
Synchronizes game metadata and media assets with LaunchBox via the live GameBox Sync Plugin bridge.

```bash
run.bat cli -s <source_id> launchbox (-g <game_id> | --all) [--import-game] [--update-media]
```

### `playnite`
Synchronizes game metadata and media assets with Playnite 11 via the live GameBox Sync Plugin bridge.

```bash
run.bat cli -s <source_id> playnite (-g <game_id> | --all) [--import-game] [--update-media]
```

### `nonsteam`
Manages non-Steam shortcuts and grid artwork in Steam's `shortcuts.vdf`.

```bash
run.bat cli -s <source_id> nonsteam (-g <game_id> | --all) --update-shortcut
```

### `backuphandler`
Runs save-file backup and restoration profiles configured per source under `modules/backuphandler/profiles/<source_id>.json` (keyed by `game_id`).

```bash
run.bat cli -s <source_id> backuphandler (-g <game_id> | --all) [--backup | --restore]
```

---

## Source Tool Passthroughs (Requires `-s <source_id>`)

Sources with vendored CLI tools expose a direct passthrough subcommand forwarding remaining arguments to the underlying client:

```bash
run.bat cli -s amazon nile [args...]
run.bat cli -s epic legendary [args...]
run.bat cli -s gog gogrepoc [args...]
```
