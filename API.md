# GameBox HTTP & SSE API v1 Reference

GameBox exposes a versioned REST and Server-Sent Events (SSE) API under `/api/v1` alongside the unversioned liveness probe `GET /health` and interactive OpenAPI documentation at `GET /docs`.

## 1. Security & Authentication

- **Localhost Origin/Host Protection:** Incoming requests are restricted to configured local hosts (`127.0.0.1`, `localhost`, `::1`, or configured `HOST`). State-changing browser requests enforce same-origin validation.
- **Optional API Key (`GAMEBOX_API_KEY`):** When `GAMEBOX_API_KEY` is set in `.env` or environment variables, all `/api/v1/*` endpoints require either:
  - `X-API-Key: <key>`
  - `Authorization: Bearer <key>`
  - `?api_key=<key>` (convenience fallback for browser `EventSource` SSE streams)
  - `GET /health`, static assets, UI fragments, and `/api/v1/media/*` remain accessible without headers.

## 2. Standard Error Envelope

All `/api/v1/*` error responses (validation, authentication, conflicts, not-found) use a uniform envelope:

```json
{
  "error": {
    "code": "job_conflict",
    "message": "A conflicting job is already active.",
    "details": {
      "conflict_job_id": "38f9e...",
      "category": "remove",
      "lock_group": "library_write"
    }
  }
}
```

## 3. Category Scheduler, Queueing & Idempotency

Background operations execute via a single-worker category scheduler (`MAX_CONCURRENT_JOBS=1`, `PENDING_QUEUE_MAX=16` by default):

| Category | Lock Group | Default Behavior | Notes |
| :--- | :--- | :--- | :--- |
| `sync`, `meta`, `link`, `check` | `library_write` | `coalesce` | Pending requests with matching `(category, operation, payload)` reuse the queued job (`200`, `"deduplicated": true`). Distinct payloads queue FIFO (`202`, `"status": "pending"`). |
| `install`, `update`, `verify`, `import`, `module` | `game_files` / `library_write` | `queue` | Queued FIFO behind active jobs (`202`, `"status": "pending"`). |
| `remove`, `move`, `clean`, `backup`, `auth` | `library_write` / `game_files` / `auth` | `reject` (global-exclusive) | Returns `409 job_conflict` when busy unless `"conflict_policy": "queue"` is passed. |

- **Per-Request Override:** Pass `"conflict_policy": "queue"` or `"conflict_policy": "reject"` in job submission bodies to override category defaults.
- **Explicit Deduplication:** Supply header `Idempotency-Key: <token>` (max 128 chars) to coalesce across both running and pending jobs (`200`, `"deduplicated": true`).

## 4. Endpoints

### System & Events
- `GET /health` — Unauthenticated liveness probe (`status`, `app`, `version`, `api_version`).
- `GET /api/v1/system/capabilities` — Runtime auth state, queue settings, enabled sources, providers, and global modules.
- `GET /api/v1/events` — Global SSE event stream (`job.queued`, `job.started`, `job.finished`, `manifest.updated`, `overrides.updated`, `desktop.navigate`), supporting `?after=` or `Last-Event-ID`.
- `POST /api/v1/desktop/open` — Focus the pywebview desktop window and optionally navigate (`source_id`, `game_id`, `url`).

### Sources & Manifests
- `GET /api/v1/sources` — List configured sources, game counts, capabilities, and `ETag` (`If-None-Match` -> `304`).
- `GET /api/v1/sources/{source_id}/status` — Source inventory breakdown by status.
- `GET /api/v1/sources/{source_id}/manifest` — Normalized manifest map (`?game_id=`, `?reload=`, `?updated_since=`), with `ETag` (`304`).
- `GET /api/v1/sources/{source_id}/overrides` — Active overrides for a source.
- `POST /api/v1/sources/{source_id}/sync` | `auth` | `install` | `update` | `verify` | `move` | `remove` | `import` — Schedule source operations (`202` / `200`).
- `GET` / `POST` / `DELETE /api/v1/sources/{source_id}/ignores` — Inspect, add, or clear per-source ignores.
- `POST /api/v1/manifests/entries` — Batch fetch normalized manifest records for explicit `{source_id, game_id}` targets with `ETag` (`304`).

### Games & Media
- `GET /api/v1/games` — Paginated library search (`source_id`, `q`, `state`, `installed`, `ignored`, `missing_meta`, `missing_media`, `has_update`, `sort`: `game_name` | `added_at` | `source`, `limit`, `offset`).
- `GET /api/v1/games/{source_id}/{game_id}` — Detailed game state, overrides, derived/effective links, and artwork URLs.
- `POST /api/v1/games/{source_id}/{game_id}/launch` — Non-blocking immediate game launch (`200`).
- `POST /api/v1/games/{source_id}/{game_id}/sync` | `install` | `update` | `verify` | `move` | `remove` — Single-game job operations (`202` / `200`).
- `POST` / `DELETE /api/v1/games/{source_id}/{game_id}/ignore` — Ignore or unignore a game immediately (`200`).
- `POST /api/v1/games/{source_id}/{game_id}/open-dir` — Open resolved `metadata`, `media`, or `game` folder (`200`).
- `PATCH` / `DELETE /api/v1/games/{source_id}/{game_id}/overrides` — Update or remove per-game overrides (`200`).
- `PUT /api/v1/games/{source_id}/{game_id}/links` — Merge, replace, or re-derive provider links (`200`).
- `GET /api/v1/media/{source_id}/{game_id}/{image_type}` — Serve local artwork or fallback placeholder.

### Meta & Cross-Source Operations
- `GET /api/v1/meta/providers` — List active metadata/media providers and capabilities.
- `POST /api/v1/meta/jobs` — Download or import metadata/media (`mode`: `"download"|"import"`, `scope`: `"meta"|"metadata"|"media"`, `selection`: `"targets"|"missing"|"all"`). Global/source imports (`missing`/`all`) restrict `scope` to `"meta"` (`422` otherwise).
- `POST /api/v1/meta/links` — Schedule cross-source link resolution (`202` / `200`).
- `POST /api/v1/meta/check` — Return immediate metadata/media completeness summary (`200`).
- `POST /api/v1/meta/search` — Search an active provider by query or game identity (`200`).
- `POST /api/v1/operations/sync` | `update` | `verify` | `ignores` & `DELETE /api/v1/operations/ignores` — Library-wide operations (`202` / `200`).
- `GET /api/v1/modules` & `POST /api/v1/modules/run` — List and invoke registered global/platform/game module hooks.

### Jobs
- `GET /api/v1/jobs` — Paginated job list (`status`, `category`, `limit`, `offset`).
- `DELETE /api/v1/jobs` — Clear job history (`?only_completed=true|false`).
- `GET /api/v1/jobs/{job_id}` — Fetch single job record with `title`, `operation`, `lock_group`, `started_at`, `finished_at`, `result`, and `error`.
- `DELETE /api/v1/jobs/{job_id}` — Delete a finished job and its disk log.
- `POST /api/v1/jobs/{job_id}/cancel` — Cancel a queued job immediately or interrupt an active worker thread.
- `POST /api/v1/jobs/{job_id}/input` — Submit interactive prompt input for a waiting job.
- `GET /api/v1/jobs/{job_id}/events` — Cursor-resumable SSE stream emitting `snapshot`, `log`, `prompt`, `prompt_cleared`, `status`, and keepalives.
- `GET /api/v1/jobs/{job_id}/log` — Return tail log lines from disk (`?limit=`).
