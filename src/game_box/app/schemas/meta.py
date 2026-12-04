from typing import Any, Literal

from pydantic import BaseModel, Field

from game_box.app.schemas.common import ConflictPolicyType, GameTarget


class MetaProviderSummary(BaseModel):
    """Configured metadata/media provider status."""

    meta_source: str
    enabled: bool
    supports_metadata: bool
    supports_media: bool
    supports_search: bool


class MetaProvidersResponse(BaseModel):
    """Response payload for GET /api/v1/meta/providers."""

    providers: list[MetaProviderSummary]


class MetaJobRequest(BaseModel):
    """Payload for POST /api/v1/meta/jobs (download/import metadata or media)."""

    mode: Literal["download", "import"]
    scope: Literal["meta", "metadata", "media"] = "meta"
    selection: Literal["targets", "missing", "all"] = "targets"
    source_id: str | None = None
    targets: list[GameTarget] | None = None
    force_metadata: bool = False
    force_media: bool = False
    force_rederive: bool = False
    conflict_policy: ConflictPolicyType | None = None


class MetaLinkJobRequest(BaseModel):
    """Payload for POST /api/v1/meta/links."""

    source_id: str | None = None
    targets: list[GameTarget] | None = None
    force_rederive: bool = False
    conflict_policy: ConflictPolicyType | None = None


class MetaCheckRequest(BaseModel):
    """Payload for POST /api/v1/meta/check."""

    source_id: str | None = None
    targets: list[GameTarget] | None = None


class MetaCheckResponse(BaseModel):
    """Completeness report returned by POST /api/v1/meta/check."""

    ok: bool
    checked: int
    complete: int
    missing_metadata_count: int
    missing_media_count: int
    missing_metadata: list[dict[str, str]]
    missing_media: list[dict[str, str]]


class MetaSearchRequest(BaseModel):
    """Payload for POST /api/v1/meta/search."""

    meta_source: str = Field(..., min_length=1)
    query: str | None = None
    source_id: str | None = None
    game_id: str | None = None


class MetaSearchResponse(BaseModel):
    """Response payload for POST /api/v1/meta/search."""

    meta_source: str
    query: str
    results: list[dict[str, Any]]
    total: int
