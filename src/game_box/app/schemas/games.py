from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from game_box.app.schemas.common import ConflictPolicyType


class GamesListResponse(BaseModel):
    """Paginated response payload for GET /api/v1/games."""

    items: list[dict[str, Any]]
    total: int
    limit: int
    offset: int


class GameDetailResponse(BaseModel):
    """Resolved game inspection payload for GET /api/v1/games/{source_id}/{game_id}."""

    source_id: str
    source_name: str
    platform_id: str
    platform_name: str
    game_id: str
    game_name: str
    manifest: dict[str, Any] | None = None
    catalog: dict[str, Any] | None = None
    overrides: dict[str, Any]
    effective_links: dict[str, str]
    derived_links: dict[str, str]
    link_overrides: dict[str, str]
    global_id: str | None = None
    states: list[str]
    is_installed: bool
    is_ignored: bool
    cover_url: str
    hero_url: str


class GameLaunchResponse(BaseModel):
    """Fast non-blocking response payload for POST /api/v1/games/{source_id}/{game_id}/launch."""

    status: str
    source_id: str
    game_id: str
    launched: bool


class OpenDirRequest(BaseModel):
    """Payload for POST /api/v1/games/{source_id}/{game_id}/open-dir."""

    target: Literal["metadata", "media", "game"]


class OpenDirResponse(BaseModel):
    """Response payload for POST /api/v1/games/{source_id}/{game_id}/open-dir."""

    status: str
    target: Literal["metadata", "media", "game"]
    path: str


class GameOverridePatchRequest(BaseModel):
    """Structured partial update body for PATCH /api/v1/games/{source_id}/{game_id}/overrides."""

    model_config = ConfigDict(extra="allow")

    game_name: str | None = None
    application_path: str | None = None
    application_arguments: str | None = None
    config_app_path: str | None = None
    config_app_arguments: str | None = None
    dosbox_config_path: str | None = None
    dosbox_version_path: str | None = None
    status: str | None = None
    progress: str | None = None
    is_favorite: bool | None = None
    is_broken: bool | None = None
    is_portable: bool | None = None
    is_hidden: bool | None = None
    use_dosbox: bool | None = None
    metadata_source: str | None = None
    metadata_id: str | None = None
    media_source: str | None = None
    media_id: str | None = None
    metadata_sources: list[str] | None = None
    media_sources: list[str] | None = None
    linked_ids: dict[str, str] | None = None
    metadata: dict[str, Any] | None = None
    media: dict[str, Any] | None = None


class GameLinksUpdateRequest(BaseModel):
    """Payload for PUT /api/v1/games/{source_id}/{game_id}/links."""

    links: dict[str, str] | None = None
    merge: bool = True
    force_rederive: bool = False


class GameIgnoreRequest(BaseModel):
    """Optional reason body for POST /api/v1/games/{source_id}/{game_id}/ignore."""

    reason: str | None = None


class GameMoveRequest(BaseModel):
    """Optional destination body for POST /api/v1/games/{source_id}/{game_id}/move."""

    target_dir: str | None = None
    extra_args: list[str] | None = None
    conflict_policy: ConflictPolicyType | None = None
