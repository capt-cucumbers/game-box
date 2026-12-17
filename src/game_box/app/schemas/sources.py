from typing import Any, Literal

from pydantic import BaseModel, Field

from game_box.app.schemas.common import ConflictPolicyType


class SourceSummary(BaseModel):
    """Summary metadata for a single configured game source."""

    source_id: str
    source_name: str
    platform_id: str
    platform_name: str
    manifest_key: str
    game_count: int
    has_metadata: bool = False
    has_media: bool = False
    auto_sync: bool = False
    updated_at: str | None = None


class SourcesListResponse(BaseModel):
    """Response payload for GET /api/v1/sources."""

    sources: list[SourceSummary]
    total: int


class SourceStatusResponse(BaseModel):
    """Aggregated inventory state summary for GET /api/v1/sources/{source_id}/status."""

    source_id: str
    source_name: str
    platform_id: str
    platform_name: str
    total: int
    counts: dict[str, int]
    games: list[dict[str, Any]]


class SourceManifestResponse(BaseModel):
    """Response payload for GET /api/v1/sources/{source_id}/manifest."""

    source_id: str
    source_name: str
    platform_id: str
    platform_name: str
    manifest_key: str
    total: int
    updated_at: str | None = None
    entries: dict[str, Any]


class SourceActionRequest(BaseModel):
    """Base body for simple source actions accepting optional conflict_policy."""

    conflict_policy: ConflictPolicyType | None = None


class SourceSyncRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/sync."""

    game_id: str | None = None
    force: bool = True
    conflict_policy: ConflictPolicyType | None = None


class SourceInstallRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/install."""

    game_id: str | None = None
    selection: Literal["single", "missing", "all"] = "single"
    target_dir: str | None = None
    extra_args: list[str] | None = None
    conflict_policy: ConflictPolicyType | None = None


class SourceUpdateRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/update."""

    game_id: str | None = None
    selection: Literal["single", "updated", "all"] = "single"
    updates: dict[str, Any] | None = None
    extra_args: list[str] | None = None
    conflict_policy: ConflictPolicyType | None = None


class SourceVerifyRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/verify."""

    game_id: str | None = None
    extra_args: list[str] | None = None
    conflict_policy: ConflictPolicyType | None = None


class SourceMoveRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/move."""

    game_id: str | None = None
    selection: Literal["single", "all"] = "single"
    target_dir: str = Field(..., min_length=1)
    extra_args: list[str] | None = None
    conflict_policy: ConflictPolicyType | None = None


class SourceRemoveRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/remove."""

    game_id: str | None = None
    selection: Literal["single", "all"] = "single"
    delete_files: bool = False
    extra_args: list[str] | None = None
    conflict_policy: ConflictPolicyType | None = None


class SourceImportRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/import."""

    game_dir: str | None = None
    game_root_dir: str | None = None
    identifier: str | None = None
    game_name: str | None = None
    conflict_policy: ConflictPolicyType | None = None


class SourceOverridesResponse(BaseModel):
    """Response payload for GET /api/v1/sources/{source_id}/overrides."""

    source_id: str
    overrides: dict[str, Any]
    total: int


class SourceIgnoresAddRequest(BaseModel):
    """Payload for POST /api/v1/sources/{source_id}/ignores."""

    game_id: str = Field(..., min_length=1)
    reason: str | None = None


class SourceIgnoresResponse(BaseModel):
    """Response payload listing source ignores or reporting an ignore mutation."""

    source_id: str
    ignores: dict[str, Any]
    total: int
